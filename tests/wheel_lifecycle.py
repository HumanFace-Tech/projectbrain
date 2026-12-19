from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import venv
import zipfile
from pathlib import Path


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
                f"#!{python}\nimport json, os, sys\n"
                "if os.path.basename(sys.argv[0]) == 'hermes':\n"
                "    assert sys.argv[1:4] == ['chat', '--oneshot', '-q']\n"
                f"with open({str(record)!r}, 'a') as stream:\n"
                "    stream.write(json.dumps({'argv': sys.argv, 'cwd': os.getcwd(),"
                " 'pwd': os.environ.get('PWD')}) + '\\n')\n",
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
        capture_path = command("capture", "--summary", "Approved test evidence", "--source", "README.md").strip()
        command("status")
        command("configure", "--harness", "opencode", "--model", "fake/model")
        assert "Preview only" in command("curate", "initial")
        assert not record.exists()
        command("curate", "inbox", "--run", "--yes")
        command("configure", "--harness", "hermes", "--model", "fake-model", "--provider", "fake-provider")
        command("curate", "full", "--run", "--yes")
        assert "status: pending" in (repo / capture_path).read_text()
        assert not (repo / ".projectbrain.lock").exists()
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
        assert calls[0]["argv"][1:3] == ["run", "--dir"]
        assert calls[0]["argv"][calls[0]["argv"].index("--dir") + 1] == str(repo)
        assert not list(repo.glob(".projectbrain-curation-*"))
        print(f"Wheel assets, declared prompt dependencies, installed inline selection and CLI lifecycle passed ({'fixture' if fixture else 'bundled'} assets).")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture-assets", action="store_true")
    verify(parser.parse_args().fixture_assets)
