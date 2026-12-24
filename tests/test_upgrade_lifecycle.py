"""Offline upgrade, backup/restore, and README command verification.

These tests use disposable Git repositories and fake homes only. They use
checked-in exact baseline bundled assets from commit 1085d23, stored under
tests/fixtures/upgrade-baseline without user data, plus the real current
bundled assets. They never touch a real profile, /tmp/pb-fake-home, or a model.
The installer deliberately has no automatic upgrade or rollback operation, and
README.md documents no rollback procedure. The backup/restore sequence here is
only a test strategy to verify byte preservation, not a product guarantee.

The README `python -m pip install .` command is exercised in a disposable
virtual environment built from a copied source tree, using only locally
cached build dependencies and no network. That test skips explicitly when the
local prerequisites are unavailable.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

try:
    import pexpect
except ImportError:
    pexpect = None

from projectbrain.curation import pending_inbox
from projectbrain.errors import ProjectBrainError
from projectbrain.ingestion import classify_inbox, raw_input_id
from projectbrain.repository import Config, load_config
from projectbrain.validation import validate

PROJECT = Path(__file__).resolve().parents[1]
README = PROJECT / "README.md"
GUIDE = PROJECT / "docs" / "getting-started.md"
SAMPLE_MARKER = "sample=$(mktemp -d)"
BASELINE_ROOT = PROJECT / "tests" / "fixtures" / "upgrade-baseline"
BASELINE_FIXTURE = BASELINE_ROOT / "profile"
BASELINE_MANIFEST = BASELINE_ROOT / "SHA256SUMS"
MANAGED_PROFILE_PATHS = (
    "skills/project-brain",
    "commands/curate.md",
    "agents/project-brain-curator.md",
    "agents/project-brain.md",
)
LEGACY_PENDING_ID = "capture-11111111-1111-4111-8111-111111111111"
LEGACY_PROCESSED_ID = "capture-22222222-2222-4222-8222-222222222222"
LEGACY_PENDING_DIGEST = (
    "45e32f0bc57c81e1688677f22127224edb9d2cb7179688d795fbf8412e070fce"
)
LEGACY_RAW_PATH = "knowledge/inbox/legacy-notes.txt"
LEGACY_RAW_CONTENT = "RAW-SENTINEL legacy raw input\narbitrary bytes, not a receipt\n"
LEGACY_RAW_DIGEST = "2e81205d50cef9021b857bbb140057b25153b9d76f1cbb9161e25a48e34ee9ae"


def shell_blocks(text: str) -> list[str]:
    return re.findall(r"```sh\n(.*?)```", text, re.DOTALL)


def tree_state(root: Path, *, exclude_git: bool = False) -> dict[str, tuple[bytes, int]]:
    if not root.exists():
        return {}
    state = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if not path.is_file() or (exclude_git and relative.parts[0] == ".git"):
            continue
        state[relative.as_posix()] = (
            path.read_bytes(),
            path.stat().st_mtime_ns,
        )
    return state


def tree_bytes(root: Path) -> dict[str, bytes]:
    return {relative: data for relative, (data, _mtime) in tree_state(root).items()}


def current_bundle() -> dict[str, bytes]:
    assets = PROJECT / "projectbrain" / "assets"
    bundle = {}
    for path in sorted((assets / "skills" / "project-brain").rglob("*")):
        if path.is_file():
            bundle[path.relative_to(assets).as_posix()] = path.read_bytes()
    for relative in (
        "opencode/commands/curate.md",
        "opencode/agents/project-brain-curator.md",
        "opencode/agents/project-brain.md",
    ):
        path = assets / relative
        bundle[relative.removeprefix("opencode/")] = path.read_bytes()
    return bundle


def baseline_bundle() -> dict[str, bytes]:
    """Exact baseline bundled assets checked in from commit 1085d23."""
    return {
        path.relative_to(BASELINE_FIXTURE).as_posix(): path.read_bytes()
        for path in sorted(BASELINE_FIXTURE.rglob("*"))
        if path.is_file()
    }


def write_bundle(profile: Path, bundle: dict[str, bytes]) -> None:
    for relative, content in bundle.items():
        destination = profile / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)


def remove_managed(profile: Path) -> None:
    for relative in MANAGED_PROFILE_PATHS:
        target = profile / relative
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        elif target.exists() or target.is_symlink():
            target.unlink()


def declared_dependencies() -> list[str]:
    with (PROJECT / "pyproject.toml").open("rb") as handle:
        return tomllib.load(handle)["project"]["dependencies"]


def wheel_version(wheel: Path, distribution: str) -> tuple[int, ...] | None:
    prefix = f"{distribution}-"
    if not wheel.name.startswith(prefix):
        return None
    try:
        return tuple(
            int(part)
            for part in wheel.name[len(prefix) :].split("-")[0].split(".")
        )
    except ValueError:
        return None


def offline_wheelhouse() -> Path | None:
    """A local wheel directory that can satisfy an offline PEP 517 build."""
    candidates = []
    override = os.environ.get("PB_TEST_WHEELHOUSE")
    if override:
        candidates.append(Path(override))
    candidates.append(Path.home() / ".cache" / "virtualenv" / "wheel" / "house")
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        setuptools = [
            version
            for wheel in sorted(candidate.glob("setuptools-*.whl"))
            if (version := wheel_version(wheel, "setuptools")) is not None
            and version >= (68,)
        ]
        if setuptools and any(candidate.glob("wheel-*.whl")):
            return candidate
    return None


def unsatisfied_dependencies() -> list[str]:
    """Declared or transitive runtime dependencies that are not usable locally."""
    try:
        from packaging.requirements import Requirement
    except ImportError:
        return ["packaging (needed to evaluate dependency constraints)"]
    missing: list[str] = []
    pending = list(declared_dependencies())
    seen: set[str] = set()
    while pending:
        requirement = Requirement(pending.pop())
        if requirement.marker is not None and not requirement.marker.evaluate():
            continue
        name = requirement.name.lower()
        if name in seen:
            continue
        seen.add(name)
        try:
            version = importlib.metadata.version(requirement.name)
        except importlib.metadata.PackageNotFoundError:
            missing.append(f"{requirement.name} is not installed")
            continue
        if not requirement.specifier.contains(version, prereleases=True):
            missing.append(
                f"{requirement.name} {version} does not satisfy {requirement.specifier}"
            )
            continue
        pending.extend(importlib.metadata.requires(requirement.name) or [])
    return missing


VENV_DEPENDENCY_VISIBILITY = """
import importlib.metadata as metadata
import sys

missing = []
for name in sys.argv[1:]:
    try:
        metadata.version(name)
    except metadata.PackageNotFoundError:
        missing.append(name)
print("\\n".join(missing))
"""


def checkout_state() -> dict[str, str]:
    """Content hashes of the checkout paths a build could write to."""
    state: dict[str, str] = {}
    for name in ("projectbrain", "projectbrain.egg-info", "build"):
        root = PROJECT / name
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if path.is_file():
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                state[f"{name}/{path.relative_to(root).as_posix()}"] = digest
    return state


class UpgradeLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="pb-upgrade-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.tmp = self.base / "tmp"
        self.tmp.mkdir()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.marker = self.base / "harness-calls"
        self._prepare_fake_bin()
        path_entries = [str(self.bin)]
        for name in ("git", "sh", "bash", "mktemp"):
            found = shutil.which(name)
            if found:
                path_entries.append(str(Path(found).parent))
        path_entries.extend(["/usr/bin", "/bin"])
        self.env = {
            "PATH": os.pathsep.join(dict.fromkeys(path_entries)),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "TMPDIR": str(self.tmp),
            "PYTHONPATH": str(PROJECT),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PB_HARNESS_MARKER": str(self.marker),
        }

    def _prepare_fake_bin(self) -> None:
        for name in ("python", "python3"):
            # A wrapper, not a symlink: a symlinked interpreter loses the
            # virtual environment that carries the CLI's prompt dependency.
            executable = self.bin / name
            executable.write_text(
                "#!/bin/sh\n"
                f"exec {shlex.quote(sys.executable)} \"$@\"\n",
                encoding="utf-8",
            )
            executable.chmod(0o755)
        pb = self.bin / "pb"
        pb.write_text(
            "#!/bin/sh\n"
            f"exec {shlex.quote(sys.executable)} -m projectbrain \"$@\"\n",
            encoding="utf-8",
        )
        pb.chmod(0o755)
        for name in ("opencode", "hermes"):
            executable = self.bin / name
            executable.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' \"$0\" >> \"$PB_HARNESS_MARKER\"\n"
                "exit 99\n",
                encoding="utf-8",
            )
            executable.chmod(0o755)

    def run_cli(self, *arguments: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "projectbrain", *arguments],
            cwd=str(cwd or PROJECT),
            env=self.env,
            text=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )

    def run_shell(
        self, command: str, cwd: Path, *, errexit: bool = False
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", *(["-e"] if errexit else []), "-c", command],
            cwd=str(cwd),
            env=self.env,
            text=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )

    def guide_blocks(self) -> list[str]:
        return shell_blocks(GUIDE.read_text(encoding="utf-8"))

    def guide_block(self, *commands: str) -> str:
        block = "\n".join(commands) + "\n"
        self.assertIn(block, self.guide_blocks())
        return block

    def guide_line(self, command: str) -> str:
        self.assertIn(command, [line.strip() for block in self.guide_blocks() for line in block.splitlines()])
        return command

    def guide_inline(self, command: str) -> str:
        text = GUIDE.read_text(encoding="utf-8")
        if f"`{command}`" not in text:
            self.fail(f"docs/getting-started.md documents no inline {command!r}")
        return command

    def pty_shell(
        self, command: str, *, cwd: Path, env: dict[str, str]
    ) -> tuple[pexpect.spawn, io.StringIO]:
        if pexpect is None:
            self.skipTest("pexpect is not installed")
        transcript = io.StringIO()
        child = pexpect.spawn(
            shutil.which("bash") or "bash",
            ["-c", command],
            cwd=str(cwd),
            env=env,
            encoding="utf-8",
            timeout=15,
            dimensions=(40, 240),
        )
        self.addCleanup(child.close, force=True)
        child.logfile_read = transcript
        return child, transcript

    def pty_install(self, home: Path | None = None) -> tuple[pexpect.spawn, io.StringIO]:
        env = {
            **self.env,
            "TERM": "xterm-256color",
            "NO_COLOR": "1",
            "PROMPT_TOOLKIT_NO_CPR": "1",
        }
        if home is not None:
            env["HOME"] = str(home)
            env["XDG_CONFIG_HOME"] = str(home / ".config")
        return self.pty_shell("pb install", cwd=self.base, env=env)

    def git(self, root: Path, *arguments: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(root), *arguments],
            env=self.env,
            text=True,
            capture_output=True,
            check=True,
        )
        return result.stdout.strip()

    def make_baseline_repository(self, name: str = "baseline-repo") -> Path:
        root = self.base / name
        root.mkdir()
        self.git(root, "init", "-q")
        files = {
            ".projectbrain.toml": (
                "# v1 project configuration retained in place\n"
                "version = 1\n"
                'harness = "opencode"\n'
                'model = "project/model"\n'
            ),
            "README.md": "# Baseline project\n\nExisting project documentation.\n",
            "docs/design.md": "# Design\n\nExisting authoritative design.\n",
            "knowledge/index.md": "# Project knowledge\n\n- [Overview](overview.md)\n",
            "knowledge/SCHEMA.md": "# Knowledge schema\n\nExisting v1 controls.\n",
            "knowledge/inbox/SCHEMA.md": "# Inbox schema\n\nExisting v1 inbox controls.\n",
            "knowledge/overview.md": (
                "---\n"
                "id: overview\n"
                "title: Overview\n"
                "type: overview\n"
                "status: current\n"
                "---\n\n"
                "# Overview\n\n"
                "EXISTING-CANONICAL-DATA-BYTES\n"
            ),
            f"knowledge/inbox/{LEGACY_PENDING_ID}.md": (
                "---\n"
                f"id: {LEGACY_PENDING_ID}\n"
                "title: Legacy capture\n"
                "type: capture\n"
                "status: pending\n"
                "---\n\n"
                "Legacy approved finding.\n"
            ),
            f"knowledge/inbox/{LEGACY_PROCESSED_ID}.md": (
                "---\n"
                f"id: {LEGACY_PROCESSED_ID}\n"
                "title: Legacy processed capture\n"
                "type: capture\n"
                "status: processed\n"
                "---\n\n"
                "Legacy retained finding.\n"
            ),
        }
        for relative, text in files.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        return root

    def make_baseline_profile(self) -> Path:
        profile = self.home / ".config" / "opencode"
        baseline = baseline_bundle()
        self.assertEqual(len(baseline), 18)
        for relative in (
            "agents/project-brain-curator.md",
            "commands/curate.md",
            "skills/project-brain/SKILL.md",
            "skills/project-brain/references/curation.md",
            "skills/project-brain/references/ingestion.md",
            "skills/project-brain/templates/concept.md",
        ):
            self.assertIn(relative, baseline)
        self.assertNotIn("skills/project-brain/templates/source-catalog.md", baseline)
        write_bundle(profile, baseline)
        (profile / "opencode.json").write_text('{"theme": "operator-owned"}\n', encoding="utf-8")
        unrelated = profile / "skills" / "user-note" / "SKILL.md"
        unrelated.parent.mkdir(parents=True, exist_ok=True)
        unrelated.write_text("# Unrelated user skill\n", encoding="utf-8")
        return profile

    def test_baseline_fixture_matches_checked_in_sha256_manifest(self) -> None:
        """The manifest pins the exact 18 baseline fixture files."""
        manifest = BASELINE_MANIFEST.read_bytes()
        self.assertNotIn(b"\r", manifest)
        self.assertTrue(manifest.endswith(b"\n"))
        lines = manifest.decode("utf-8").splitlines()
        self.assertEqual(len(lines), 18)
        entries: dict[str, str] = {}
        for line in lines:
            digest, separator, relative = line.partition("  ")
            self.assertTrue(separator, line)
            self.assertRegex(digest, r"^[0-9a-f]{64}$")
            self.assertNotIn("\\", relative)
            self.assertNotIn("..", relative.split("/"), relative)
            self.assertTrue(relative.startswith("profile/"), relative)
            self.assertNotIn(relative, entries)
            entries[relative] = digest
        self.assertEqual(list(entries), sorted(entries))
        self.assertNotIn("README.md", entries)
        self.assertNotIn("SHA256SUMS", entries)

        baseline = baseline_bundle()
        self.assertEqual(len(baseline), 18)
        self.assertEqual({f"profile/{relative}" for relative in baseline}, set(entries))
        for relative, digest in entries.items():
            data = (BASELINE_ROOT / relative).read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), digest, relative)

    def test_v1_config_variants_are_valid_or_rejected_without_rewriting(self) -> None:
        root = self.base / "config-repo"
        root.mkdir()
        self.git(root, "init", "-q")
        (root / "docs" / "knowledge").mkdir(parents=True)
        config_path = root / ".projectbrain.toml"

        cases = (
            (
                "defaults without a config file",
                None,
                Config(version=1, knowledge_path="knowledge"),
                None,
            ),
            (
                "explicit knowledge_path",
                'version = 1\nknowledge_path = "docs/knowledge"\n',
                Config(version=1, knowledge_path="docs/knowledge"),
                None,
            ),
            (
                "hermes provider",
                'version = 1\nharness = "hermes"\nprovider = "local"\nmodel = "local-model"\n',
                Config(
                    version=1,
                    knowledge_path="knowledge",
                    harness="hermes",
                    model="local-model",
                    provider="local",
                ),
                None,
            ),
            (
                "unknown field",
                'version = 1\nknowledge_path = "knowledge"\nunknown_field = "value"\n',
                None,
                "unknown config fields: unknown_field",
            ),
            (
                "provider without the hermes harness",
                'version = 1\nharness = "opencode"\nprovider = "local"\n',
                None,
                "provider is Hermes-only",
            ),
        )
        for name, text, expected, error in cases:
            with self.subTest(name=name):
                if text is None:
                    config_path.unlink(missing_ok=True)
                else:
                    config_path.write_text(text, encoding="utf-8")
                before = config_path.read_bytes() if config_path.exists() else None
                if error is None:
                    self.assertEqual(load_config(root), expected)
                    init = self.run_cli("--root", str(root), "init")
                    self.assertEqual(init.returncode, 0, init.stdout + init.stderr)
                    lint = self.run_cli("--root", str(root), "lint")
                    self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)
                    self.assertIn("0 issue(s)", lint.stdout)
                else:
                    with self.assertRaises(ProjectBrainError) as caught:
                        load_config(root)
                    self.assertIn(error, str(caught.exception))
                    lint = self.run_cli("--root", str(root), "lint")
                    self.assertEqual(lint.returncode, 1, lint.stdout + lint.stderr)
                    self.assertIn(error, lint.stderr)
                    init = self.run_cli("--root", str(root), "init")
                    self.assertEqual(init.returncode, 1, init.stdout + init.stderr)
                    self.assertIn(error, init.stderr)
                after = config_path.read_bytes() if config_path.exists() else None
                if before is None:
                    # init creates the default config; it never rewrites one.
                    self.assertIsNotNone(after)
                    self.assertIn('knowledge_path = "knowledge"', after.decode("utf-8"))
                else:
                    self.assertEqual(after, before)

        default_root = self.base / "default-repo"
        default_root.mkdir()
        self.git(default_root, "init", "-q")
        init = self.run_cli("--root", str(default_root), "init")
        self.assertEqual(init.returncode, 0, init.stderr)
        self.assertEqual(
            load_config(default_root),
            Config(version=1, knowledge_path="knowledge"),
        )
        self.assertIn(
            'knowledge_path = "knowledge"',
            (default_root / ".projectbrain.toml").read_text(encoding="utf-8"),
        )

    def test_baseline_upgrade_refusal_and_simulated_backup_restore_preserve_project(self) -> None:
        root = self.make_baseline_repository()
        profile = self.make_baseline_profile()
        baseline_profile = tree_bytes(profile)
        baseline_state = tree_state(profile)
        project_state = tree_state(root, exclude_git=True)

        self.assertEqual(load_config(root), Config(harness="opencode", model="project/model"))
        self.assertEqual(validate(root), [])
        self.assertEqual(
            pending_inbox(root, load_config(root)),
            [f"knowledge/inbox/{LEGACY_PENDING_ID}.md"],
        )
        scan = classify_inbox(root, load_config(root))
        by_path = {item.path: item for item in scan.inputs}
        pending_item = by_path[f"knowledge/inbox/{LEGACY_PENDING_ID}.md"]
        self.assertEqual(pending_item.kind, "receipt")
        self.assertEqual(pending_item.status, "pending")
        self.assertEqual(pending_item.input_id, LEGACY_PENDING_ID)
        self.assertEqual(pending_item.digest, LEGACY_PENDING_DIGEST)
        self.assertTrue(pending_item.eligible_for_model)
        self.assertEqual(
            hashlib.sha256(
                (root / f"knowledge/inbox/{LEGACY_PENDING_ID}.md").read_bytes()
            ).hexdigest(),
            LEGACY_PENDING_DIGEST,
        )
        self.assertEqual(
            by_path[f"knowledge/inbox/{LEGACY_PROCESSED_ID}.md"].status,
            "processed",
        )

        current = current_bundle()
        installed_baseline = {
            relative: baseline_profile[relative]
            for relative in baseline_bundle()
        }
        expected_differing = sorted(
            relative for relative, content in installed_baseline.items()
            if content != current[relative]
        )
        expected_missing = sorted(relative for relative in current if relative not in installed_baseline)
        self.assertGreater(len(expected_differing), 0)
        self.assertEqual(
            expected_missing,
            [
                "agents/project-brain.md",
                "skills/project-brain/references/sensitivity.md",
                "skills/project-brain/templates/source-catalog.md",
            ],
        )

        home = self.home
        dry = self.run_cli(
            "install", "--harness", "opencode", "--home", str(home), "--dry-run"
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn(
            f"⚠️ OpenCode: {len(expected_differing)} installed files differ from this version.",
            dry.stdout,
        )
        for relative in expected_differing:
            self.assertIn(str(profile / relative), dry.stdout)
        self.assertIn("Refusing to overwrite differing files; no files will be written for this harness.", dry.stdout)
        self.assertIn("Dry run; no files created.", dry.stdout)
        self.assertEqual(tree_state(profile), baseline_state)
        self.assertEqual(tree_state(root, exclude_git=True), project_state)

        refused = self.run_cli(
            "install", "--harness", "opencode", "--home", str(home), "--yes"
        )
        self.assertEqual(refused.returncode, 1)
        self.assertIn("Refusing to overwrite differing files", refused.stdout)
        self.assertEqual(tree_state(profile), baseline_state)
        self.assertEqual(tree_state(root, exclude_git=True), project_state)

        init = self.run_cli("--root", str(root), "init")
        self.assertEqual(init.returncode, 0, init.stderr)
        self.assertIn("created 0 files", init.stdout)
        self.assertEqual(tree_state(root, exclude_git=True), project_state)

        lint = self.run_cli("--root", str(root), "lint")
        self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)
        self.assertIn("0 issue(s)", lint.stdout)
        self.assertEqual(tree_state(root, exclude_git=True), project_state)

        inbox = self.run_cli("--root", str(root), "curate", "inbox")
        self.assertEqual(inbox.returncode, 0, inbox.stderr)
        self.assertIn("Preview only.", inbox.stdout)
        self.assertEqual(tree_state(root, exclude_git=True), project_state)

        # Test-only recovery simulation, not a documented README rollback path.
        backup = self.base / "profile-backup"
        shutil.copytree(profile, backup, copy_function=shutil.copy2)
        remove_managed(profile)
        self.assertEqual(
            sorted(tree_bytes(profile)),
            sorted(["opencode.json", "skills/user-note/SKILL.md"]),
        )

        upgraded = self.run_cli(
            "install", "--harness", "opencode", "--home", str(home), "--yes"
        )
        self.assertEqual(upgraded.returncode, 0, upgraded.stderr)
        self.assertIn(f"Installed {len(current)} files.", upgraded.stdout)
        expected_upgraded = {
            "opencode.json": baseline_profile["opencode.json"],
            "skills/user-note/SKILL.md": baseline_profile["skills/user-note/SKILL.md"],
            **current,
        }
        self.assertEqual(tree_bytes(profile), expected_upgraded)
        self.assertEqual(tree_state(root, exclude_git=True), project_state)
        self.assertNotIn("skills/project-brain/templates/source-catalog.md", baseline_profile)

        repeat = self.run_cli(
            "install", "--harness", "opencode", "--home", str(home)
        )
        self.assertEqual(repeat.returncode, 0, repeat.stderr)
        self.assertIn("already installed and up to date — nothing to do.", repeat.stdout)
        upgraded_state = tree_state(profile)
        repeat_again = self.run_cli(
            "install", "--harness", "opencode", "--home", str(home)
        )
        self.assertEqual(repeat_again.returncode, 0, repeat_again.stderr)
        self.assertEqual(tree_state(profile), upgraded_state)

        remove_managed(profile)
        for relative in MANAGED_PROFILE_PATHS:
            source = backup / relative
            destination = profile / relative
            if source.is_dir():
                shutil.copytree(source, destination, copy_function=shutil.copy2)
            elif source.exists():
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
        self.assertEqual(tree_state(profile), baseline_state)
        self.assertEqual(tree_state(root, exclude_git=True), project_state)
        self.assertEqual(
            hashlib.sha256(
                (root / f"knowledge/inbox/{LEGACY_PENDING_ID}.md").read_bytes()
            ).hexdigest(),
            LEGACY_PENDING_DIGEST,
        )
        self.assertFalse(self.marker.exists())

    def test_legacy_raw_inbox_file_is_preserved(self) -> None:
        """An arbitrary legacy raw file is never rewritten, moved, or deleted.

        The model-run refusal that keeps a harness away from raw inbox
        material is covered by the dedicated guard tests, so this upgrade test
        stays independent of that behavior.
        """
        root = self.make_baseline_repository()
        raw_path = root / LEGACY_RAW_PATH
        raw_path.write_text(LEGACY_RAW_CONTENT, encoding="utf-8")
        receipt_path = root / f"knowledge/inbox/{LEGACY_PENDING_ID}.md"
        project_state = tree_state(root, exclude_git=True)

        scan = classify_inbox(root, load_config(root))
        by_path = {item.path: item for item in scan.inputs}
        raw_item = by_path[LEGACY_RAW_PATH]
        self.assertEqual(raw_item.kind, "raw")
        self.assertEqual(raw_item.status, "pending")
        self.assertEqual(raw_item.digest, LEGACY_RAW_DIGEST)
        self.assertEqual(raw_item.input_id, raw_input_id(LEGACY_RAW_PATH))
        self.assertFalse(raw_item.eligible_for_model)
        self.assertEqual(
            pending_inbox(root, load_config(root)),
            [f"knowledge/inbox/{LEGACY_PENDING_ID}.md"],
        )
        self.assertEqual(
            by_path[f"knowledge/inbox/{LEGACY_PENDING_ID}.md"].digest,
            LEGACY_PENDING_DIGEST,
        )

        lint = self.run_cli("--root", str(root), "lint")
        self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)
        self.assertIn("0 issue(s)", lint.stdout)

        installed = self.run_cli(
            "install", "--harness", "opencode", "--home", str(self.home), "--yes"
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)

        self.assertEqual(raw_path.read_bytes(), LEGACY_RAW_CONTENT.encode("utf-8"))
        self.assertEqual(
            hashlib.sha256(raw_path.read_bytes()).hexdigest(),
            LEGACY_RAW_DIGEST,
        )
        self.assertEqual(
            hashlib.sha256(receipt_path.read_bytes()).hexdigest(),
            LEGACY_PENDING_DIGEST,
        )
        self.assertEqual(tree_state(root, exclude_git=True), project_state)
        self.assertFalse(self.marker.exists())

    def test_customized_asset_conflict_is_refused_without_any_writes(self) -> None:
        home = self.home
        installed = self.run_cli(
            "install", "--harness", "opencode", "--home", str(home), "--yes"
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertIn(f"Installed {len(current_bundle())} files.", installed.stdout)

        profile = self.home / ".config" / "opencode"
        customized = profile / "skills" / "project-brain" / "SKILL.md"
        customized.write_bytes(b"# locally customized skill\n")
        before = tree_state(profile)

        dry = self.run_cli(
            "install", "--harness", "opencode", "--home", str(home), "--dry-run"
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("⚠️ OpenCode: 1 installed files differ from this version.", dry.stdout)
        self.assertIn(str(customized), dry.stdout)
        self.assertIn("Refusing to overwrite differing files; no files will be written for this harness.", dry.stdout)
        self.assertIn("Dry run; no files created.", dry.stdout)
        self.assertEqual(tree_state(profile), before)

        refused = self.run_cli(
            "install", "--harness", "opencode", "--home", str(home), "--yes"
        )
        self.assertEqual(refused.returncode, 1)
        self.assertIn("Refusing to overwrite differing files", refused.stdout)
        self.assertEqual(tree_state(profile), before)
        self.assertEqual(customized.read_bytes(), b"# locally customized skill\n")
        self.assertFalse(self.marker.exists())

    def test_readme_interactive_install_pty_in_disposable_fake_home(self) -> None:
        self.assertIn(
            "`pb install`",
            GUIDE.read_text(encoding="utf-8"),
        )
        profile = self.home / ".config" / "opencode"

        declined, declined_output = self.pty_install()
        declined.expect_exact("Choose integrations")
        declined.send(" \r")
        declined.expect_exact("Install these integrations?")
        declined.send("\r")
        declined.expect(pexpect.EOF)
        declined.close()
        self.assertEqual(declined.exitstatus, 0, declined_output.getvalue())
        self.assertIn("Cancelled.", declined_output.getvalue())
        self.assertFalse(profile.exists())
        self.assertFalse(self.marker.exists())

        installed, installed_output = self.pty_install()
        installed.expect_exact("Choose integrations")
        installed.send(" \r")
        installed.expect_exact("Install these integrations?")
        installed.send("y\r")
        installed.expect(pexpect.EOF)
        installed.close()
        self.assertEqual(installed.exitstatus, 0, installed_output.getvalue())
        current = current_bundle()
        self.assertIn(f"Installed {len(current)} files.", installed_output.getvalue())
        self.assertEqual(tree_bytes(profile), current)
        self.assertFalse(self.marker.exists())

        upgraded_state = tree_state(profile)
        repeat, repeat_output = self.pty_install()
        repeat.expect_exact("Choose integrations")
        repeat.send(" \r")
        repeat.expect(pexpect.EOF)
        repeat.close()
        self.assertEqual(repeat.exitstatus, 0, repeat_output.getvalue())
        self.assertIn("already installed and up to date", repeat_output.getvalue())
        self.assertNotIn("Install these integrations?", repeat_output.getvalue())
        self.assertEqual(tree_state(profile), upgraded_state)
        self.assertFalse(self.marker.exists())

    def test_interactive_pty_refuses_baseline_upgrade_and_cancels_cleanly(self) -> None:
        profile = self.make_baseline_profile()
        baseline_state = tree_state(profile)

        refused, refused_output = self.pty_install()
        refused.expect_exact("Choose integrations")
        self.assertIn("files differ from this version", refused_output.getvalue())
        refused.send(" \r")
        refused.expect(pexpect.EOF)
        refused.close()
        self.assertEqual(refused.exitstatus, 1, refused_output.getvalue())
        self.assertIn("Refusing to overwrite differing files", refused_output.getvalue())
        self.assertNotIn("Install these integrations?", refused_output.getvalue())
        self.assertEqual(tree_state(profile), baseline_state)
        self.assertFalse(self.marker.exists())

        cancel_home = self.base / "cancel-home"
        cancel_home.mkdir()
        cancelled, cancelled_output = self.pty_install(cancel_home)
        cancelled.expect_exact("Choose integrations")
        cancelled.send("\x03")
        cancelled.expect(pexpect.EOF)
        cancelled.close()
        self.assertEqual(cancelled.exitstatus, 130, cancelled_output.getvalue())
        self.assertEqual(list(cancel_home.iterdir()), [])
        self.assertFalse(self.marker.exists())

    def test_readme_curate_run_verbatim_with_fake_harness_and_no_network(self) -> None:
        self.assertIn("docs/getting-started.md", README.read_text(encoding="utf-8"))
        command = self.guide_line(
            "python -m projectbrain --root /path/to/project curate initial --run"
        )

        repo = self.base / "curate-repo"
        repo.mkdir()
        self.git(repo, "init", "-q")
        (repo / "README.md").write_text("# Synthetic curation project\n", encoding="utf-8")
        init = self.run_cli("--root", str(repo), "init")
        self.assertEqual(init.returncode, 0, init.stderr)
        configure = self.run_cli(
            "--root", str(repo), "configure", "--harness", "opencode", "--model", "provider/model"
        )
        self.assertEqual(configure.returncode, 0, configure.stderr)

        curation_bin = self.base / "curation-bin"
        curation_bin.mkdir()
        record_path = self.base / "curation-invocation.json"
        recorder = (
            "import json, os, re, sys\n"
            "from pathlib import Path\n"
            "prompt = sys.argv[-1]\n"
            "match = re.search(\n"
            "    r'Input manifest \\(JSON path, relative to repository\\): (\"[^\"]+\")\\n',\n"
            "    prompt,\n"
            ")\n"
            "relative = json.loads(match.group(1)) if match else None\n"
            "root = Path(os.environ['PB_CURATE_ROOT'])\n"
            "manifest = root / relative if relative else None\n"
            "exists = bool(manifest and manifest.is_file())\n"
            "payload = {\n"
            "    'fake': 'offline-recorder',\n"
            "    'argv': sys.argv[1:],\n"
            "    'cwd': os.getcwd(),\n"
            "    'home': os.environ.get('HOME'),\n"
            "    'xdg_config_home': os.environ.get('XDG_CONFIG_HOME'),\n"
            "    'path': os.environ.get('PATH'),\n"
            "    'manifest_relative': relative,\n"
            "    'manifest_exists': exists,\n"
            "    'manifest_content': (\n"
            "        json.loads(manifest.read_text(encoding='utf-8')) if exists else None\n"
            "    ),\n"
            "}\n"
            "Path(os.environ['PB_CURATE_RECORD']).write_text(\n"
            "    json.dumps(payload), encoding='utf-8'\n"
            ")\n"
            "sys.exit(0)\n"
        )
        fake = curation_bin / "opencode"
        fake.write_text(
            "#!/bin/sh\n"
            f"exec {shlex.quote(sys.executable)} -c {shlex.quote(recorder)} \"$@\"\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        env = {
            **self.env,
            "PATH": os.pathsep.join([str(curation_bin), self.env["PATH"]]),
            "TERM": "xterm-256color",
            "NO_COLOR": "1",
            "PROMPT_TOOLKIT_NO_CPR": "1",
            "PB_CURATE_ROOT": str(repo),
            "PB_CURATE_RECORD": str(record_path),
        }

        run_command = command.replace("/path/to/project", shlex.quote(str(repo)))
        child, transcript = self.pty_shell(run_command, cwd=repo, env=env)
        child.expect_exact("Run this curation plan?")
        child.send("y\r")
        child.expect(pexpect.EOF)
        child.close()
        self.assertEqual(child.exitstatus, 0, transcript.getvalue())
        self.assertIn("Harness completed; post-run lint passed.", transcript.getvalue())
        self.assertFalse(self.marker.exists())

        record = json.loads(record_path.read_text(encoding="utf-8"))
        root = str(repo.resolve())
        self.assertEqual(record["fake"], "offline-recorder")
        self.assertEqual(record["cwd"], root)
        self.assertEqual(record["home"], str(self.home))
        self.assertEqual(record["xdg_config_home"], str(self.home / ".config"))
        self.assertEqual(record["path"].split(os.pathsep)[0], str(curation_bin))
        self.assertIn("run", record["argv"])
        self.assertNotIn("--dir", record["argv"])
        self.assertEqual(
            record["argv"][record["argv"].index("--model") + 1],
            "provider/model",
        )
        prompt = record["argv"][-1]
        self.assertIn("Project Brain curation mode: initial", prompt)
        self.assertIn(f"Repository: {root}", prompt)
        self.assertIn(
            str(PROJECT / "projectbrain" / "assets" / "skills" / "project-brain" / "SKILL.md"),
            prompt,
        )
        self.assertRegex(record["manifest_relative"], r"^\.projectbrain-curation-.+\.json$")
        self.assertTrue(record["manifest_exists"])
        self.assertIn("README.md", record["manifest_content"])
        self.assertFalse((self.home / ".config" / "opencode").exists())
        self.assertFalse((self.home / ".hermes").exists())
        self.assertFalse((repo / ".projectbrain.lock").exists())
        self.assertEqual(list(repo.glob(".projectbrain-curation-*")), [])

    def test_readme_commands_verbatim_in_disposable_environment(self) -> None:
        text = README.read_text(encoding="utf-8")
        blocks = [block for block in shell_blocks(text) if SAMPLE_MARKER in block.splitlines()]
        self.assertEqual(len(blocks), 1)
        head, separator, sample = blocks[0].partition(SAMPLE_MARKER)
        self.assertTrue(separator, blocks[0])
        self.assertIn("git clone https://github.com/HumanFace-Tech/projectbrain.git", head)
        self.assertIn("python -m pip install .", head)
        self.assertEqual(
            sample.splitlines(),
            [
                "",
                'cd "$sample"',
                "git init -q",
                "printf '# Demo parser\\n\\nFacts are written as one JSON object per line.\\n' > README.md",
                "pb init",
                "pb capture --summary 'Facts are written as one JSON object per line.' --source README.md",
                "pb curate inbox",
            ],
        )

        before = {path.name for path in self.tmp.iterdir()}
        sample_run = self.run_shell(SAMPLE_MARKER + sample, cwd=PROJECT, errexit=True)
        self.assertEqual(sample_run.returncode, 0, sample_run.stdout + sample_run.stderr)
        created = sorted({path.name for path in self.tmp.iterdir()} - before)
        self.assertEqual(len(created), 1)
        sample_root = self.tmp / created[0]
        self.assertEqual(
            (sample_root / "README.md").read_text(encoding="utf-8"),
            "# Demo parser\n\nFacts are written as one JSON object per line.\n",
        )
        self.assertTrue((sample_root / ".projectbrain.toml").is_file())
        self.assertTrue((sample_root / "knowledge" / "index.md").is_file())
        captured = sorted((sample_root / "knowledge" / "inbox").glob("capture-*.md"))
        self.assertEqual(len(captured), 1)
        self.assertIn(
            "Facts are written as one JSON object per line.",
            captured[0].read_text(encoding="utf-8"),
        )
        self.assertIn("Preview only.", sample_run.stdout)
        self.assertFalse((sample_root / ".projectbrain.lock").exists())
        self.assertEqual(list(sample_root.glob(".projectbrain-curation-*")), [])
        self.assertFalse((self.home / ".config" / "opencode").exists())
        self.assertFalse(self.marker.exists())

        repo = self.base / "readme-repo"
        repo.mkdir()
        self.git(repo, "init", "-q")
        (repo / "README.md").write_text("# README fixture project\n", encoding="utf-8")
        (repo / "docs").mkdir()
        (repo / "docs" / "design.md").write_text("# Design\n\nAuthoritative design.\n", encoding="utf-8")
        (repo / "src").mkdir()
        (repo / "src" / "session.py").write_text("# Session cache\n", encoding="utf-8")

        setup_block = self.guide_block(
            "python -m projectbrain --root /path/to/project init",
            "python -m projectbrain --root /path/to/project configure --harness opencode --model provider/model",
            "python -m projectbrain --root /path/to/project curate initial",
        )
        setup = self.run_shell(
            setup_block.replace("/path/to/project", shlex.quote(str(repo))),
            cwd=repo, errexit=True,
        )
        self.assertEqual(setup.returncode, 0, setup.stdout + setup.stderr)
        self.assertTrue((repo / ".projectbrain.toml").is_file())
        self.assertTrue((repo / "knowledge" / "index.md").is_file())
        self.assertEqual(load_config(repo).model, "provider/model")
        self.assertIn("Preview only.", setup.stdout)
        self.assertFalse((repo / ".projectbrain.lock").exists())
        self.assertEqual(list(repo.glob(".projectbrain-curation-*")), [])

        discover_block = self.guide_block(
            "python -m projectbrain init",
            "python -m projectbrain discover",
        )
        discover = self.run_shell(discover_block, cwd=repo, errexit=True)
        self.assertEqual(discover.returncode, 0, discover.stdout + discover.stderr)
        self.assertIn('"assessment": "candidate-documents"', discover.stdout)
        self.assertIn('"README.md"', discover.stdout)

        status_block = self.guide_block(
            "python -m projectbrain --root /path/to/project status",
            "git diff",
            "python -m projectbrain --root /path/to/project curate initial",
        )
        status = self.run_shell(
            status_block.replace("/path/to/project", shlex.quote(str(repo))),
            cwd=repo, errexit=True,
        )
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertIn('"pending_receipts":', status.stdout)
        self.assertIn('"git":', status.stdout)

        lint_command = self.guide_inline(
            "python -m projectbrain --root /path/to/project lint"
        )
        lint = self.run_shell(
            lint_command.replace("/path/to/project", shlex.quote(str(repo))), cwd=repo
        )
        self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)
        self.assertIn("0 issue(s)", lint.stdout)

        capture_block = self.guide_block(
            "python -m projectbrain capture \\",
            "  --summary 'The service now rejects expired sessions before reading the cache.' \\",
            "  --source src/session.py",
            "python -m projectbrain curate inbox",
        )
        capture = self.run_shell(capture_block, cwd=repo, errexit=True)
        self.assertEqual(capture.returncode, 0, capture.stdout + capture.stderr)
        self.assertIn("knowledge/inbox/capture-", capture.stdout)
        self.assertIn("Preview only.", capture.stdout)
        captured = list((repo / "knowledge/inbox").glob("capture-*.md"))
        self.assertEqual(len(captured), 1)
        self.assertIn(
            "The service now rejects expired sessions before reading the cache.",
            captured[0].read_text(encoding="utf-8"),
        )
        self.assertFalse((repo / ".projectbrain.lock").exists())
        self.assertEqual(list(repo.glob(".projectbrain-curation-*")), [])

        install_line = self.guide_line(
            "python -m projectbrain install --harness opencode --dry-run"
        )
        install = self.run_shell(install_line, cwd=repo)
        self.assertEqual(install.returncode, 0, install.stderr)
        self.assertIn("Dry run; no files created.", install.stdout)
        self.assertFalse((self.home / ".config" / "opencode").exists())

        fake_home_line = self.guide_line(
            "python -m projectbrain install --harness opencode --home /tmp/pb-test-home --dry-run"
        )
        unique_home = self.base / "readme-fake-home"
        self.assertFalse(unique_home.exists())
        fake_home_dry = self.run_shell(
            fake_home_line.replace("/tmp/pb-test-home", shlex.quote(str(unique_home))),
            cwd=repo,
        )
        self.assertEqual(fake_home_dry.returncode, 0, fake_home_dry.stderr)
        self.assertIn("Dry run; no files created.", fake_home_dry.stdout)
        self.assertFalse(unique_home.exists())

        menu_line = self.guide_line("pb")
        help_result = self.run_shell(menu_line, cwd=repo)
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("usage:", help_result.stdout.lower())

        self.assertFalse((self.home / ".config" / "projectbrain").exists())
        self.assertFalse(self.marker.exists())

    def test_readme_pip_install_runs_offline_in_disposable_venv(self) -> None:
        """The README install command succeeds offline from a copied source tree."""
        command = "python -m pip install ."
        self.assertIn(command, README.read_text(encoding="utf-8"))

        wheelhouse = offline_wheelhouse()
        if wheelhouse is None:
            self.skipTest(
                "no local wheelhouse provides setuptools>=68 and wheel; "
                "the offline README install cannot be exercised"
            )
        unsatisfied = unsatisfied_dependencies()
        if unsatisfied:
            self.skipTest(
                "runtime dependencies unavailable for an offline install: "
                + ", ".join(unsatisfied)
            )

        before = checkout_state()
        source = self.base / "pip-src"
        source.mkdir()
        shutil.copy2(PROJECT / "pyproject.toml", source / "pyproject.toml")
        shutil.copy2(PROJECT / "README.md", source / "README.md")
        shutil.copy2(PROJECT / "LICENSE", source / "LICENSE")
        shutil.copytree(
            PROJECT / "projectbrain",
            source / "projectbrain",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        self.assertEqual(
            sorted(path.name for path in source.iterdir()),
            ["LICENSE", "README.md", "projectbrain", "pyproject.toml"],
        )
        self.assertEqual(
            (source / "README.md").read_bytes(),
            (PROJECT / "README.md").read_bytes(),
        )
        self.assertEqual(
            (source / "LICENSE").read_bytes(),
            (PROJECT / "LICENSE").read_bytes(),
        )

        venv_dir = self.base / "pip-venv"
        create = subprocess.run(
            [sys.executable, "-m", "venv", "--system-site-packages", str(venv_dir)],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )
        if create.returncode != 0:
            self.skipTest(
                f"a disposable virtual environment could not be created: {create.stderr.strip()}"
            )
        venv_python = venv_dir / "bin" / "python"
        self.assertTrue(venv_python.exists())

        pip_env = {
            "PATH": os.pathsep.join([str(venv_dir / "bin"), os.defpath]),
            "HOME": str(self.home),
            "TMPDIR": str(self.tmp),
            "LC_ALL": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PIP_NO_INDEX": "1",
            "PIP_FIND_LINKS": str(wheelhouse),
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PIP_NO_INPUT": "1",
            "PIP_RETRIES": "0",
            "PIP_TIMEOUT": "5",
            "PIP_CACHE_DIR": str(self.base / "pip-cache"),
            "http_proxy": "http://127.0.0.1:1",
            "https_proxy": "http://127.0.0.1:1",
            "no_proxy": "",
        }

        dependency_names = [
            re.split(r"[<>=!~\[;\s]", specification, maxsplit=1)[0]
            for specification in declared_dependencies()
        ]
        visible = subprocess.run(
            [str(venv_python), "-c", VENV_DEPENDENCY_VISIBILITY, *dependency_names],
            cwd=str(self.base),
            env=pip_env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(visible.returncode, 0, visible.stderr)
        if visible.stdout.strip():
            self.skipTest(
                "runtime dependencies are not visible inside the disposable virtual "
                "environment: " + ", ".join(visible.stdout.split())
            )

        bootstrap = subprocess.run(
            [
                str(venv_python),
                "-m",
                "pip",
                "install",
                "--no-index",
                "--find-links",
                str(wheelhouse),
                "setuptools>=68",
                "wheel",
            ],
            env=pip_env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(bootstrap.returncode, 0, bootstrap.stdout + bootstrap.stderr)

        install = subprocess.run(
            [str(venv_python), "-m", "pip", "install", "."],
            cwd=str(source),
            env=pip_env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(install.returncode, 0, install.stdout + install.stderr)
        self.assertIn("Successfully installed projectbrain", install.stdout)
        self.assertIn(str(wheelhouse), install.stdout)
        self.assertNotIn("Downloading", install.stdout)

        inspect = subprocess.run(
            [
                str(venv_python),
                "-c",
                (
                    "import importlib.metadata as metadata, pathlib, projectbrain; "
                    "print(pathlib.Path(projectbrain.__file__).resolve()); "
                    "print(metadata.version('projectbrain'))"
                ),
            ],
            cwd=str(self.base),
            env=pip_env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(inspect.returncode, 0, inspect.stderr)
        installed_path, installed_version = inspect.stdout.splitlines()[:2]
        self.assertTrue(installed_path.startswith(str(venv_dir)), installed_path)
        self.assertEqual(installed_version, "0.1.0")

        source_assets = source / "projectbrain" / "assets"
        installed_assets = Path(installed_path).parent / "assets"
        expected_assets = {
            path.relative_to(source_assets).as_posix(): path.read_bytes()
            for path in source_assets.rglob("*")
            if path.is_file()
        }
        installed_assets_files = {
            path.relative_to(installed_assets).as_posix(): path.read_bytes()
            for path in installed_assets.rglob("*")
            if path.is_file()
        }
        self.assertGreater(len(expected_assets), 0)
        self.assertEqual(installed_assets_files, expected_assets)

        backend = subprocess.run(
            [str(venv_python), "-c", "import setuptools; print(setuptools.__version__)"],
            cwd=str(self.base),
            env=pip_env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(backend.returncode, 0, backend.stderr)
        backend_parts = backend.stdout.strip().split(".")
        backend_version = (
            int(backend_parts[0]),
            int(backend_parts[1]) if len(backend_parts) > 1 else 0,
        )
        if backend_version >= (77,):
            # PEP 639 license-file inclusion ships the copied LICENSE file.
            dist_info = sorted(
                (venv_dir / "lib").glob(
                    "python*/site-packages/projectbrain-*.dist-info"
                )
            )
            self.assertEqual(len(dist_info), 1)
            licenses = sorted(
                path.name for path in (dist_info[0] / "licenses").iterdir()
            )
            self.assertIn("LICENSE", licenses)

        console_script = venv_dir / "bin" / "pb"
        self.assertTrue(console_script.exists())
        helped = subprocess.run(
            [str(console_script), "--help"],
            cwd=str(self.base),
            env=pip_env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(helped.returncode, 0, helped.stderr)
        self.assertIn("usage:", helped.stdout)

        self.assertEqual(checkout_state(), before)
        self.assertFalse((self.home / ".config" / "opencode").exists())
        self.assertFalse(self.marker.exists())

    def test_readme_blocked_commands_are_not_run_unsafely(self) -> None:
        readme = README.read_text(encoding="utf-8")
        for command in (
            "git clone https://github.com/HumanFace-Tech/projectbrain.git",
            "python -m venv .venv",
            ". .venv/bin/activate",
            "python -m pip install .",
        ):
            self.assertIn(command, readme)

        guide = GUIDE.read_text(encoding="utf-8")
        self.assertIn(
            "python -m projectbrain install --harness opencode --home /tmp/pb-test-home",
            [line.strip() for line in guide.splitlines()],
        )


if __name__ == "__main__":
    unittest.main()
