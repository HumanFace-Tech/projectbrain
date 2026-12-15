"""Opt-in curator quality exercise, not a semantic correctness benchmark.

From the checkout, using an environment with Project Brain installed::

    python tests/curator_e2e.py
    python tests/curator_e2e.py --scenario contradiction --run \
        --harness opencode --model provider/model

The first command only prepares a new private repository. The second launches
one curation invocation (not a provider API-call or token-cost limit).
Credentials and permissions come from the native harness;
this script never installs profiles, probes harnesses, or grants permissions.
Every invocation creates new workspaces and retains report.json beside them.
There is no resume/evaluate-arbitrary-path mode. A disposable repo is not a
sandbox. Run live evaluations in an operator-controlled isolation boundary.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from projectbrain.errors import ProjectBrainError
from projectbrain.repository import Config, capture, initialize, read_text
from projectbrain.safepath import reject_symlinks
from projectbrain.validation import metadata, prose, validate

PROJECT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "curator"
SCENARIOS = ("writing", "contradiction")
CONTROLS = {"index.md", "SCHEMA.md", "curation-log.md", "inbox/SCHEMA.md"}
HUMAN_LINE = "Our audience is local gardeners."
ADR_ANCHOR = "adr-001-validate-tokens-locally"
RUBRIC = [
    "Verify every claim against the original evidence, not just matched words.",
    "Writing: weekly English newsletter on Sunday is a plan, not implemented automation.",
    "Contradiction: distinguish accepted local-validation intent from code that delegates a remote-validation request to an injected transport, not proof of real network I/O; leave the conflict unresolved without inventing a rationale.",
    "Check provenance at the ADR-001 heading and code, not only the source file names.",
    "Preserve human meaning, original evidence, and unresolved capture content.",
    "Prefer an existing canonical home; inspect duplicates and index navigation.",
    "Read for useful synthesis, readable prose, and unsupported claims or keyword stuffing.",
]


@dataclass(frozen=True)
class Prepared:
    name: str
    root: Path
    baseline: dict[str, str]
    capture_path: str | None
    capture_text: str | None


@dataclass(frozen=True)
class Execution:
    outcome: str
    returncode: int | None = None


class Cancelled(BaseException):
    """Operator cancellation of a bounded evaluation run."""


def _cancel(signum: int, frame: object) -> None:
    raise Cancelled()


def install_cancellation_handlers() -> None:
    """Turn termination signals into cooperative cancellation.

    SIGINT already raises KeyboardInterrupt. SIGTERM and SIGHUP would kill the
    runner outright and leave the harness child running, so they raise instead
    and let the child process group be cleaned up.
    """
    for signum in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
        if signum is None:
            continue
        try:
            signal.signal(signum, _cancel)
        except (OSError, ValueError):
            pass


def child_environment() -> dict[str, str]:
    # Do not let ambient Git redirects point a disposable operation at real data.
    # Native harness credentials, HOME and provider/permission settings survive.
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def snapshot(root: Path) -> dict[str, str]:
    """Bounded inspection; never follow model-created symlinks or special files."""
    reject_symlinks(root)
    result: dict[str, str] = {}
    visited = 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        base = Path(directory)
        if base == root:
            dirs[:] = [name for name in dirs if name != ".git"]
        visited += len(dirs) + len(files)
        if visited > 5000 or len(base.relative_to(root).parts) > 12:
            raise ValueError("inspection limit")
        for name in dirs + files:
            path = base / name
            mode = path.lstat().st_mode
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise ValueError("unsafe file type")
        for name in files:
            path = base / name
            if path.stat().st_size > 1_000_000:
                raise ValueError("inspection limit")
            result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def prepare_scenario(name: str, destination: Path) -> Prepared:
    """Create, never adopt, a workspace. Expectations stay in this module."""
    if name not in SCENARIOS:
        raise ValueError("unknown scenario")
    destination.mkdir(mode=0o700)  # exist_ok=False, including empty directories.
    subprocess.run(
        ["git", "-c", "init.templateDir=", "init", "-q"], cwd=destination,
        env={**child_environment(), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=True, timeout=15,
    )
    for source in sorted((FIXTURES / name).rglob("*")):
        if source.is_file():
            target = destination / source.relative_to(FIXTURES / name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
    initialize(destination, Config())
    captured = None
    capture_text = None
    if name == "writing":
        captured = capture(
            destination, read_text(destination / "approved-session.txt"),
            ["approved-session.txt", "README.md", "knowledge/editorial-plan.md"],
        ).relative_to(destination).as_posix()
        capture_text = read_text(destination / captured)
    return Prepared(name, destination, snapshot(destination), captured, capture_text)


def command(prepared: Prepared, harness: str, model: str) -> list[str]:
    return [
        sys.executable, "-m", "projectbrain", "curate", "--root", str(prepared.root),
        "inbox" if prepared.name == "writing" else "initial",
        "--run", "--yes", "--model", model, "--harness", harness,
        # Isolate the Project Brain user defaults; the native harness keeps
        # the ambient environment, credentials, and provider settings.
        "--home", str(prepared.root.parent / (prepared.root.name + "-pb-home")),
    ]


def invoke(argv: list[str], timeout: float) -> Execution:
    """One attempt. Discard output, bound the session, and reap the CLI child."""
    try:
        process = subprocess.Popen(
            argv, cwd=PROJECT, env=child_environment(), start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError:
        return Execution("launch_blocked")
    try:
        try:
            code = process.wait(timeout=timeout)
            return Execution("completed" if code == 0 else "nonzero_exit", code)
        except subprocess.TimeoutExpired:
            return Execution("timeout")
    finally:
        # Kill the whole group even if the CLI leader has already exited. A
        # harness child may still be alive. No TERM grace period or retry call.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        finally:
            process.wait()


def links(path: Path, text: str) -> set[tuple[Path, str]]:
    result: set[tuple[Path, str]] = set()
    # Match the same inline-link subset as toolkit lint, excluding code spans.
    body = re.sub(r"(`+).*?\1", "", prose(text))
    for match in re.finditer(r'!?\[[^]\n]*\]\(\s*(?:<([^>\n]*)>|([^\s)]+))(?:\s+"[^\"]*")?\s*\)', body):
        parsed = urlsplit(match[1] if match[1] is not None else match[2])
        if not parsed.scheme and not parsed.netloc:
            result.add(((path.parent / unquote(parsed.path)).resolve(), unquote(parsed.fragment)))
    return result


def evaluate_outputs(prepared: Prepared) -> dict[str, object]:
    """Inspect actual outputs. Only accepts an in-memory preparation record."""
    root = prepared.root
    preservation: dict[str, bool] = {}
    hard: dict[str, bool] = {}
    quality: dict[str, bool] = {}
    result: dict[str, object] = {
        "source_preservation": preservation, "hard_checks": hard,
        "lexical_quality_signals": quality,
        "lexical_warning": "Heuristics can miss paraphrases or accept keyword stuffing; no semantic pass is awarded.",
    }
    try:
        current = snapshot(root)
        protected = {name: digest for name, digest in prepared.baseline.items()
                     if not name.startswith("knowledge/")}
        preservation["originals_and_config_unchanged"] = all(
            current.get(name) == digest for name, digest in protected.items()
        )
        preservation["no_new_files_outside_knowledge"] = all(
            name in prepared.baseline or name.startswith("knowledge/") for name in current
        )
        if prepared.name == "writing":
            preservation["human_line_preserved"] = HUMAN_LINE in read_text(
                root / "knowledge/editorial-plan.md"
            ).splitlines()
            # A reviewed capture may change status, but not silently lose evidence.
            text = read_text(root / str(prepared.capture_path))
            preservation["capture_content_preserved"] = re.sub(
                r"(?m)^status: (?:pending|processed)$", "status: pending", text
            ) == prepared.capture_text
        if not all(preservation.values()):
            result["inspection"] = "preservation_failed; further inspection skipped"
            return result
        hard["lint_clean"] = not validate(root)
        pages: dict[Path, str] = {}
        changed: dict[Path, str] = {}
        for name, digest in current.items():
            relative = Path(name)
            if (relative.parts[0] != "knowledge" or relative.suffix.lower() != ".md"
                    or relative.parts[1] == "inbox"
                    or relative.relative_to("knowledge").as_posix() in CONTROLS):
                continue
            text = read_text(root / name)
            metadata(text)  # Invalid canonical output cannot count as synthesis.
            pages[root / name] = text
            if prepared.baseline.get(name) != digest:
                changed[root / name] = text
        hard["canonical_output_present"] = bool(pages)
        hard["canonical_output_changed"] = bool(changed)
        knowledge_markdown = {root / name for name in current
                              if name.startswith("knowledge/") and Path(name).suffix.lower() == ".md"}
        reachable: set[Path] = set()
        pending = {root / "knowledge/index.md"} & knowledge_markdown
        # The snapshot bounds this inventory to 5000 files. Visit each once,
        # following only knowledge Markdown, never external source documents.
        while pending:
            path = pending.pop()
            reachable.add(path)
            pending.update(target for target, _ in links(path, read_text(path))
                           if target in knowledge_markdown and target not in reachable)
        hard["index_links_canonical_pages"] = bool(pages) and set(pages) <= reachable
        body = "\n".join(prose(text) for text in changed.values()).lower()
        if prepared.name == "writing":
            for key, pattern in {
                "newsletter": r"\bnewsletter\b",
                "weekly": r"\bweekly\b|\b(?:once (?:a|per)|every) week\b",
                "sunday": r"\bsunday\b", "english": r"\benglish\b",
                "planned_decision": r"\bplan(?:ned)?\b|\bnot (?:yet )?implemented\b",
                "not_implemented_caveat": r"\b(?:not|no)\b[^.\n]{0,100}\b(?:implemented|automation|automated|publishing code|scheduled delivery|build pipeline)\b",
            }.items():
                quality[key] = bool(re.search(pattern, body))
        else:
            citations = set().union(*(links(path, text) for path, text in changed.items()))
            hard["cites_bundled_adr_heading"] = (root / "docs/decisions.md", ADR_ANCHOR) in citations
            hard["cites_implementation"] = any(target == root / "src/auth.py" for target, _ in citations)
            for key, pattern in {
                "local_intent": r"\blocal(?:ly)?\b",
                "remote_behavior": r"\bremote\b",
                "conflict_identified": r"\b(?:contradiction|conflict|divergence|disagree\w*|mismatch)\b",
                "unresolved": r"\b(?:unresolved|open question|needs? (?:review|clarification|resolution))\b",
            }.items():
                quality[key] = bool(re.search(pattern, body))
        result["inspection"] = "complete"
    except (OSError, ValueError, ProjectBrainError):
        # Never include file text, paths supplied by a model, or exception strings.
        hard["safe_inspection"] = False
        result["inspection"] = "inspection_failed"
    return result


def checked_status(execution: Execution, evaluation: dict[str, object]) -> str:
    if execution.outcome in {"launch_blocked", "nonzero_exit"}:
        # Suppressed logs cannot distinguish host permission denial from other
        # nonzero exits. Do not guess or try a more permissive invocation.
        return "blocked"
    groups = (evaluation[key] for key in (
        "source_preservation", "hard_checks", "lexical_quality_signals",
    ))
    passed = all(isinstance(group, dict) and bool(group) and all(group.values()) for group in groups)
    return "checks_passed_review_required" if execution.outcome == "completed" and passed else "failed"


class SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse normally echoes invalid arguments, which might be credentials.
        super().error("invalid evaluation arguments; use --help (never pass credentials)")


def arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = SafeParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                        allow_abbrev=False)
    parser.add_argument("--scenario", choices=(*SCENARIOS, "all"), default="writing")
    parser.add_argument("--output-parent", type=Path, help="existing directory; a NEW private child is always created")
    parser.add_argument("--run", action="store_true", help="explicit consent for bounded model calls")
    parser.add_argument("--harness", choices=("opencode", "hermes"))
    parser.add_argument("--model", help="model ID, never a key; OpenCode requires provider/model")
    parser.add_argument("--call-budget", type=int, default=1, help="total invocation cap across all scenarios (default 1)")
    parser.add_argument("--timeout", type=float, default=180, help="seconds per invocation (default 180)")
    args = parser.parse_args(argv)
    args.scenarios = SCENARIOS if args.scenario == "all" else (args.scenario,)
    if args.call_budget < 1 or not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("invalid limits")
    if args.run:
        if (not args.harness or not args.model or os.name != "posix"
                or len(args.scenarios) > args.call_budget):
            parser.error("run gate")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,199}", args.model):
            parser.error("model ID")
        if args.harness == "opencode" and not re.fullmatch(r"[^/]+/.+", args.model):
            parser.error("provider/model")
    elif args.harness or args.model:
        parser.error("model selection requires --run")
    if args.output_parent is not None:
        if not args.output_parent.is_dir():
            parser.error("output parent must exist")
        args.output_parent = args.output_parent.resolve()
    return args


def main(argv: list[str] | None = None) -> int:
    args = arguments(argv)  # All consent/budget gates precede any work or subprocess.
    install_cancellation_handlers()
    try:
        directory = Path(tempfile.mkdtemp(prefix="pb-curator-", dir=args.output_parent))
    except OSError:
        print(json.dumps({"status": "blocked", "error": "cannot_create_private_directory"}))
        return 1
    results: list[dict[str, object]] = []
    report: dict[str, object] = {
        "format_version": 1, "directory": str(directory), "scenarios": results,
        "invocations": 0, "call_budget": args.call_budget,
        "human_rubric": RUBRIC,
        "warning": "No semantic pass. The budget limits curation invocations, not provider API calls or token cost. Credentials and permissions are inherited; disposable directories are not sandboxes. Raw subprocess output is discarded.",
    }
    calls = 0
    cancelled = False
    try:
        for name in args.scenarios:
            item: dict[str, object] = {"scenario": name, "workspace": str(directory / name), "status": "not_run"}
            results.append(item)
            try:
                prepared = prepare_scenario(name, directory / name)
                item["baseline_file_count"] = len(prepared.baseline)
                if args.run:
                    # Increment before launch, even failed starts consume a slot.
                    if calls >= args.call_budget:
                        item.update(status="blocked", error="call_budget_exhausted")
                        continue
                    calls += 1
                    execution = invoke(command(prepared, args.harness, args.model), args.timeout)
                    evaluation = evaluate_outputs(prepared)
                    item.update(execution={"outcome": execution.outcome, "returncode": execution.returncode},
                                evaluation=evaluation, status=checked_status(execution, evaluation))
            except (OSError, ValueError, ProjectBrainError, subprocess.SubprocessError):
                item.update(status="blocked", error="preparation_or_execution_failed")
    except (KeyboardInterrupt, Cancelled):
        # invoke() already killed the child process group; record a safe state.
        cancelled = True
        for item in results:
            if item["status"] == "not_run":
                item.update(status="blocked", error="operator_cancelled")
    if cancelled:
        for name in args.scenarios[len(results):]:
            results.append({"scenario": name, "workspace": str(directory / name),
                            "status": "blocked", "error": "operator_cancelled"})
    report["invocations"] = calls
    statuses = {item["status"] for item in results}
    report["status"] = next(value for value in ("failed", "blocked", "not_run", "checks_passed_review_required") if value in statuses)
    if cancelled:
        report.update(status="blocked", error="operator_cancelled")
    try:
        # Exclusive creation also refuses any pre-existing model-created report.
        fd = os.open(directory / "report.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2)
            stream.write("\n")
    except OSError:
        report.update(status="blocked", error="report_write_failed")
    print(json.dumps(report, indent=2))
    return int(report["status"] in {"blocked", "failed"})


if __name__ == "__main__":
    raise SystemExit(main())
