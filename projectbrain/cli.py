from __future__ import annotations

import argparse
import json
import shlex
import sys
import unicodedata
from dataclasses import asdict, replace
from pathlib import Path
from types import ModuleType

from . import __version__
from .curation import MODES, curation_plan, run_curation
from .errors import ProjectBrainError
from .global_config import (
    Layer,
    Selection,
    UserDefaults,
    check_user_defaults,
    global_config_path,
    load_user_defaults,
    resolve_selection,
    save_user_defaults,
    user_config_text,
)
from .installer import (
    HARNESSES,
    apply_install,
    console_text,
    install_plan,
    install_preview,
    profile_notice,
    summarize_install,
)
from .repository import (
    capture,
    check_config,
    config_text,
    discover,
    initialize,
    load_config,
    repository_root,
    save_config,
    status,
)
from .validation import LIMITS, validate


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="pb", description="Local project knowledge; explicit harness-driven curation")
    result.add_argument("--version", action="version", version=__version__)
    result.add_argument("--root", type=Path, default=Path.cwd(), help="start path inside the Git repository")
    commands = result.add_subparsers(dest="command")
    install = commands.add_parser("install", help="preview and install bundled harness assets safely")
    install.add_argument("--harness", choices=HARNESSES)
    install.add_argument("--home", type=Path, help="isolated synthetic home; ignores profile environment overrides")
    install.add_argument("--dry-run", action="store_true")
    install.add_argument("--yes", action="store_true")
    for command in ("init", "configure", "curate"):
        item = commands.add_parser(command)
        item.add_argument("--harness", choices=HARNESSES)
        item.add_argument("--model", help="OpenCode provider/model or Hermes model")
        item.add_argument("--provider", help="Hermes provider only")
        item.add_argument("--home", type=Path,
                          help="isolated synthetic home for user-level defaults; ignores XDG_CONFIG_HOME")
        if command == "init":
            item.add_argument("--knowledge-path")
        elif command == "configure":
            item.add_argument("--interactive", action="store_true")
            item.add_argument("--clear-model", action="store_true")
            item.add_argument("--clear-provider", action="store_true")
            item.add_argument("--scope", choices=("project", "user"),
                              help="save to the project file or to the user-level defaults")
        else:
            item.add_argument("mode", choices=MODES, nargs="?", default="inbox")
            item.add_argument("--run", action="store_true", help="execute after confirmation (default is preview)")
            item.add_argument("--yes", action="store_true")
    commands.add_parser("discover")
    commands.add_parser("status")
    commands.add_parser("lint")
    note = commands.add_parser("capture")
    note.add_argument("summary", nargs="?", help="explicit approved summary, never a scraped transcript")
    note.add_argument("--summary", dest="summary_option")
    note.add_argument("--source", action="append", default=[])
    for command_parser in commands.choices.values():
        command_parser.add_argument("--root", type=Path, default=argparse.SUPPRESS,
                                   help="start path inside the Git repository")
    return result


def interactive_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def confirm(question: str) -> bool:
    if not interactive_terminal():
        raise ProjectBrainError(
            "confirmation requires an interactive terminal on stdin and stdout; use --yes explicitly"
        )
    return bool(prompt_module().confirm(question))


def install_command(args: argparse.Namespace) -> int:
    if args.harness is None:
        if args.yes or args.dry_run:
            raise ProjectBrainError("choose an explicit --harness opencode|hermes")
        if not interactive_terminal():
            raise ProjectBrainError(
                "install without --harness requires an interactive terminal on stdin and stdout; "
                "use --harness opencode|hermes"
            )
        return int(prompt_module().install(args.home))
    harness = args.harness
    plan = install_plan(harness, args.home)
    notice = profile_notice(plan)
    if notice:
        print(notice)
    state = summarize_install(plan)
    for line in install_preview(plan, state):
        print(console_text(line))
    if args.dry_run:
        print("Dry run; no files created.")
        return 0
    if state.counts["differing"]:
        return 1
    if state.up_to_date:
        return 0
    if not args.yes and not confirm("Install this complete plan?"):
        print("Cancelled.")
        return 0
    created = apply_install(plan)
    print(f"Installed {len(created)} files. Native provider/permission configuration is managed by the harness.")
    print("Next: pb init; pb configure --harness " + harness + "; pb curate initial (preview).")
    print("OpenCode: /curate. Hermes: /project-brain. Select your model before pb curate initial --run.")
    return 0


def selection_line(selection: Selection) -> str:
    return (f"Effective: harness={selection.harness or 'default (OpenCode)'} ({selection.harness_source}), "
            f"model={selection.model or 'inherited'} ({selection.model_source}), "
            f"provider={selection.provider or 'none'} ({selection.provider_source})")


def execute(args: argparse.Namespace) -> int:
    if args.command == "install":
        return install_command(args)
    root = repository_root(args.root)
    if args.command == "discover":
        discovery = discover(root)
        print(json.dumps({"root": str(root), "sources": [asdict(s) for s in discovery.sources],
                          "truncated": discovery.truncated}, indent=2))
        return 0
    if args.command == "status":
        print(json.dumps(status(root), indent=2))
        return 0
    config = load_config(root)
    selection = Selection()
    if args.command in {"init", "configure", "curate"}:
        user_path = global_config_path(getattr(args, "home", None))
        user_defaults = load_user_defaults(user_path)
        user_layer = user_defaults.layer() if user_defaults else Layer()
        cli_layer = Layer(harness=args.harness, model=args.model, provider=args.provider)
        selection = resolve_selection(cli_layer, Layer.from_config(config), user_layer)
        effective = check_config(root, replace(
            config, harness=selection.harness, model=selection.model, provider=selection.provider))
        changes = {key: getattr(args, key) for key in ("harness", "model", "provider") if getattr(args, key) is not None}
        if args.command == "init" and args.knowledge_path is not None:
            changes["knowledge_path"] = args.knowledge_path
        if args.command == "configure":
            if args.clear_model:
                changes["model"] = None
            if args.clear_provider:
                changes["provider"] = None
            if args.interactive or not changes:
                if not interactive_terminal():
                    raise ProjectBrainError(
                        "configure needs flags or an interactive terminal on stdin and stdout"
                    )
                return int(prompt_module().configure(root, config, user_defaults, args.scope, user_path))
            if args.scope == "user":
                defaults = check_user_defaults(replace(user_defaults or UserDefaults(), **changes))
                save_user_defaults(user_path, defaults)
                selection = resolve_selection(Layer(), Layer.from_config(config), defaults.layer())
                print(f"Saved user defaults to {user_path}. The repository was not changed.")
                print(user_config_text(defaults), end="")
                print(selection_line(selection))
                return 0
        if args.command == "curate":
            config = effective
        else:
            config = check_config(root, replace(config, **changes))
            # The saved project file now owns these values; report what it means.
            selection = resolve_selection(Layer(), Layer.from_config(config), user_layer)
    if args.command == "init":
        created = initialize(root, config)
        print(f"Initialized/adopted {config.knowledge_path}; created {len(created)} files. Existing content preserved.")
        print("Next: pb configure --harness opencode --model provider/model; pb curate initial (preview).")
        print(selection_line(selection))
    elif args.command == "configure":
        save_config(root, config)
        print(config_text(config), end="")
        print(selection_line(selection))
    elif args.command == "capture":
        if args.summary is not None and args.summary_option is not None:
            raise ProjectBrainError("supply summary once")
        summary = args.summary_option if args.summary_option is not None else args.summary
        if summary is None:
            raise ProjectBrainError("capture needs an explicit summary")
        print(capture(root, summary, args.source).relative_to(root))
    elif args.command == "lint":
        issues = validate(root)
        print(LIMITS)
        for issue in issues:
            print(f"{issue.severity}: {issue.path}: {issue.message}")
        print(f"{len(issues)} issue(s)")
        return int(bool(issues))
    elif args.command == "curate":
        plan = curation_plan(root, args.mode, config)
        if plan.no_work:
            print("No pending work; no harness launched.")
            return 0
        print("Preview: " + shlex.join(plan.argv))
        print(selection_line(selection))
        print("Permissions come from your harness. Use a disposable worktree/container for hard isolation. Partial edits are retained on failure.")
        if plan.inherited_model:
            print("Warning: model inherited from harness; provider, cost and endpoint are unknown to Project Brain.")
        if not args.run:
            print("Preview only. Use --run and consent/--yes to execute.")
            return 0
        if not args.yes and not confirm("Run this curation plan?"):
            print("Cancelled.")
            return 0
        return run_curation(plan, confirmed=True)
    return 0


def prompt_module() -> ModuleType:
    try:
        from . import prompts
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.split(".")[0] in {"questionary", "prompt_toolkit", "wcwidth"}:
            raise ProjectBrainError(
                'Inline prompts need Questionary 2.1.1. Install it in your environment with '
                '`python -m pip install "questionary==2.1.1"`, or use explicit CLI flags.'
            ) from exc
        raise
    return prompts


def main(argv: list[str] | None = None) -> int:
    command_parser = parser()
    args = command_parser.parse_args(argv)
    try:
        terminal = interactive_terminal()
        if args.command is None:
            if terminal:
                return int(prompt_module().menu(args.root))
            command_parser.print_help()
            return 0
        return execute(args)
    except (ProjectBrainError, OSError) as exc:
        message = "".join(c if not unicodedata.category(c).startswith("C") else f"\\u{ord(c):04x}"
                          for c in str(exc))
        print(f"pb: {message}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("pb: cancelled", file=sys.stderr)
        return 130
