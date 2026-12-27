from __future__ import annotations

import argparse
import json
import shlex
import sys
import unicodedata
from dataclasses import asdict, replace
from pathlib import Path
from types import ModuleType

from . import __version__, inbox_journal, sensitivity_publish, sensitivity_review
from .claude_policy import (
    PreparedBinding,
    RequestedBinding,
    load_standing_policy,
    prepare_binding,
)
from .curation import (
    CLAUDE_CURATION_UNAVAILABLE,
    MODES,
    curation_plan,
    run_curation,
)
from .discovery import candidate_summary, discover_candidates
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
from .inbox_journal import ReviewEvidence
from .ingestion import (
    LOCAL_DESTINATION,
    InputApproval,
    classify_inbox,
    stage_raw_input,
)
from .install_migration import (
    MigrationInterrupted,
    apply_migration,
    migration_confirmation,
    migration_plan,
    migration_preview,
)
from .installer import (
    INSTALL_HARNESSES,
    apply_install,
    console_text,
    install_plan,
    install_preview,
    literal_multiline_text,
    literal_text,
    profile_notice,
    summarize_install,
)
from .knowledge_status import status_report
from .onboarding import guidance_lines
from .repository import (
    SELECTION_HARNESSES,
    capture,
    check_config,
    config_text,
    initialize,
    load_config,
    repository_root,
    save_config,
)
from .sensitivity_approval import DestinationState
from .terminal import paint
from .updater import UPSTREAM_SOURCE, apply_update, update_plan, update_preview
from .validation import LIMITS, validate


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="pb", description="Local project knowledge; explicit harness-driven curation")
    result.add_argument("--version", action="version", version=__version__)
    result.add_argument("--root", type=Path, default=Path.cwd(), help="start path inside the Git repository")
    commands = result.add_subparsers(dest="command")
    install = commands.add_parser("install", help="preview and install bundled harness assets safely")
    install.add_argument("--harness", choices=INSTALL_HARNESSES)
    install.add_argument("--home", type=Path, help="isolated synthetic home; ignores profile environment overrides")
    install.add_argument("--dry-run", action="store_true")
    install.add_argument("--yes", action="store_true")
    install.add_argument(
        "--migrate",
        action="store_true",
        help="explicitly back up and replace differing managed asset files",
    )
    update = commands.add_parser(
        "update",
        help="preview and update a uv tool installation from the upstream source",
    )
    update.add_argument("--source", default=UPSTREAM_SOURCE,
                        help="package or Git source passed to uv tool install")
    update.add_argument("--dry-run", action="store_true")
    update.add_argument("--yes", action="store_true")
    for command in ("init", "configure", "curate"):
        item = commands.add_parser(command)
        item.add_argument("--harness", choices=SELECTION_HARNESSES)
        item.add_argument(
            "--model",
            help="OpenCode provider/model, Hermes model, or bare Claude model",
        )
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
            item.add_argument(
                "--show-prompt",
                action="store_true",
                help="show the full harness command and prompt in the preview",
            )
            item.add_argument(
                "--claude-policy",
                type=Path,
                help="operator-selected Claude standing policy file (JSON or TOML)",
            )
            item.add_argument(
                "--claude-provider",
                help="explicit requested Claude standing-policy provider",
            )
            item.add_argument(
                "--claude-endpoint",
                help="explicit requested canonical https Claude endpoint",
            )
    journal = commands.add_parser(
        "journal",
        help="explicit inbox journal transitions; nothing is acknowledged automatically",
    )
    journal_actions = journal.add_subparsers(dest="action")
    journal_actions.add_parser("list", help="show journaled input versions as metadata")
    stage = journal_actions.add_parser(
        "stage",
        help="copy one approved raw input into private staging and journal it",
    )
    stage.add_argument("path", help="inbox input path relative to the repository root")
    stage.add_argument(
        "--approve-local", action="store_true", required=True,
        help="explicit approval to copy this raw input into private local staging",
    )
    record = journal_actions.add_parser(
        "record",
        help="journal one inbox item that needs no staging",
    )
    record.add_argument("path", help="inbox input path relative to the repository root")
    for name, help_text in (
        ("begin", "mark one journaled input version as processing"),
        ("unresolved", "mark one processing input version as unresolved"),
        ("acknowledge", "acknowledge one reviewed input version"),
        ("archive", "archive one acknowledged input version"),
    ):
        transition = journal_actions.add_parser(name, help=help_text)
        transition.add_argument("input_id")
        transition.add_argument("digest")
        if name == "acknowledge":
            transition.add_argument(
                "--reviewed-cataloged", action="store_true", required=True,
                help="confirm the input is cataloged",
            )
            transition.add_argument(
                "--reviewed-citations", action="store_true", required=True,
                help="confirm the citations were reviewed",
            )
            transition.add_argument(
                "--reviewed-semantic", action="store_true", required=True,
                help="confirm the result was reviewed for meaning",
            )
            transition.add_argument(
                "--reviewed-lint", action="store_true", required=True,
                help="confirm the structural lint result was reviewed",
            )
            transition.add_argument(
                "--reviewed-diff", action="store_true", required=True,
                help="confirm the knowledge diff was reviewed",
            )
    journal_actions.add_parser(
        "recover",
        help="finish archive transitions for acknowledged input versions",
    )
    for action_parser in journal_actions.choices.values():
        action_parser.add_argument("--root", type=Path, default=argparse.SUPPRESS,
                                   help="start path inside the Git repository")
    review = commands.add_parser(
        "review",
        help="private rewrite proposal, explicit approval, and approved publication",
    )
    review_actions = review.add_subparsers(dest="review_action")
    propose = review_actions.add_parser(
        "propose",
        help="store one private candidate bound to an already private staged input",
    )
    propose.add_argument("input_id")
    propose.add_argument("digest")
    propose.add_argument(
        "--destination",
        required=True,
        help="canonical repository-relative Markdown path inside the configured knowledge directory",
    )
    propose.add_argument(
        "--expected-destination", choices=("absent", "present"), required=True,
    )
    propose.add_argument("--expected-destination-digest")
    propose.add_argument("--expected-destination-size", type=int)
    candidate_input = propose.add_mutually_exclusive_group(required=True)
    candidate_input.add_argument(
        "--candidate-file",
        help="repository-relative path to exact candidate bytes; never candidate text",
    )
    candidate_input.add_argument(
        "--candidate-stdin", action="store_true",
        help="read exact candidate bytes from standard input, not argv",
    )
    preview = review_actions.add_parser(
        "preview",
        help="show exact candidate wording only to an interactive human terminal",
    )
    preview.add_argument("proposal_id")
    approve = review_actions.add_parser(
        "approve",
        help="record explicit interactive approval of one exact proposal",
    )
    approve.add_argument("proposal_id")
    reject = review_actions.add_parser(
        "reject",
        help="record an explicit rejection of one exact proposal",
    )
    reject.add_argument("proposal_id")
    publish = review_actions.add_parser(
        "publish",
        help="archive the staged source and publish one approved rewrite",
    )
    publish.add_argument("proposal_id")
    review_actions.add_parser(
        "recover",
        help="deterministically finish interrupted publications",
    )
    for action_parser in review_actions.choices.values():
        action_parser.add_argument("--root", type=Path, default=argparse.SUPPRESS,
                                   help="start path inside the Git repository")
    commands.add_parser("discover")
    commands.add_parser("status")
    commands.add_parser("lint")
    note = commands.add_parser("capture")
    note.add_argument("summary", nargs="?", help="explicit approved summary, never a scraped transcript")
    note.add_argument("--summary", dest="summary_option")
    note.add_argument("--kind", help="receipt kind, for example feature or decision (default: outcome)")
    note.add_argument("--rationale", help="optional known rationale")
    note.add_argument("--status", help="optional claim status, for example draft, unverified or conflicting")
    note.add_argument("--provenance", help="optional known actor, evidence, commit or PR reference")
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
    if args.migrate:
        if args.harness is None:
            raise ProjectBrainError(
                "--migrate requires an explicit --harness claude or opencode"
            )
        if args.harness not in ("opencode", "claude"):
            raise ProjectBrainError(
                "--migrate is only supported for --harness claude or opencode"
            )
    if args.harness is None:
        if args.yes or args.dry_run:
            raise ProjectBrainError("choose an explicit --harness opencode|hermes|claude")
        if not interactive_terminal():
            raise ProjectBrainError(
                "install without --harness requires an interactive terminal on stdin and stdout; "
                "use --harness opencode|hermes|claude"
            )
        return int(prompt_module().install(args.home))
    harness = args.harness
    plan = install_plan(harness, args.home)
    notice = profile_notice(plan)
    if notice:
        print(notice)
    if args.migrate:
        migration = migration_plan(plan)
        for line in migration_preview(migration):
            print(console_text(line))
        if args.dry_run:
            print("Dry run; no files created.")
            return 0
        if migration.up_to_date:
            return 0
        if not args.yes and not confirm(migration_confirmation(migration)):
            print("Cancelled.")
            return 0
        try:
            result = apply_migration(migration, confirmed=True)
        except MigrationInterrupted as exc:
            print(f"pb: {literal_text(exc)}", file=sys.stderr)
            return 130
        migrated = len(result.replaced) + len(result.created)
        print(console_text(
            f"Migrated {migrated} files ({len(result.replaced)} replaced, "
            f"{len(result.created)} created)."
        ))
        if result.backup_dir is not None:
            print(console_text(literal_text(f"Backups saved to: {result.backup_dir}")))
            if result.manifest is not None:
                print(console_text(literal_text(f"Backup manifest: {result.manifest}")))
        if harness == "claude":
            print("Next: pb init. Native Claude Code: /curate. "
                  "Claude Code CLI curation runs only with an approved --claude-policy binding; "
                  "no harness is launched without it.")
            print("Select your model in Claude Code before native curation.")
        for line in guidance_lines():
            print(literal_text(line))
        return 0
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
    if harness == "claude":
        print("Next: pb init. Native Claude Code: /curate. "
              "Claude Code CLI curation runs only with an approved --claude-policy binding; "
              "no harness is launched without it.")
        print("Select your model in Claude Code before native curation.")
    else:
        print("Next: pb init; pb configure --harness " + harness + "; pb curate initial (preview).")
        print("OpenCode: /curate. Hermes: /project-brain. Select your model before pb curate initial --run.")
    for line in guidance_lines():
        print(literal_text(line))
    return 0


def update_command(args: argparse.Namespace) -> int:
    plan = update_plan(args.source)
    for line in update_preview(plan):
        print(console_text(line))
    if args.dry_run:
        print("Dry run; nothing changed.")
        return 0
    if not args.yes and not confirm("Update Project Brain now?"):
        print("Cancelled.")
        return 0
    apply_update(plan)
    print("Update command completed. Installed harness profile assets are unchanged; "
          "rerun `pb install` to refresh them.")
    return 0


def selection_line(selection: Selection) -> str:
    return (f"Effective: harness={selection.harness or 'default (OpenCode)'} ({selection.harness_source}), "
            f"model={selection.model or 'inherited'} ({selection.model_source}), "
            f"provider={selection.provider or 'none'} ({selection.provider_source})")


def journal_print(payload: object) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=True))


def journal_cleanup_warning(result: inbox_journal.JournalResult) -> str:
    """Report an incomplete staged cleanup without exposing any content.

    The archive itself succeeded, so the transition stays successful and the
    warning only names the fixed reason and the command that retries the
    removal.
    """
    if not result.cleanup_error:
        return ""
    return (
        f"archive cleanup incomplete ({result.cleanup_error}); "
        f"retry with pb journal archive {result.input_id} {result.digest}"
    )


def journal_relative(root: Path, value: str) -> str:
    candidate = Path(value)
    if candidate.is_absolute():
        try:
            candidate = candidate.relative_to(root)
        except ValueError:
            raise ProjectBrainError("input path is outside the repository root") from None
    return candidate.as_posix()


def journal_intake(args: argparse.Namespace, root: Path, action: str) -> int:
    """Stage one approved raw input, or journal one item that needs no staging."""
    config = load_config(root)
    scan = classify_inbox(root, config)
    if not scan.complete:
        raise ProjectBrainError(
            f"inbox scan incomplete; refusing journal intake ({scan.reason or 'limit reached'})"
        )
    relative = journal_relative(root, args.path)
    item = next((record for record in scan.inputs if record.path == relative), None)
    if item is None:
        raise ProjectBrainError("input is not in the configured inbox")
    if action == "stage":
        if item.kind != "raw":
            raise ProjectBrainError("only raw inputs can be staged")
        if item.status != "pending":
            raise ProjectBrainError(f"input is blocked: {item.reason}")
        if not item.input_id or not item.digest:
            raise ProjectBrainError("input identity is unavailable")
        approval = InputApproval(item.input_id, item.digest, LOCAL_DESTINATION)
        staged = stage_raw_input(
            root, config, item,
            approvals=[approval],
            expected_digest=item.digest,
        )
        if not staged.ok:
            raise ProjectBrainError(staged.reason)
        result = inbox_journal.journal_input(root, item, staged=staged)
    else:
        if item.kind == "raw" and item.status == "pending":
            raise ProjectBrainError(
                "raw inputs need explicit local staging approval; use pb journal stage"
            )
        result = inbox_journal.journal_input(root, item)
    if not result.ok:
        raise ProjectBrainError(result.reason)
    journal_print(result.manifest())
    return 0


def journal_transition(args: argparse.Namespace, root: Path, action: str) -> int:
    """Apply one journal transition to an exact input version."""
    if action == "begin":
        result = inbox_journal.begin_processing(root, args.input_id, args.digest)
    elif action == "unresolved":
        result = inbox_journal.mark_unresolved(root, args.input_id, args.digest)
    elif action == "acknowledge":
        review = ReviewEvidence(
            cataloged=args.reviewed_cataloged,
            citations_reviewed=args.reviewed_citations,
            semantic_reviewed=args.reviewed_semantic,
            lint_passed=args.reviewed_lint,
            diff_reviewed=args.reviewed_diff,
        )
        result = inbox_journal.acknowledge_input(
            root, args.input_id, args.digest, review=review
        )
    elif action == "archive":
        result = inbox_journal.archive_acknowledged(root, args.input_id, args.digest)
    else:
        raise ProjectBrainError(f"unknown journal action: {action}")
    if not result.ok:
        raise ProjectBrainError(result.reason)
    warning = journal_cleanup_warning(result)
    if warning:
        print(f"pb: {warning}", file=sys.stderr)
    journal_print(result.manifest())
    return 0


def journal_command(args: argparse.Namespace, root: Path) -> int:
    action = getattr(args, "action", None)
    if action is None:
        raise ProjectBrainError(
            "journal needs an action: list, stage, record, begin, unresolved, "
            "acknowledge, archive or recover"
        )
    if action == "list":
        # The read-only reader never creates private storage, the lock file
        # or the journal, and it never changes Git state.
        records = inbox_journal.journal_records_readonly(root)
        journal_print({
            "root": str(root),
            "records": [record.manifest() for record in records],
        })
        return 0
    if action == "recover":
        results = inbox_journal.recover_archives(root)
        for result in results:
            if not result.ok:
                print(f"pb: {result.reason}", file=sys.stderr)
                continue
            warning = journal_cleanup_warning(result)
            if warning:
                print(f"pb: {warning}", file=sys.stderr)
        journal_print({
            "root": str(root),
            "recovered": [result.manifest() for result in results],
        })
        return 1 if any(not result.ok for result in results) else 0
    if action in {"stage", "record"}:
        return journal_intake(args, root, action)
    return journal_transition(args, root, action)


def review_command(args: argparse.Namespace, root: Path) -> int:
    action = getattr(args, "review_action", None)
    if action is None:
        raise ProjectBrainError(
            "review needs an action: propose, preview, approve, reject, "
            "publish or recover"
        )
    if action == "propose":
        if args.expected_destination == "absent":
            if (
                args.expected_destination_digest is not None
                or args.expected_destination_size is not None
            ):
                raise ProjectBrainError(
                    "absent destination state must not include digest or size"
                )
            destination_state = DestinationState.absent()
        else:
            if (
                args.expected_destination_digest is None
                or args.expected_destination_size is None
            ):
                raise ProjectBrainError(
                    "present destination state requires digest and size"
                )
            destination_state = DestinationState.present(
                args.expected_destination_digest,
                args.expected_destination_size,
            )
        if args.candidate_stdin:
            stream = getattr(sys.stdin, "buffer", sys.stdin)
            candidate = sensitivity_review.load_candidate_stream(stream)
        else:
            candidate = sensitivity_review.load_candidate_file(
                root, args.candidate_file
            )
        if not candidate.ok:
            raise ProjectBrainError(candidate.reason)
        result = sensitivity_review.propose_review(
            root,
            args.input_id,
            args.digest,
            candidate.read_candidate(),
            destination=args.destination,
            expected_destination_state=destination_state,
        )
        if not result.ok:
            raise ProjectBrainError(result.reason)
        journal_print(result.manifest())
        return 0
    if action == "preview":
        if not interactive_terminal():
            raise ProjectBrainError(
                "candidate preview requires an interactive terminal on stdin and stdout"
            )
        preview = sensitivity_review.candidate_preview(root, args.proposal_id)
        if not preview.ok:
            raise ProjectBrainError(preview.reason)
        sys.stdout.write(
            sensitivity_review.render_candidate_preview(
                preview.read_candidate()
            )
        )
        return 0
    if action == "approve":
        if not interactive_terminal():
            raise ProjectBrainError(
                "approval requires an interactive terminal on stdin and stdout"
            )

        def render_and_confirm(
            proposal: sensitivity_review.StoredProposal,
            candidate: bytes,
        ) -> bool:
            sys.stdout.write(
                sensitivity_review.render_approval_binding(proposal)
            )
            sys.stdout.write("--- CANDIDATE PREVIEW BEGIN ---\n")
            sys.stdout.write(
                sensitivity_review.render_candidate_preview(candidate)
            )
            sys.stdout.write("\n--- CANDIDATE PREVIEW END ---\n")
            return confirm("Approve this exact candidate and binding?")

        result = sensitivity_review.approve_review(
            root, args.proposal_id, confirm=render_and_confirm
        )
        if result.status == sensitivity_review.CANCELLED_STATUS:
            print("Cancelled.")
            return 0
        if not result.ok:
            raise ProjectBrainError(result.reason)
        journal_print(result.manifest())
        return 0
    if action == "reject":
        result = sensitivity_review.review_decision(
            root, args.proposal_id, approved=False
        )
        if not result.ok:
            raise ProjectBrainError(result.reason)
        journal_print(result.manifest())
        return 0
    if action == "publish":
        result = sensitivity_publish.publish_approved(
            root, args.proposal_id
        )
        if not result.ok:
            raise ProjectBrainError(result.reason)
        journal_print(result.manifest())
        return 0
    if action == "recover":
        results = sensitivity_publish.recover_publications(root)
        for result in results:
            if not result.ok:
                print(f"pb: {result.reason}", file=sys.stderr)
        journal_print({
            "root": str(root),
            "recovered": [result.manifest() for result in results],
        })
        return 1 if any(not result.ok for result in results) else 0
    raise ProjectBrainError(f"unknown review action: {action}")


def claude_pre_dispatch_check(
    root: Path, selection: Selection, args: argparse.Namespace
) -> PreparedBinding:
    """Check one explicit requested binding before a Claude dispatch attempt.

    The binding must exactly match a record in the pinned standing policy for
    the selected model, provider, endpoint transport and this project path.
    The returned binding is prepared and revalidated but is not authorization
    on its own; dispatch revalidates it again and enforces the destination and
    model through the CLI-owned loopback route.
    """
    if (
        args.claude_policy is None
        or args.claude_provider is None
        or args.claude_endpoint is None
    ):
        raise ProjectBrainError(
            "Claude run requires --claude-policy, --claude-provider, and --claude-endpoint"
        )
    if selection.model is None:
        raise ProjectBrainError(
            "Claude run requires an explicitly selected model (no inherited/default model)"
        )
    policy = load_standing_policy(args.claude_policy)
    transport = (
        "local-http"
        if args.claude_endpoint.lower().startswith("http://")
        else "https"
    )
    requested = RequestedBinding(
        model=selection.model,
        provider=args.claude_provider,
        endpoint=args.claude_endpoint,
        project=str(root),
        transport=transport,
    )
    prepared = prepare_binding(policy, requested)
    prepared.revalidate()
    return prepared


def execute(args: argparse.Namespace) -> int:
    if args.command == "install":
        return install_command(args)
    if args.command == "update":
        return update_command(args)
    root = repository_root(args.root)
    if args.command == "discover":
        config = load_config(root)
        source_map = discover_candidates(root, config.knowledge_path)
        review_required = (not source_map.complete or bool(source_map.unassessed)
                           or not source_map.documents)
        documents = [asdict(document) for document in source_map.documents]
        print(json.dumps({
            "root": str(root),
            "semantics": "documentation-first candidates; not a complete file inventory",
            "assessment": "unassessed" if review_required else "candidate-documents",
            "model_assessment": "unavailable",
            "model_assessment_reason": (
                "no verified isolated read-scoped route; manual review required"
            ),
            "manual_review": (
                "Candidate map is unassessed; manual review required; no broad file inventory used."
                if review_required else
                "Candidate map only; manual review required to check ownership, scope and scan "
                "coverage; model-assisted assessment unavailable."
            ),
            "summary": candidate_summary(source_map),
            "complete": source_map.complete,
            "reason": source_map.reason,
            "truncated": source_map.truncated,
            "bounds": source_map.bounds,
            "exclusions": source_map.exclusions,
            "unreadable": list(source_map.unreadable),
            "folders": [asdict(folder) for folder in source_map.folders],
            "candidates": [asdict(candidate) for candidate in source_map.candidates],
            "documents": documents,
            "sources": documents,
            "unassessed": list(source_map.unassessed),
        }, indent=2, ensure_ascii=True))
        return 0
    if args.command == "status":
        print(json.dumps(status_report(root), indent=2, ensure_ascii=True))
        return 0
    if args.command == "journal":
        return journal_command(args, root)
    if args.command == "review":
        return review_command(args, root)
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
                if selection.harness == "claude":
                    print(CLAUDE_CURATION_UNAVAILABLE)
                return 0
        if args.command == "curate":
            config = effective
        else:
            config = check_config(root, replace(config, **changes))
            # The saved project file now owns these values; report what it means.
            selection = resolve_selection(Layer(), Layer.from_config(config), user_layer)
    if args.command == "init":
        source_map = discover_candidates(root, config.knowledge_path)
        created = initialize(root, config)
        print(literal_text(
            f"Initialized/adopted {config.knowledge_path}; created {len(created)} files. "
            "Existing content preserved."
        ))
        print(literal_text(f"Source map: {candidate_summary(source_map)}"))
        if source_map.unassessed:
            print(literal_text(
                "Unassessed candidates (manual review): " + ", ".join(source_map.unassessed)
            ))
        if selection.harness == "claude":
            print("Next: select your model in Claude Code, then native /curate. "
                  + CLAUDE_CURATION_UNAVAILABLE)
        else:
            print("Next: pb configure --harness opencode --model provider/model; pb curate initial (preview).")
        print(selection_line(selection))
        for line in guidance_lines():
            print(literal_text(line))
    elif args.command == "configure":
        save_config(root, config)
        print(literal_text(config_text(config)), end="")
        print(selection_line(selection))
        if selection.harness == "claude":
            print(CLAUDE_CURATION_UNAVAILABLE)
    elif args.command == "capture":
        if args.summary is not None and args.summary_option is not None:
            raise ProjectBrainError("supply summary once")
        summary = args.summary_option if args.summary_option is not None else args.summary
        if summary is None:
            raise ProjectBrainError("capture needs an explicit summary")
        print(literal_text(capture(
            root, summary, args.source,
            kind=args.kind, rationale=args.rationale,
            status=args.status, provenance=args.provenance,
        ).relative_to(root)))
    elif args.command == "lint":
        issues = validate(root)
        print(LIMITS)
        for issue in issues:
            print(literal_text(f"{issue.severity}: {issue.path}: {issue.message}"))
        print(f"{len(issues)} issue(s)")
        return int(bool(issues))
    elif args.command == "curate":
        claude_options = (
            args.claude_policy,
            args.claude_provider,
            args.claude_endpoint,
        )
        if selection.harness != "claude" and any(
            option is not None for option in claude_options
        ):
            raise ProjectBrainError("Claude policy options require --harness claude")
        binding = None
        if selection.harness == "claude" and args.run and args.yes:
            binding = claude_pre_dispatch_check(root, selection, args)
        plan = curation_plan(root, args.mode, config)
        if plan.review:
            print(console_text(paint("🗺️  " + literal_text(plan.review), "cyan")))
        if plan.no_work:
            print(console_text(paint(
                "📭 " + literal_text(plan.message or "No pending work; no harness launched."),
                "yellow", "bold",
            )))
            return 0
        placeholder = "<prompt omitted; use --show-prompt>"
        short_argv = [placeholder if arg == plan.prompt else arg for arg in plan.argv]
        print(console_text(paint(
            "Preview: " + literal_text(shlex.join(short_argv)), "cyan", "bold"
        )))
        print(console_text(paint("🎯 " + literal_text(selection_line(selection)), "dim")))
        print(console_text(paint("🧭 Mode: " + literal_text(plan.mode), "bold")))
        print(console_text(paint(f"📥 Inputs: {len(plan.inputs)} selected input(s)", "bold")))
        print(console_text(paint("🔐 Permissions come from your harness. Use a disposable worktree/container for hard isolation. Partial edits are retained on failure.", "yellow")))
        if plan.inherited_model:
            print(console_text(paint("⚠️  Warning: model inherited from harness; provider, cost and endpoint are unknown to Project Brain.", "yellow")))
        if args.show_prompt:
            print(console_text(paint("Full command and prompt:", "cyan", "bold")))
            print(console_text(literal_multiline_text(shlex.join(plan.argv))))
        if not args.run:
            print(console_text(paint("👀 Preview only. Nothing has run.", "magenta", "bold")))
            run_argv = ["pb", "curate", plan.mode, "--run"]
            for flag, value in (
                ("--harness", args.harness),
                ("--model", args.model),
                ("--provider", args.provider),
                ("--claude-policy", args.claude_policy),
                ("--claude-provider", args.claude_provider),
                ("--claude-endpoint", args.claude_endpoint),
            ):
                if value is not None:
                    run_argv.extend([flag, str(value)])
            try:
                current = Path.cwd().resolve()
            except OSError:
                current = Path.cwd()
            if plan.root != current:
                run_argv.extend(["--root", str(plan.root)])
            print(console_text(paint("Run: " + literal_text(shlex.join(run_argv)), "green", "bold")))
            return 0
        if not args.yes and not confirm("Run this curation plan?"):
            print("Cancelled.")
            return 0
        if selection.harness == "claude" and binding is None:
            binding = claude_pre_dispatch_check(root, selection, args)
        return run_curation(plan, confirmed=True, claude_binding=binding)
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
