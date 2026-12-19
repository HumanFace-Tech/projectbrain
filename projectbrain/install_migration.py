from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import secrets
import stat
from dataclasses import dataclass, field
from pathlib import Path

from .errors import ProjectBrainError
from .installer import (
    HARNESS_NAMES,
    FileState,
    InstallPlan,
    literal_text,
    resolve_profile,
)
from .safepath import preflight_file

LOCK_NAME = ".projectbrain-install.lock"
BACKUP_PREFIX = ".projectbrain-migration-backup-"
BACKUP_MANIFEST = "manifest.json"
BACKUP_MANIFEST_VERSION = 1
MAX_SNAPSHOT_BYTES = 1_000_000
MIGRATION_HARNESSES = ("opencode", "claude")


class MigrationError(ProjectBrainError):
    pass


class MigrationInterrupted(KeyboardInterrupt):
    pass


@dataclass(frozen=True)
class FileIdentity:
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int
    mode: int
    nlink: int


@dataclass(frozen=True)
class ProfileIdentity:
    device: int
    inode: int


@dataclass(frozen=True)
class FileSnapshot:
    path: Path
    content: bytes = field(repr=False)
    identity: FileIdentity


@dataclass(frozen=True)
class MigrationFile:
    source: FileSnapshot
    destination: Path
    relative: Path
    target: FileSnapshot | None
    state: FileState


@dataclass(frozen=True)
class MigrationPlan:
    harness: str
    requested_profile: Path
    resolved_profile: Path
    profile_identity: ProfileIdentity | None
    files: tuple[MigrationFile, ...]

    @property
    def counts(self) -> dict[FileState, int]:
        return {
            state: sum(item.state == state for item in self.files)
            for state in ("identical", "missing", "differing")
        }

    @property
    def up_to_date(self) -> bool:
        return all(item.state == "identical" for item in self.files)


@dataclass(frozen=True)
class MigrationResult:
    backup_dir: Path | None
    manifest: Path | None
    replaced: tuple[Path, ...]
    created: tuple[Path, ...]
    unchanged: int


@dataclass
class _Staged:
    item: MigrationFile
    temp: Path
    snapshot: FileSnapshot


def _error_reason(exc: BaseException) -> str:
    if isinstance(exc, OSError):
        detail = exc.strerror or type(exc).__name__
        if exc.filename is not None:
            return f"{detail}: {exc.filename}"
        return detail
    return str(exc) or type(exc).__name__


def _file_identity(info: os.stat_result) -> FileIdentity:
    return FileIdentity(
        device=info.st_dev,
        inode=info.st_ino,
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        ctime_ns=info.st_ctime_ns,
        mode=stat.S_IMODE(info.st_mode),
        nlink=info.st_nlink,
    )


def _same_open_file(before: os.stat_result, after: os.stat_result) -> bool:
    return (
        stat.S_ISREG(before.st_mode)
        and stat.S_ISREG(after.st_mode)
        and (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)
        and before.st_size == after.st_size
        and before.st_mtime_ns == after.st_mtime_ns
        and before.st_ctime_ns == after.st_ctime_ns
        and stat.S_IMODE(before.st_mode) == stat.S_IMODE(after.st_mode)
        and before.st_nlink == after.st_nlink
    )


def _snapshot_regular_file(
    path: Path, label: str, *, missing_ok: bool
) -> FileSnapshot | None:
    try:
        preflight_file(path)
    except ProjectBrainError as exc:
        raise MigrationError(str(exc)) from None
    try:
        before = os.lstat(path)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise MigrationError(f"missing {label}: {path}") from None
    except OSError as exc:
        raise MigrationError(
            f"cannot inspect {label}: {path} ({_error_reason(exc)})"
        ) from None
    if stat.S_ISLNK(before.st_mode):
        raise MigrationError(f"{label} is a symlink: {path}")
    if not stat.S_ISREG(before.st_mode):
        raise MigrationError(f"{label} is not a regular file: {path}")
    if before.st_nlink != 1:
        raise MigrationError(f"{label} has multiple hard links: {path}")
    if before.st_size > MAX_SNAPSHOT_BYTES:
        raise MigrationError(f"{label} exceeds the snapshot size limit: {path}")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise MigrationError(
            f"cannot open {label}: {path} ({_error_reason(exc)})"
        ) from None
    try:
        opened = os.fstat(fd)
        if not _same_open_file(before, opened):
            raise MigrationError(f"{label} changed while opening: {path}")
        chunks: list[bytes] = []
        total = 0
        while total <= MAX_SNAPSHOT_BYTES:
            chunk = os.read(fd, min(1024 * 1024, MAX_SNAPSHOT_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        after = os.fstat(fd)
    except OSError as exc:
        raise MigrationError(
            f"cannot read {label}: {path} ({_error_reason(exc)})"
        ) from None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if total > MAX_SNAPSHOT_BYTES:
        raise MigrationError(f"{label} exceeds the snapshot size limit: {path}")
    if not _same_open_file(before, after) or total != after.st_size:
        raise MigrationError(f"{label} changed while reading: {path}")
    return FileSnapshot(path, b"".join(chunks), _file_identity(after))


def _pinned_resolution(plan: MigrationPlan) -> Path:
    try:
        resolved = resolve_profile(plan.requested_profile)
    except ProjectBrainError as exc:
        raise MigrationError(str(exc)) from None
    if resolved != plan.resolved_profile:
        raise MigrationError(
            f"profile target changed since preview: {plan.requested_profile}"
        )
    return resolved


def _profile_identity_at(path: Path, *, missing_ok: bool) -> ProfileIdentity | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise MigrationError(f"profile directory missing: {path}") from None
    except OSError as exc:
        raise MigrationError(
            f"cannot inspect profile directory: {path} ({_error_reason(exc)})"
        ) from None
    if stat.S_ISLNK(info.st_mode):
        raise MigrationError(f"profile directory is a symlink: {path}")
    if not stat.S_ISDIR(info.st_mode):
        raise MigrationError(f"expected a profile directory: {path}")
    return ProfileIdentity(info.st_dev, info.st_ino)


def _initial_profile(plan: MigrationPlan) -> ProfileIdentity | None:
    resolved = _pinned_resolution(plan)
    current = _profile_identity_at(resolved, missing_ok=True)
    if plan.profile_identity is None:
        if current is not None:
            raise MigrationError(f"profile directory appeared since preview: {resolved}")
        return None
    if current is None:
        raise MigrationError(f"profile directory disappeared since preview: {resolved}")
    if current != plan.profile_identity:
        raise MigrationError(f"profile directory changed since preview: {resolved}")
    return current


def _check_profile(plan: MigrationPlan, expected: ProfileIdentity) -> None:
    resolved = _pinned_resolution(plan)
    current = _profile_identity_at(resolved, missing_ok=False)
    if current != expected:
        raise MigrationError(f"profile directory changed since preview: {resolved}")


def _relative_destination(resolved_profile: Path, destination: Path) -> Path:
    if not destination.is_absolute():
        raise MigrationError(f"managed destination is not absolute: {destination}")
    try:
        relative = destination.relative_to(resolved_profile)
    except ValueError:
        raise MigrationError(
            f"managed destination escapes pinned profile: {destination}"
        ) from None
    if not relative.parts or relative.is_absolute() or any(
        part in ("", ".", "..") for part in relative.parts
    ):
        raise MigrationError(f"managed destination is not contained: {destination}")
    return relative


def migration_plan(plan: InstallPlan) -> MigrationPlan:
    """Read-only snapshot of the pinned harness install plan and its targets."""
    if plan.harness not in MIGRATION_HARNESSES:
        raise MigrationError(
            "migration is only supported for --harness opencode or claude"
        )
    try:
        resolved = resolve_profile(plan.requested_profile)
    except ProjectBrainError as exc:
        raise MigrationError(str(exc)) from None
    if resolved != plan.resolved_profile:
        raise MigrationError(
            f"profile target changed since preview: {plan.requested_profile}"
        )
    profile_identity = _profile_identity_at(resolved, missing_ok=True)
    files: list[MigrationFile] = []
    seen: set[Path] = set()
    for source_path, destination in plan.files:
        relative = _relative_destination(resolved, destination)
        if relative in seen:
            raise MigrationError(f"duplicate managed destination: {destination}")
        seen.add(relative)
        source = _snapshot_regular_file(
            source_path, "bundled asset", missing_ok=False
        )
        assert source is not None
        target = _snapshot_regular_file(destination, "managed file", missing_ok=True)
        if target is None:
            state: FileState = "missing"
        elif target.content == source.content:
            state = "identical"
        else:
            state = "differing"
        files.append(MigrationFile(source, destination, relative, target, state))
    if resolve_profile(plan.requested_profile) != resolved:
        raise MigrationError(
            f"profile target changed since preview: {plan.requested_profile}"
        )
    if _profile_identity_at(resolved, missing_ok=True) != profile_identity:
        raise MigrationError(f"profile directory changed while planning: {resolved}")
    return MigrationPlan(
        plan.harness,
        plan.requested_profile,
        plan.resolved_profile,
        profile_identity,
        tuple(files),
    )


def migration_preview(plan: MigrationPlan) -> list[str]:
    name = HARNESS_NAMES[plan.harness]
    if plan.up_to_date:
        return [f"✅ {name} is already installed and up to date — nothing to do."]
    counts = plan.counts
    differing = [item for item in plan.files if item.state == "differing"]
    missing = [item for item in plan.files if item.state == "missing"]
    lines: list[str] = []
    if differing:
        lines.append(
            f"⚠️ {name}: {len(differing)} installed files differ from this version."
        )
        lines.extend(
            f"  {literal_text(item.destination)}" for item in differing
        )
        lines.append(
            f"Migration will back up {len(differing)} differing files before replacement."
        )
    grouped: dict[str, tuple[Path, int]] = {}
    for item in missing:
        label = (
            Path(*item.relative.parts[:2])
            if item.relative.parts[0] == "skills"
            else Path(item.relative.parts[0])
        ).as_posix() + "/"
        destination = plan.resolved_profile / label
        _path, count = grouped.get(label, (destination, 0))
        grouped[label] = (destination, count + 1)
    for label, (destination, count) in grouped.items():
        lines.append(
            f"  {label} → {literal_text(destination)} ({count} files)"
        )
    lines.append(
        f"Migration plan: {counts['differing']} differing file(s) backed up and "
        f"replaced; {counts['missing']} missing file(s) installed."
    )
    return lines


def migration_confirmation(plan: MigrationPlan) -> str:
    counts = plan.counts
    name = HARNESS_NAMES[plan.harness]
    return (
        f"Back up and replace {counts['differing']} differing {name} asset "
        f"file(s) and install {counts['missing']} missing file(s)?"
    )


def _revalidate_source(snapshot: FileSnapshot) -> None:
    current = _snapshot_regular_file(
        snapshot.path, "bundled asset", missing_ok=False
    )
    assert current is not None
    if current.identity != snapshot.identity or current.content != snapshot.content:
        raise MigrationError(
            f"bundled asset changed since preview: {snapshot.path}"
        )


def _revalidate_missing(destination: Path) -> None:
    try:
        preflight_file(destination)
    except ProjectBrainError as exc:
        raise MigrationError(str(exc)) from None
    try:
        os.lstat(destination)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise MigrationError(
            f"cannot inspect managed destination: {destination} "
            f"({_error_reason(exc)})"
        ) from None
    raise MigrationError(
        f"managed destination appeared since preview: {destination}"
    )


def _revalidate_target(item: MigrationFile) -> None:
    if item.target is None:
        _revalidate_missing(item.destination)
        return
    current = _snapshot_regular_file(
        item.destination, "managed file", missing_ok=False
    )
    assert current is not None
    if current.identity != item.target.identity or current.content != item.target.content:
        raise MigrationError(
            f"managed destination changed since preview: {item.destination}"
        )


def _revalidate_all(plan: MigrationPlan) -> None:
    for item in plan.files:
        _revalidate_source(item.source)
        _revalidate_target(item)


def _create_profile_dir(plan: MigrationPlan) -> None:
    _pinned_resolution(plan)
    profile = plan.resolved_profile
    missing: list[Path] = []
    current = profile
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for directory in reversed(missing):
        created = False
        try:
            os.mkdir(directory, 0o700)
            created = True
        except FileExistsError:
            pass
        except OSError as exc:
            raise MigrationError(
                f"cannot create profile directory: {directory} "
                f"({_error_reason(exc)})"
            ) from None
        if created:
            try:
                os.chmod(directory, 0o700)
            except OSError as exc:
                raise MigrationError(
                    f"cannot secure profile directory: {directory} "
                    f"({_error_reason(exc)})"
                ) from None
    _profile_identity_at(profile, missing_ok=False)


def _verify_lock(lock: Path, fd: int) -> str:
    try:
        opened = os.fstat(fd)
    except OSError:
        return f"profile install lock is unavailable: {lock}"
    if not stat.S_ISREG(opened.st_mode):
        return f"profile install lock is not a regular file: {lock}"
    if opened.st_nlink != 1:
        return f"profile install lock has multiple hard links: {lock}"
    if stat.S_IMODE(opened.st_mode) & 0o077:
        return f"profile install lock is not private: {lock}"
    try:
        named = os.lstat(lock)
    except OSError:
        return f"profile install lock is unavailable: {lock}"
    if stat.S_ISLNK(named.st_mode):
        return f"profile install lock is a symlink: {lock}"
    if not stat.S_ISREG(named.st_mode):
        return f"profile install lock is not a regular file: {lock}"
    if named.st_nlink != 1:
        return f"profile install lock has multiple hard links: {lock}"
    if stat.S_IMODE(named.st_mode) & 0o077:
        return f"profile install lock is not private: {lock}"
    if (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
        return f"profile install lock changed: {lock}"
    return ""


def _acquire_lock(profile: Path) -> int:
    lock = profile / LOCK_NAME
    try:
        preflight_file(lock)
    except ProjectBrainError as exc:
        raise MigrationError(str(exc)) from None
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    created = False
    try:
        try:
            fd = os.open(lock, flags)
        except FileNotFoundError:
            try:
                fd = os.open(lock, flags | os.O_CREAT | os.O_EXCL, 0o600)
                created = True
            except FileExistsError:
                fd = os.open(lock, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise MigrationError(f"profile install lock is a symlink: {lock}") from None
        raise MigrationError(
            f"cannot open profile install lock: {lock} ({_error_reason(exc)})"
        ) from None
    handed = False
    try:
        if created:
            try:
                os.fchmod(fd, 0o600)
            except OSError as exc:
                raise MigrationError(
                    f"cannot secure profile install lock: {lock} "
                    f"({_error_reason(exc)})"
                ) from None
        reason = _verify_lock(lock, fd)
        if reason:
            raise MigrationError(reason)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES}:
                raise MigrationError(f"profile install lock is busy: {lock}") from None
            raise MigrationError(
                f"profile install lock unavailable: {lock} ({_error_reason(exc)})"
            ) from None
        reason = _verify_lock(lock, fd)
        if reason:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            raise MigrationError(reason)
        handed = True
        return fd
    finally:
        if not handed:
            try:
                os.close(fd)
            except OSError:
                pass


def _release_lock(fd: int | None) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, "short write")
        view = view[written:]


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(
            path,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
    except OSError as exc:
        raise MigrationError(
            f"cannot open directory for sync: {path} ({_error_reason(exc)})"
        ) from None
    try:
        os.fsync(fd)
    except OSError as exc:
        raise MigrationError(
            f"cannot sync directory: {path} ({_error_reason(exc)})"
        ) from None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _create_backup_dir(profile: Path) -> Path:
    for _attempt in range(32):
        candidate = profile / f"{BACKUP_PREFIX}{secrets.token_hex(8)}"
        try:
            os.mkdir(candidate, 0o700)
        except FileExistsError:
            continue
        except OSError as exc:
            raise MigrationError(
                f"cannot create backup directory under {profile}: "
                f"{_error_reason(exc)}"
            ) from None
        try:
            os.chmod(candidate, 0o700)
            info = os.lstat(candidate)
        except OSError as exc:
            raise MigrationError(
                f"cannot verify backup directory: {candidate} "
                f"({_error_reason(exc)})"
            ) from None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise MigrationError(
                f"backup path is not a private directory: {candidate}"
            )
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise MigrationError(f"backup directory is not private: {candidate}")
        return candidate
    raise MigrationError(f"cannot allocate unique backup directory under {profile}")


def _make_private_dir(path: Path) -> None:
    created = False
    try:
        os.mkdir(path, 0o700)
        created = True
    except FileExistsError:
        pass
    except OSError as exc:
        raise MigrationError(
            f"cannot create backup directory: {path} ({_error_reason(exc)})"
        ) from None
    if created:
        try:
            os.chmod(path, 0o700)
        except OSError as exc:
            raise MigrationError(
                f"cannot secure backup directory: {path} ({_error_reason(exc)})"
            ) from None
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise MigrationError(
            f"cannot inspect backup directory: {path} ({_error_reason(exc)})"
        ) from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise MigrationError(f"backup path is not a directory: {path}")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise MigrationError(f"backup directory is not private: {path}")
    if created and stat.S_IMODE(info.st_mode) != 0o700:
        raise MigrationError(f"backup directory is not private: {path}")


def _ensure_backup_dirs(root: Path, directory: Path) -> None:
    try:
        relative = directory.relative_to(root)
    except ValueError:
        raise MigrationError(f"backup path escapes backup root: {directory}") from None
    current = root
    for part in relative.parts:
        current = current / part
        _make_private_dir(current)


def _write_private_file(path: Path, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise MigrationError(
            f"cannot create backup file: {path} ({_error_reason(exc)})"
        ) from None
    try:
        os.fchmod(fd, 0o600)
        _write_all(fd, data)
        os.fsync(fd)
    except OSError as exc:
        raise MigrationError(
            f"cannot write backup file: {path} ({_error_reason(exc)})"
        ) from None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _fsync_backup_tree(backup_dir: Path) -> None:
    directories = {
        Path(dirpath)
        for dirpath, _dirnames, _filenames in os.walk(backup_dir, followlinks=False)
    }
    for directory in sorted(
        directories, key=lambda path: len(path.parts), reverse=True
    ):
        _fsync_dir(directory)
    _fsync_dir(backup_dir.parent)


def _write_backup(
    plan: MigrationPlan, backup_dir: Path, differing: list[MigrationFile]
) -> Path:
    entries: list[dict[str, object]] = []
    _make_private_dir(backup_dir / "files")
    for item in differing:
        _revalidate_target(item)
        assert item.target is not None
        target = item.target
        backup_relative = Path("files") / item.relative
        backup_path = backup_dir / backup_relative
        _ensure_backup_dirs(backup_dir, backup_path.parent)
        _write_private_file(backup_path, target.content)
        entries.append({
            "path": item.relative.as_posix(),
            "backup": backup_relative.as_posix(),
            "mode": target.identity.mode,
            "mode_octal": f"{target.identity.mode:04o}",
            "size": len(target.content),
            "sha256": hashlib.sha256(target.content).hexdigest(),
        })
    manifest = backup_dir / BACKUP_MANIFEST
    payload = (
        json.dumps(
            {
                "version": BACKUP_MANIFEST_VERSION,
                "harness": plan.harness,
                "files": entries,
            },
            indent=2,
            sort_keys=True,
            ensure_ascii=True,
        )
        + "\n"
    ).encode("utf-8")
    temp = backup_dir / f".projectbrain-manifest-{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(temp, flags, 0o600)
    except OSError as exc:
        raise MigrationError(
            f"cannot create backup manifest: {temp} ({_error_reason(exc)})"
        ) from None
    try:
        identity = _file_identity(os.fstat(fd))
    except OSError as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        raise MigrationError(
            f"cannot inspect backup manifest: {temp} ({_error_reason(exc)})"
        ) from None
    try:
        try:
            os.fchmod(fd, 0o600)
            _write_all(fd, payload)
            os.fsync(fd)
        except OSError as exc:
            raise MigrationError(
                f"cannot write backup manifest: {temp} ({_error_reason(exc)})"
            ) from None
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        _remove_own_temp(temp, identity, strict=False)
        raise
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        _fsync_backup_tree(backup_dir)
        try:
            os.replace(temp, manifest)
        except OSError as exc:
            raise MigrationError(
                f"cannot publish backup manifest: {manifest} "
                f"({_error_reason(exc)})"
            ) from None
        _fsync_dir(backup_dir)
    except BaseException:
        _remove_own_temp(temp, identity, strict=False)
        raise
    return manifest


def _ensure_parent_dirs(plan: MigrationPlan, destination: Path) -> None:
    try:
        relative_parent = destination.parent.relative_to(plan.resolved_profile)
    except ValueError:
        raise MigrationError(
            f"managed destination escapes pinned profile: {destination}"
        ) from None
    current = plan.resolved_profile
    for part in relative_parent.parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            created = False
            try:
                os.mkdir(current, 0o700)
                created = True
            except FileExistsError:
                pass
            except OSError as exc:
                raise MigrationError(
                    f"cannot create directory for {destination}: {current} "
                    f"({_error_reason(exc)})"
                ) from None
            if created:
                try:
                    os.chmod(current, 0o700)
                except OSError as exc:
                    raise MigrationError(
                        f"cannot secure directory: {current} "
                        f"({_error_reason(exc)})"
                    ) from None
            try:
                info = os.lstat(current)
            except OSError as exc:
                raise MigrationError(
                    f"cannot inspect directory: {current} ({_error_reason(exc)})"
                ) from None
        except OSError as exc:
            raise MigrationError(
                f"cannot inspect directory: {current} ({_error_reason(exc)})"
            ) from None
        if stat.S_ISLNK(info.st_mode):
            raise MigrationError(f"symlink is unsafe: {current}")
        if not stat.S_ISDIR(info.st_mode):
            raise MigrationError(f"expected a directory: {current}")


def _remove_own_temp(
    path: Path, identity: FileIdentity, *, strict: bool
) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        if strict:
            raise MigrationError(
                f"cannot inspect staged file: {path} ({_error_reason(exc)})"
            ) from None
        return
    if not stat.S_ISREG(info.st_mode) or (
        info.st_dev, info.st_ino
    ) != (identity.device, identity.inode):
        if strict:
            raise MigrationError(f"staged file changed before removal: {path}")
        return
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        if strict:
            raise MigrationError(
                f"cannot remove staged file: {path} ({_error_reason(exc)})"
            ) from None


def _stage_file(
    plan: MigrationPlan, profile_identity: ProfileIdentity, item: MigrationFile
) -> _Staged:
    _check_profile(plan, profile_identity)
    _ensure_parent_dirs(plan, item.destination)
    final_mode = (
        item.target.identity.mode
        if item.target is not None
        else 0o600
    ) & 0o777
    content = item.source.content
    for _attempt in range(32):
        temp = item.destination.parent / f".projectbrain-{secrets.token_hex(8)}.tmp"
        try:
            fd = os.open(
                temp,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | os.O_NOFOLLOW
                | os.O_CLOEXEC,
                0o600,
            )
        except FileExistsError:
            continue
        except OSError as exc:
            raise MigrationError(
                f"cannot stage replacement for {item.destination}: "
                f"{_error_reason(exc)}"
            ) from None
        opened: os.stat_result | None = None
        closed = False
        try:
            opened = os.fstat(fd)
            os.fchmod(fd, final_mode)
            _write_all(fd, content)
            os.fsync(fd)
            after = os.fstat(fd)
            if (
                (after.st_dev, after.st_ino) != (opened.st_dev, opened.st_ino)
                or not stat.S_ISREG(after.st_mode)
                or after.st_nlink != 1
            ):
                raise MigrationError(f"staged file changed while writing: {temp}")
            snapshot = FileSnapshot(temp, content, _file_identity(after))
        except BaseException as exc:
            try:
                os.close(fd)
                closed = True
            except OSError:
                pass
            if opened is not None:
                _remove_own_temp(
                    temp, _file_identity(opened), strict=False
                )
            if isinstance(exc, OSError):
                raise MigrationError(
                    f"cannot stage replacement for {item.destination}: "
                    f"{_error_reason(exc)}"
                ) from None
            raise
        finally:
            if not closed:
                try:
                    os.close(fd)
                except OSError:
                    pass
        return _Staged(item, temp, snapshot)
    raise MigrationError(f"cannot allocate staged file for {item.destination}")


def _revalidate_staged(entry: _Staged) -> None:
    current = _snapshot_regular_file(entry.temp, "staged file", missing_ok=False)
    assert current is not None
    if (
        current.identity != entry.snapshot.identity
        or current.content != entry.snapshot.content
    ):
        raise MigrationError(
            f"staged file changed before publication: {entry.temp}"
        )


def _publish_replacement(entry: _Staged) -> None:
    destination = entry.item.destination
    try:
        os.replace(entry.temp, destination)
    except OSError as exc:
        raise MigrationError(
            f"cannot replace managed destination: {destination} "
            f"({_error_reason(exc)})"
        ) from None


def _verify_replacement(entry: _Staged) -> None:
    destination = entry.item.destination
    try:
        info = os.lstat(destination)
    except OSError as exc:
        raise MigrationError(
            f"cannot verify replaced destination: {destination} "
            f"({_error_reason(exc)})"
        ) from None
    if (
        not stat.S_ISREG(info.st_mode)
        or (info.st_dev, info.st_ino)
        != (entry.snapshot.identity.device, entry.snapshot.identity.inode)
    ):
        raise MigrationError(f"replaced destination verification failed: {destination}")


def _publish_new(entry: _Staged) -> None:
    destination = entry.item.destination
    try:
        os.link(entry.temp, destination, follow_symlinks=False)
    except FileExistsError:
        raise MigrationError(
            f"managed destination appeared before publication: {destination}"
        ) from None
    except OSError as exc:
        raise MigrationError(
            f"cannot publish new file: {destination} ({_error_reason(exc)})"
        ) from None


def _verify_published_new(entry: _Staged) -> None:
    destination = entry.item.destination
    try:
        info = os.lstat(destination)
    except OSError as exc:
        raise MigrationError(
            f"cannot verify published destination: {destination} "
            f"({_error_reason(exc)})"
        ) from None
    if (
        not stat.S_ISREG(info.st_mode)
        or (info.st_dev, info.st_ino)
        != (entry.snapshot.identity.device, entry.snapshot.identity.inode)
    ):
        raise MigrationError(f"published destination verification failed: {destination}")


def _cleanup_staged(staged: list[_Staged]) -> None:
    for entry in staged:
        _remove_own_temp(entry.temp, entry.snapshot.identity, strict=False)


def apply_migration(
    plan: MigrationPlan, *, confirmed: bool = False
) -> MigrationResult:
    """Apply a previewed migration; the advisory lock only coordinates cooperating writers.

    It is not an isolation boundary: a noncooperating writer can change a
    destination after the last revalidation and before publication, and
    publication does not claim atomic readiness protection against that writer.
    """
    if not confirmed:
        raise MigrationError("migration requires explicit confirmation")
    if plan.harness not in MIGRATION_HARNESSES:
        raise MigrationError(
            "migration is only supported for --harness opencode or claude"
        )
    to_publish = [item for item in plan.files if item.state != "identical"]
    differing = [item for item in plan.files if item.state == "differing"]
    total = len(to_publish)
    if total == 0:
        return MigrationResult(
            None, None, (), (), len(plan.files)
        )
    replaced: list[Path] = []
    created: list[Path] = []
    staged: list[_Staged] = []
    backup_dir: Path | None = None
    manifest_path: Path | None = None
    backup_complete = False
    publication_in_flight: Path | None = None
    lock_fd: int | None = None

    def in_flight_note() -> str:
        if publication_in_flight is None:
            return ""
        if publication_in_flight in replaced or publication_in_flight in created:
            return ""
        return (
            f"; publication of {literal_text(publication_in_flight)} was in flight "
            "and may have completed without being counted in this partial status"
        )

    def failure_message(reason: str) -> str:
        done = len(replaced) + len(created)
        if differing:
            if backup_dir is None:
                return (
                    f"migration failed before backups were created: {reason}. "
                    f"partial status: 0 of {total} files published; no files changed."
                    f"{in_flight_note()}"
                )
            if not backup_complete:
                return (
                    f"migration failed during backup: {reason}. "
                    f"Incomplete backups retained at {backup_dir}; "
                    f"partial status: backup incomplete, 0 of {total} files published; "
                    f"no automatic rollback.{in_flight_note()}"
                )
            return (
                f"migration failed: {reason}. Backups retained at {backup_dir} "
                f"(manifest: {manifest_path}); partial status: {done} of {total} "
                f"files published ({len(replaced)} replaced, {len(created)} created)"
                f"{in_flight_note()}; "
                f"no automatic rollback; restore manually from the backup and manifest."
            )
        return (
            f"migration failed: {reason}. No backups were needed (no differing files); "
            f"partial status: {done} of {total} files published "
            f"({len(replaced)} replaced, {len(created)} created)"
            f"{in_flight_note()}; no automatic rollback."
        )

    try:
        try:
            profile_identity = _initial_profile(plan)
            _revalidate_all(plan)
            if profile_identity is None:
                _create_profile_dir(plan)
                profile_identity = _profile_identity_at(
                    plan.resolved_profile, missing_ok=False
                )
                assert profile_identity is not None
            lock_fd = _acquire_lock(plan.resolved_profile)
            _check_profile(plan, profile_identity)
            _revalidate_all(plan)
            if differing:
                backup_dir = _create_backup_dir(plan.resolved_profile)
                manifest_path = _write_backup(plan, backup_dir, differing)
                backup_complete = True
            _check_profile(plan, profile_identity)
            _revalidate_all(plan)
            for item in to_publish:
                staged.append(_stage_file(plan, profile_identity, item))
            for entry in staged:
                item = entry.item
                _check_profile(plan, profile_identity)
                _revalidate_source(item.source)
                _revalidate_target(item)
                _revalidate_staged(entry)
                publication_in_flight = item.destination
                if item.state == "differing":
                    _publish_replacement(entry)
                    replaced.append(item.destination)
                else:
                    _publish_new(entry)
                    created.append(item.destination)
                publication_in_flight = None
                if item.state == "differing":
                    _verify_replacement(entry)
                    _fsync_dir(item.destination.parent)
                else:
                    _verify_published_new(entry)
                    _remove_own_temp(
                        entry.temp, entry.snapshot.identity, strict=True
                    )
                    _fsync_dir(item.destination.parent)
            return MigrationResult(
                backup_dir,
                manifest_path,
                tuple(replaced),
                tuple(created),
                len(plan.files) - len(to_publish),
            )
        except KeyboardInterrupt as exc:
            raise MigrationInterrupted(
                failure_message(_error_reason(exc))
            ) from None
        except MigrationError as exc:
            raise MigrationError(failure_message(str(exc))) from None
        except OSError as exc:
            raise MigrationError(
                failure_message(_error_reason(exc))
            ) from None
        except ProjectBrainError as exc:
            raise MigrationError(failure_message(str(exc))) from None
    finally:
        _cleanup_staged(staged)
        _release_lock(lock_fd)
