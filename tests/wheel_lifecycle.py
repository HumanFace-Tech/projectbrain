from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import venv
import zipfile
from pathlib import Path

SOURCE = "parser.md"
SOURCE_TITLE = "Demo parser"
SOURCE_TEXT = """# Demo parser

Facts are written as one JSON object per line.

## Documented cases

- skips truncated line and exits with code 2
"""
FACTS = (
    "Facts are written as one JSON object per line.",
    "skips truncated line and exits with code 2",
)

FAKE_HARNESS = '''#!{python}
import json
import os
import re
import sys
from pathlib import Path

MANIFEST_MARKER = "Input manifest (JSON path, relative to repository): "
KNOWLEDGE_MARKER = "Knowledge path: "


def receipt_parts(text):
    fields = {}
    evidence = []
    for line in text.splitlines():
        if line.startswith("- `"):
            evidence.append(line.strip("- `"))
        elif ": " in line:
            key, value = line.split(": ", 1)
            fields.setdefault(key, value)
    return fields, evidence


def stated_fact(root, source, fact):
    path = root / source
    if not path.is_file() or not fact:
        return ""
    for line in path.read_text(encoding="utf-8").splitlines():
        if fact in line:
            return line.strip().lstrip("- ").strip()
    return ""


def source_title(root, source):
    path = root / source
    if not path.is_file():
        return ""
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return ""


def draft_shelf_pages(root):
    prompt = next((argument for argument in sys.argv if MANIFEST_MARKER in argument), "")
    if not prompt:
        return
    manifest = prompt.split(MANIFEST_MARKER, 1)[1].split("\\n", 1)[0].strip().strip('"')
    knowledge = prompt.split(KNOWLEDGE_MARKER, 1)[1].split("\\n", 1)[0].strip()
    inputs = json.loads((root / manifest).read_text(encoding="utf-8"))
    pages = {}
    for receipt in [path for path in inputs if path.startswith(knowledge + "/inbox/")]:
        fields, evidence = receipt_parts((root / receipt).read_text(encoding="utf-8"))
        fact = fields.get("summary", "").strip('"')
        for source in evidence:
            stated = stated_fact(root, source, fact)
            if not stated:
                continue
            pages.setdefault(source, []).append((stated, receipt))
    for source, facts in pages.items():
        title = source_title(root, source) or source
        identifier = re.sub(r"[^a-z0-9]+", "-", Path(source).stem.casefold()).strip("-")
        target = root / knowledge / "concepts" / f"{identifier}.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "---",
            f"id: {identifier}",
            f"title: {json.dumps(title)}",
            "type: concept",
            "status: draft",
            "---",
            "",
            f"# {title}",
            "",
            "Facts carried by the approved captures, cited to the original source.",
            "",
        ]
        for stated, receipt in facts:
            lines.append(f"- {stated} (source: `{source}`; capture: `{receipt}`)")
        lines.append("")
        target.write_text("\\n".join(lines), encoding="utf-8")


def main():
    if os.path.basename(sys.argv[0]) == "hermes":
        assert sys.argv[1:4] == ["chat", "--oneshot", "-q"]
    with open({record}, "a") as stream:
        stream.write(
            json.dumps({"argv": sys.argv, "cwd": os.getcwd(), "pwd": os.environ.get("PWD")})
            + "\\n"
        )
    if os.path.basename(sys.argv[0]) == "opencode":
        draft_shelf_pages(Path(os.getcwd()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def run(argv: list[str], cwd: Path, env: dict[str, str]) -> str:
    result = subprocess.run(argv, cwd=cwd, env=env, text=True, capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError(f"{argv!r}\n{result.stdout}\n{result.stderr}")
    return result.stdout


def fixture_assets(source: Path) -> None:
    assets = source / "projectbrain/assets"
    files = {
        "skills/project-brain/SKILL.md": "# Project Brain\nRead references/deep/workflow.md.\n",
        "skills/project-brain/references/deep/workflow.md": "Preserve source authority.\n",
        "skills/project-brain/templates/page.md": "# Template\n",
        "opencode/commands/curate.md": "# Curate\n",
        "opencode/agents/project-brain-curator.md": "# Curator\n",
        "opencode/agents/project-brain.md": "# Project Brain\n",
    }
    for name, text in files.items():
        path = assets / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def verify(fixture: bool) -> None:
    project = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="pb-wheel-") as temp:
        base = Path(temp)
        source = base / "source"
        source.mkdir()
        shutil.copy2(project / "pyproject.toml", source)
        shutil.copytree(project / "projectbrain", source / "projectbrain", ignore=shutil.ignore_patterns("__pycache__"))
        if fixture:
            shutil.rmtree(source / "projectbrain/assets", ignore_errors=True)
            fixture_assets(source)
        if not (source / "projectbrain/assets/skills/project-brain/SKILL.md").exists():
            raise RuntimeError("bundled assets are not available; --fixture-assets verifies packaging with isolated fixtures")
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            env.pop(name, None)
        wheels = base / "wheels"
        run([sys.executable, "-m", "build", "--wheel", "--outdir", str(wheels), str(source)], base, env)
        wheel = next(wheels.glob("*.whl"))
        with zipfile.ZipFile(wheel) as archive:
            members = set(archive.namelist())
            for asset in (source / "projectbrain/assets").rglob("*"):
                if asset.is_file() and asset.relative_to(source).as_posix() not in members:
                    raise AssertionError(f"asset missing from wheel: {asset}")
        environment = base / "venv"
        venv.EnvBuilder(with_pip=True).create(environment)
        python = environment / "bin/python"
        pb = environment / "bin/pb"
        run([sys.executable, "-m", "pip", "download", "--dest", str(wheels), "questionary==2.1.1"], base, env)
        run([str(python), "-m", "pip", "install", "--no-index", "--find-links", str(wheels), str(wheel)], base, env)
        run([str(python), "-m", "pip", "check"], base, env)
        repo = base / "repo"
        repo.mkdir()
        run(["git", "init", "-q"], repo, env)
        (repo / "README.md").write_text("# Fixture project\n", encoding="utf-8")
        (repo / SOURCE).write_text(SOURCE_TEXT, encoding="utf-8")
        home = base / "home"
        home.mkdir()
        prompt_check = (
            "import importlib.metadata, importlib.util, sys\n"
            "from pathlib import Path\n"
            "import questionary, projectbrain.prompts\n"
            "from prompt_toolkit.input import create_pipe_input\n"
            "from prompt_toolkit.output import DummyOutput\n"
            "assert importlib.metadata.version('questionary') == '2.1.1'\n"
            "assert str(Path(sys.prefix)) in projectbrain.prompts.__file__\n"
            "assert importlib.util.find_spec('textual') is None\n"
            "assert importlib.util.find_spec('rich') is None\n"
            "with create_pipe_input() as pipe:\n"
            "    pipe.send_text('\\x1b[B\\r')\n"
            "    assert questionary.select('Choose', choices=['one', 'two'], "
            "input=pipe, output=DummyOutput()).unsafe_ask() == 'two'\n"
        )
        run([str(python), "-c", prompt_check], base, env)
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / "xdg"),
                   OPENCODE_CONFIG_DIR=str(home / "native-open"), HERMES_HOME=str(home / "native-hermes"))
        fake_bin = base / "bin"
        fake_bin.mkdir()
        record = base / "calls.jsonl"
        for name in ("opencode", "hermes"):
            executable = fake_bin / name
            executable.write_text(
                FAKE_HARNESS.replace("{python}", str(python)).replace(
                    "{record}", repr(str(record))
                ),
                encoding="utf-8",
            )
            executable.chmod(0o755)
        env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
        def command(*args: str) -> str:
            return run([str(pb), *args], repo, env)
        assert run([str(python), "-m", "projectbrain", "--version"], base, env).strip() == "0.1.0"
        command("discover")
        command("init")
        command("init")
        assert "0 issue(s)" in command("lint")
        command("curate", "inbox", "--run", "--yes")
        assert not record.exists()
        captures = [
            command("capture", "--summary", fact, "--source", SOURCE).strip()
            for fact in FACTS
        ]
        assert len(set(captures)) == 2
        for capture, fact in zip(captures, FACTS):
            receipt = (repo / capture).read_text(encoding="utf-8")
            assert re.fullmatch(
                r"capture-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.md",
                Path(capture).name,
            )
            assert "type: capture" in receipt
            assert "status: pending" in receipt
            assert f"summary: {json.dumps(fact)}" in receipt
            assert f"- `{SOURCE}`" in receipt
        before = json.loads(command("status"))
        assert before["pending_receipts"] == 2
        assert before["pending_receipts_exact"] is True
        command("configure", "--harness", "opencode", "--model", "fake/model")
        assert "Preview only" in command("curate", "initial")
        assert not record.exists()
        inbox_output = command("curate", "inbox", "--run", "--yes")
        for guidance in (
            "pb journal record",
            "pb journal begin",
            "pb journal acknowledge",
            ".projectbrain-private/",
            "blocks later model runs",
        ):
            assert guidance in inbox_output
        knowledge = next(
            line.split("=", 1)[1].strip().strip('"')
            for line in (repo / ".projectbrain.toml").read_text(encoding="utf-8").splitlines()
            if line.startswith("knowledge_path")
        )
        shelf = f"{knowledge}/concepts/parser.md"
        page = (repo / shelf).read_text(encoding="utf-8")
        assert SOURCE_TITLE in page
        for capture, fact in zip(captures, FACTS):
            assert f"{fact} (source: `{SOURCE}`; capture: `{capture}`)" in page
        assert set(re.findall(r"capture: `([^`]+)`", page)) == set(captures)
        for capture in captures:
            assert SOURCE_TITLE not in (repo / capture).read_text(encoding="utf-8")
        for fact in FACTS:
            source_hits = run(
                ["git", "grep", "--untracked", "-n", "-F", fact, "--", SOURCE], repo, env,
            )
            assert f"{SOURCE}:" in source_hits
            shelf_hits = run(
                ["git", "grep", "--untracked", "-n", "-F", fact, "--", f"{knowledge}/concepts"],
                repo, env,
            )
            assert f"{shelf}:" in shelf_hits
        after = json.loads(command("status"))
        assert after["pending_receipts"] == 2
        assert after["pending_receipts_exact"] is True
        assert not (repo / ".projectbrain-private").exists()
        assert "0 issue(s)" in command("lint")
        command("configure", "--harness", "hermes", "--model", "fake-model", "--provider", "fake-provider")
        command("curate", "full", "--run", "--yes")
        assert not (repo / ".projectbrain.lock").exists()
        (repo / ".gitignore").write_text(".projectbrain-private/\n", encoding="utf-8")
        versions = {}
        for capture in captures:
            recorded = json.loads(command("journal", "record", capture))
            assert recorded["state"] == "pending"
            digest = hashlib.sha256((repo / capture).read_bytes()).hexdigest()
            assert recorded["digest"] == digest
            input_id = recorded["input_id"]
            versions[capture] = (input_id, digest)
            begun = json.loads(command("journal", "begin", input_id, digest))
            assert begun["state"] == "processing"
            acknowledged = json.loads(command(
                "journal", "acknowledge", input_id, digest,
                "--reviewed-cataloged", "--reviewed-citations", "--reviewed-semantic",
                "--reviewed-lint", "--reviewed-diff",
            ))
            assert acknowledged["state"] == "acknowledged"
        listed = json.loads(command("journal", "list"))["records"]
        assert len(listed) == 2
        for entry in listed:
            input_id, digest = versions[entry["path"]]
            assert entry["input_id"] == input_id
            assert entry["digest"] == digest
            assert entry["state"] == "acknowledged"
            assert entry["archive_path"] is None
            assert entry["transitions"] == ["pending", "processing", "acknowledged"]
        report = json.loads(command("status"))
        assert report["pending_receipts"] == 0
        assert report["pending_receipts_exact"] is True
        for capture in captures:
            assert "status: pending" in (repo / capture).read_text(encoding="utf-8")
        refused = subprocess.run(
            [str(pb), "curate", "inbox", "--run", "--yes"],
            cwd=repo, env=env, text=True, capture_output=True, check=False,
        )
        assert refused.returncode == 1
        assert "curation refused" in refused.stderr
        assert ".projectbrain-private" in refused.stderr
        for harness in ("opencode", "hermes"):
            command("install", "--harness", harness, "--home", str(home / "isolated"), "--dry-run")
            command("install", "--harness", harness, "--home", str(home / "isolated"), "--yes")
            assert "already installed and up to date — nothing to do." in command("install", "--harness", harness, "--home", str(home / "isolated"))
        linked_home = home / "linked"
        linked_profile = linked_home / ".config/opencode"
        linked_profile.parent.mkdir(parents=True)
        profile_target = base / "profile-target"
        profile_target.mkdir()
        linked_profile.symlink_to(profile_target, target_is_directory=True)
        preview = command("install", "--harness", "opencode", "--home", str(linked_home), "--dry-run")
        assert "🔗 Using linked profile:" in preview
        assert str(linked_profile) in preview and str(profile_target) in preview
        assert not list(profile_target.iterdir())
        command("install", "--harness", "opencode", "--home", str(linked_home), "--yes")
        assert (profile_target / "skills/project-brain/SKILL.md").is_file()
        assert "already installed and up to date — nothing to do." in command("install", "--harness", "opencode", "--home", str(linked_home))
        assert not (home / "native-open").exists()
        assert not (home / "native-hermes").exists()
        assert "0 issue(s)" in command("lint")
        calls = [json.loads(line) for line in record.read_text().splitlines()]
        assert len(calls) == 2
        assert all(call["cwd"] == str(repo) for call in calls)
        assert all(call["pwd"] == str(repo) for call in calls)
        assert calls[1]["argv"][1:4] == ["chat", "--oneshot", "-q"]
        assert "--dir" not in calls[1]["argv"]
        assert calls[0]["argv"][1:2] == ["run"]
        assert "--dir" not in calls[0]["argv"]
        assert not list(repo.glob(".projectbrain-curation-*"))
        prompt = next(
            argument for argument in calls[0]["argv"]
            if "Input manifest (JSON path, relative to repository):" in argument
        )
        assert "Acknowledgment is a manual reviewer step" in prompt
        assert "pb journal" not in prompt
        print(
            "Observed: the fake harness drafted one shelf page from two "
            "source-backed captures; manual journal steps acknowledged both; "
            f"{report['pending_receipts']} pending receipt(s); case labels: "
            + "; ".join(FACTS)
        )
        print(f"Wheel assets, declared prompt dependencies, installed inline selection, CLI lifecycle, source-backed shelf drafting and manual journal acknowledgment passed ({'fixture' if fixture else 'bundled'} assets).")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture-assets", action="store_true")
    verify(parser.parse_args().fixture_assets)
