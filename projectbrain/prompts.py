from __future__ import annotations

import os
import sys
from dataclasses import replace
from pathlib import Path

import questionary
from prompt_toolkit import print_formatted_text
from prompt_toolkit.formatted_text import FormattedText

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
    global_config_path,
    load_user_defaults,
    resolve_selection,
    save_user_defaults,
)
from .installer import (
    HARNESS_NAMES,
    apply_install,
    console_text,
    detect,
    install_plan,
    install_preview,
    literal_text,
    preflight_install,
    profile_notice,
    summarize_install,
)
from .knowledge_status import status_report
from .model_catalog import ModelCatalog, advertised_models
from .onboarding import guidance_lines
from .repository import (
    CONFIG_NAME,
    Config,
    capture,
    check_capture,
    check_config,
    initialization_plan,
    initialize,
    load_config,
    repository_root,
    save_config,
)

MODE_DESCRIPTIONS = {
    "initial": "Build knowledge from existing project sources",
    "inbox": "Review pending approved notes",
    "changes": "Review local project changes",
    "lint": "Review knowledge structure and consistency",
    "full": "Review all discovered project sources",
}

MODEL_INHERIT = "inherit"
MODEL_ADVERTISED = "advertised"
MODEL_CUSTOM = "custom"
MODEL_MANUAL = "manual-entry"

HARNESS_KEEP = "keep"
HARNESS_CLEAR = "clear"
HARNESS_OPENCODE = "opencode"
HARNESS_HERMES = "hermes"
HARNESS_CLAUDE = "claude"
DEFAULT_HARNESS = "opencode"
HARNESS_LABELS = {
    HARNESS_OPENCODE: "OpenCode",
    HARNESS_HERMES: "Hermes",
    HARNESS_CLAUDE: "Claude Code",
}


class Cancelled(KeyboardInterrupt):
    """The user left a prompt without choosing a value.

    A cancellation is not a declined confirmation: the CLI reports it like
    Ctrl+C and exits with status 130.
    """


def literal(value: object) -> str:
    return literal_text(value)


def no_color() -> bool:
    return bool(os.environ.get("NO_COLOR"))


def ask_text(message: str, default: str) -> str:
    shown = literal(default)
    answer: str = questionary.text(message, default=shown, style=style()).unsafe_ask()
    if shown != default and answer == shown:
        return default
    return answer


def style() -> questionary.Style:
    plain = no_color() or not sys.stdout.isatty()
    return questionary.Style([
        (key, "noinherit" if plain else value) for key, value in (
            ("qmark", "fg:#008787"), ("question", "bold"),
            ("answer", "fg:#008787"), ("pointer", "fg:#008787 bold"),
            ("highlighted", "fg:#008787 bold"), ("selected", "fg:#008787"),
            ("instruction", ""), ("text", ""), ("disabled", ""),
            ("search_success", ""), ("search_none", ""),
        )
    ])


def section(title: str) -> None:
    text = f"\nProject Brain / {literal(title)}\n" + "─" * 36
    if no_color() or not sys.stdout.isatty():
        print(text)
    else:
        print_formatted_text(FormattedText([("fg:#008787 bold", text)]))


def summary(rows: list[tuple[str, object]]) -> None:
    width = max((len(label) for label, _ in rows), default=0)
    for label, value in rows:
        print(f"  {label:<{width}}  {literal(value)}")


def confirm(message: str) -> bool:
    return bool(questionary.confirm(literal(message), default=False, auto_enter=False,
                                   style=style()).unsafe_ask())


def install(home: Path | None = None) -> int:
    section("Install integrations")
    choices = []
    for found in detect(home):
        name = HARNESS_NAMES[found.harness]
        if not found.executable and not found.profile_exists:
            label = f"⬜ {name} — not found (manual install)"
        else:
            try:
                state = summarize_install(install_plan(found.harness, home))
            except (ProjectBrainError, OSError):
                # Do not let an unsafe, unselected profile prevent selection of another.
                label = f"⚠️ {name} — profile cannot be inspected"
            else:
                if state.counts["differing"]:
                    label = f"⚠️ {name} — {state.counts['differing']} files differ from this version"
                elif state.up_to_date:
                    label = f"✅ {name} — already installed and up to date"
                else:
                    label = f"📦 {name} — ready to install ({state.counts['missing']} files)"
        description = f"Profile: {found.profile} | executable: {found.executable or 'not detected'}"
        choices.append(questionary.Choice(console_text(label), value=found.harness,
                                          description=console_text(literal(description))))
    selected = questionary.checkbox(
        "Choose integrations", choices=choices, style=style(),
        instruction="(Arrows move, Space toggles, Enter continues)",
    ).unsafe_ask()
    if not selected:
        print("No integrations selected.")
        return 0
    plans = []
    refused = False
    for harness in selected:
        plan = install_plan(harness, home)
        notice = profile_notice(plan)
        if notice:
            print(notice)
        state = summarize_install(plan)
        for line in install_preview(plan, state):
            print(console_text(line))
        if state.counts["differing"]:
            refused = True
        elif not state.up_to_date:
            plans.append(plan)
    if not plans:
        return int(refused)
    if not confirm("Install these integrations?"):
        print("Cancelled.")
        return 0
    for plan in plans:
        preflight_install(plan)
    created = sum(len(apply_install(plan)) for plan in plans)
    print(f"Installed {created} files. Native provider/permission settings remain harness-managed.")
    if any(plan.harness == HARNESS_CLAUDE for plan in plans):
        print("Next: pb init. Native Claude Code: /curate. "
              "Claude Code CLI curation is unavailable; pb configure may select it, "
              "but no harness will be launched.")
        print("Select your model in Claude Code before native curation.")
    for line in guidance_lines():
        print(literal(line))
    return int(refused)


def effective_selection(config: Config, user_path: Path | None = None) -> Selection:
    """Resolve the effective settings from the project file and user defaults.

    `user_path` is the user-level file to read, so an isolated home is used
    instead of the ambient user configuration.
    """
    user_defaults = load_user_defaults(user_path or global_config_path())
    return resolve_selection(Layer(), Layer.from_config(config),
                             user_defaults.layer() if user_defaults else Layer())


def lower_selection(user_path: Path | None = None) -> Selection:
    """The selection that a scope inherits when it stores nothing.

    Only the layers below the scope being edited are resolved, so the scope's
    own values never appear in its inherited view.
    """
    user_defaults = load_user_defaults(user_path or global_config_path())
    return resolve_selection(Layer(), Layer(), user_defaults.layer() if user_defaults else Layer())


def harness_label(harness: str | None) -> str:
    """Name the harness a scope inherits, including the harness default."""
    return harness or "the harness default (OpenCode)"


def harness_choices(scope_harness: str | None, lower: Selection) -> list[questionary.Choice]:
    """Build the harness choices for one scope.

    The scope keeps the harness it already selects. Clearing that override is
    a separate, explicit choice that names the harness that would be inherited.
    """
    choices: list[questionary.Choice] = []
    if scope_harness:
        choices.append(questionary.Choice(
            f"Keep {scope_harness} for this scope", value=HARNESS_KEEP,
            description="The harness this scope already selects",
        ))
    else:
        choices.append(questionary.Choice(
            f"No harness override in this scope (inherit {harness_label(lower.harness)})",
            value=HARNESS_KEEP, description="This scope stores no harness",
        ))
    choices.append(questionary.Choice("OpenCode", value=HARNESS_OPENCODE))
    choices.append(questionary.Choice("Hermes", value=HARNESS_HERMES))
    choices.append(questionary.Choice(
        "Claude Code", value=HARNESS_CLAUDE,
        description=("Select Claude Code for this scope; CLI curation is unavailable "
                     "until endpoint and model enforcement are verified"),
    ))
    if scope_harness:
        choices.append(questionary.Choice(
            f"Clear this scope's harness override; inherit {harness_label(lower.harness)}",
            value=HARNESS_CLEAR, description="Remove the harness this scope selects",
        ))
    return choices


def choose_harness(scope_harness: str | None, lower: Selection) -> tuple[str | None, str]:
    """Ask which harness this scope selects.

    Returns the scope's harness override and the harness that is effective
    next: the override, the inherited one, or the harness default.
    """
    answer = questionary.select(
        "Curator harness", choices=harness_choices(scope_harness, lower),
        default=HARNESS_KEEP, style=style(),
    ).unsafe_ask()
    if answer is None:
        raise Cancelled
    if answer == HARNESS_KEEP:
        override = scope_harness
    elif answer == HARNESS_CLEAR:
        override = None
    else:
        override = answer
    return override, override or lower.harness or DEFAULT_HARNESS


def model_choices(next_harness: str) -> list[questionary.Choice]:
    """Build the model choices for the harness that is effective next.

    The advertised OpenCode catalog is offered only for OpenCode, so a Hermes
    or Claude selection never reads a catalog.
    """
    choices = [questionary.Choice(
        "Inherited model (user default or harness model)", value=MODEL_INHERIT,
        description="Use the effective model from the user defaults or the harness",
    )]
    if next_harness == DEFAULT_HARNESS:
        choices.append(questionary.Choice(
            "Advertised OpenCode models", value=MODEL_ADVERTISED,
            description="Read the model list advertised by the installed OpenCode",
        ))
    choices.append(questionary.Choice(
        "Custom model (typed by hand; not verified)", value=MODEL_CUSTOM,
        description="Type a model ID yourself; Project Brain cannot verify it",
    ))
    return choices


def advertised_model_choices(catalog: ModelCatalog) -> list[questionary.Choice]:
    """Build the picker choices for an advertised catalog.

    The manual entry stays available as a clearly labeled, unverified fallback.
    """
    choices = [questionary.Choice(model, value=model) for model in catalog.models]
    choices.append(questionary.Choice(
        "Enter a model ID by hand (not verified)", value=MODEL_MANUAL,
        description="Project Brain cannot verify a typed model ID",
    ))
    return choices


def ask_manual_model(current: str | None) -> str | None:
    """Ask for a model ID that Project Brain cannot verify.

    Returns None when no ID is given, which leaves the model inherited.
    """
    value = ask_text(
        "Model ID (typed by hand; not verified against the advertised catalog)",
        current or "",
    ).strip()
    if not value:
        return None
    print(literal(f"Model {value} was not verified against the advertised catalog."))
    return value


def choose_advertised_model(current: str | None) -> str | None:
    """Pick a model from the IDs the installed OpenCode advertises.

    The catalog is read here, after the user chose the advertised-list action,
    so an unrelated choice never runs `opencode`. A missing, failed, empty, or
    malformed catalog keeps manual entry available and reports the reason.
    """
    catalog = advertised_models()
    if not catalog.available or catalog.empty:
        print(literal(f"Advertised OpenCode models are unavailable: {catalog.reason}."))
        print("Enter the model ID by hand; Project Brain cannot verify it.")
        return ask_manual_model(current)
    # The picker lists every advertised ID; the console stays compact so a
    # long catalog does not flood the scrollback.
    print(literal(f"Advertised OpenCode models: {len(catalog.models)} available."))
    if catalog.filtered:
        print(literal(f"{catalog.filtered} advertised line(s) were not valid model IDs "
                      "and were ignored."))
    default = current if current in catalog.models else catalog.models[0]
    selected = questionary.select(
        "Advertised OpenCode model", choices=advertised_model_choices(catalog),
        default=default, style=style(),
    ).unsafe_ask()
    if selected is None:
        raise Cancelled
    if selected == MODEL_MANUAL:
        return ask_manual_model(current)
    return selected


def choose_model(next_harness: str, config: Config) -> str | None:
    """Ask which model this scope stores.

    Returns None when the scope stores no model, so the inherited model stays
    effective.
    """
    answer = questionary.select(
        "Model selection", choices=model_choices(next_harness),
        default=MODEL_CUSTOM if config.model else MODEL_INHERIT, style=style(),
    ).unsafe_ask()
    if answer is None:
        raise Cancelled
    if answer == MODEL_INHERIT:
        return None
    if answer == MODEL_ADVERTISED:
        return choose_advertised_model(config.model)
    if next_harness == HARNESS_CLAUDE:
        message = "Model (bare Claude model name, no provider prefix)"
    else:
        message = "Model (provider/model for OpenCode; model name for Hermes)"
    return ask_text(message, config.model or "").strip() or None


def choose_provider(next_harness: str, scope_provider: str | None,
                   inherited_provider: str | None) -> str | None:
    """Ask for the Hermes provider that this scope stores.

    A provider inherited from a lower layer stays inherited. The scope keeps
    its own provider unless the field is cleared.
    """
    if next_harness != "hermes":
        return None
    if scope_provider:
        print(literal(f"Hermes provider in this scope: {scope_provider}"))
    else:
        print(literal("Hermes provider in this scope: not set "
                      f"(inherited: {inherited_provider or 'none'})"))
    return ask_text(
        "Hermes provider for this scope (optional; blank clears it)",
        scope_provider or "",
    ).strip() or None


def settings(root: Path, config: Config, lower: Selection | None = None) -> Config | None:
    """Ask for the curator settings that one scope stores.

    `config` holds the values the scope already stores. `lower` holds the
    values the scope inherits when it stores nothing. Returns None when the
    user declines a removal that the change requires.
    """
    inherited = lower or Selection()
    override, next_harness = choose_harness(config.harness, inherited)
    if next_harness == HARNESS_CLAUDE:
        print(literal("Claude Code CLI curation is unavailable: endpoint and model "
                      "enforcement are unverified."))
    if next_harness != "hermes" and config.provider:
        print(literal(f"Warning: the Hermes provider {config.provider} is Hermes-only."))
        label = HARNESS_LABELS.get(next_harness, next_harness)
        print(literal(f"Hermes provider will be cleared for {label}."))
        if not confirm("Remove the Hermes provider from this scope?"):
            return None
    model = choose_model(next_harness, config)
    provider = choose_provider(next_harness, config.provider, inherited.provider)
    if override is None and next_harness != HARNESS_OPENCODE and (model or provider):
        # A scope that stores a model or provider pins its harness, so the
        # version 1 rule cannot rebind an inherited Hermes or Claude to OpenCode.
        override = next_harness
    return check_config(root, replace(config, harness=override, model=model, provider=provider))


def choose_scope() -> str:
    scope = questionary.select(
        "Save curator settings to", choices=[
            questionary.Choice(
                "Project file (.projectbrain.toml) — committed with this repository",
                value="project"),
            questionary.Choice(
                "User defaults — shared by your projects, not committed", value="user"),
        ], default="project", style=style(),
    ).unsafe_ask()
    if scope not in {"project", "user"}:
        raise Cancelled
    return scope


def review_settings(root: Path, config: Config, selection: Selection | None = None) -> None:
    if selection is None:
        selection = resolve_selection(Layer(), Layer.from_config(config), Layer())
    summary([
        ("Project", root), ("Knowledge", config.knowledge_path),
        ("Harness", f"{selection.harness or 'harness default (OpenCode)'} ({selection.harness_source})"),
        ("Model", (f"{selection.model or 'inherited; provider, cost and endpoint unknown'}"
                   f" ({selection.model_source})")),
        ("Hermes provider", (f"{selection.provider or 'none / inherited for Hermes'}"
                             f" ({selection.provider_source})")),
    ])


def configure(root: Path, config: Config | None = None, user_defaults: UserDefaults | None = None,
              scope: str | None = None, user_path: Path | None = None) -> int:
    section("Configure curator")
    if scope is None:
        scope = choose_scope()
    if scope == "user":
        path = user_path or global_config_path()
        current = user_defaults or UserDefaults()
        chosen = settings(root, Config(version=1, knowledge_path="knowledge",
                                       harness=current.harness, model=current.model,
                                       provider=current.provider))
        if chosen is None:
            print("Cancelled.")
            return 0
        summary([("Scope", "User defaults (not committed)"), ("File", path),
                 ("Harness", chosen.harness or "harness default (OpenCode)"),
                 ("Model", chosen.model or "inherited; provider, cost and endpoint unknown"),
                 ("Hermes provider", chosen.provider or "none / inherited for Hermes")])
        if confirm("Save these curator settings to your user defaults?"):
            defaults = UserDefaults.from_layer(Layer.from_config(chosen))
            save_user_defaults(path, defaults)
            print(f"User defaults saved to {path}. The repository was not changed.")
            selection = effective_selection(config or load_config(root), path)
            summary([("Effective harness", (f"{selection.harness or 'harness default (OpenCode)'} "
                                            f"({selection.harness_source})")),
                     ("Effective model", f"{selection.model or 'inherited'} ({selection.model_source})")])
            if selection.harness == HARNESS_CLAUDE and chosen.harness != HARNESS_CLAUDE:
                print(literal(CLAUDE_CURATION_UNAVAILABLE))
        else:
            print("Cancelled.")
        return 0
    chosen = settings(root, config or load_config(root), lower_selection(user_path))
    if chosen is None:
        print("Cancelled.")
        return 0
    review_settings(root, chosen, effective_selection(chosen, user_path))
    if confirm("Save these curator settings?"):
        save_config(root, chosen)
        print("Curator settings saved.")
    else:
        print("Cancelled.")
    return 0


def init(root: Path) -> int:
    section("Initialize project")
    config = load_config(root)
    if (root / CONFIG_NAME).exists():
        print("Existing configuration preserved; initialization is idempotent.")
    else:
        knowledge = ask_text("Knowledge path (relative to project)", config.knowledge_path)
        chosen = settings(root, replace(config, knowledge_path=knowledge), lower_selection())
        if chosen is None:
            print("Cancelled.")
            return 0
        config = chosen
    planned = initialization_plan(root, config)
    source_map = discover_candidates(root, config.knowledge_path)
    review_settings(root, config, effective_selection(config))
    summary([("Source map", candidate_summary(source_map))])
    if source_map.unassessed:
        print(literal("Unassessed candidates (manual review): " + ", ".join(source_map.unassessed)))
    for path in planned:
        print(literal(f"  {path} ({'preserve' if path.exists() else 'create'})"))
    if confirm("Initialize this project?"):
        created = initialize(root, config)
        print(f"Initialized/adopted {literal(config.knowledge_path)}; created {len(created)} files.")
        for line in guidance_lines():
            print(literal(line))
    else:
        print("Cancelled.")
    return 0


def curate(root: Path) -> int:
    section("Curate knowledge")
    config = load_config(root)
    selection = effective_selection(config)
    config = check_config(root, replace(config, harness=selection.harness, model=selection.model,
                                        provider=selection.provider))
    if selection.harness == HARNESS_CLAUDE:
        raise ProjectBrainError(CLAUDE_CURATION_UNAVAILABLE)
    mode = questionary.select(
        "Curation scope", choices=[questionary.Choice(f"{mode}: {MODE_DESCRIPTIONS[mode]}", value=mode)
                                   for mode in MODES], default="inbox", style=style(),
    ).unsafe_ask()
    plan = curation_plan(root, mode, config)
    review_settings(root, config, selection)
    summary([("Scope", MODE_DESCRIPTIONS[mode]), ("Input paths", len(plan.inputs)),
             ("Source map", plan.review or "not applicable")])
    if plan.no_work:
        print(literal(plan.message or "No pending work; no harness launched."))
        return 0
    print("Permissions come from your harness. Partial edits are retained on failure.")
    if confirm("Run this curation plan?"):
        return run_curation(plan, confirmed=True)
    print("Cancelled.")
    return 0


def capture_note(root: Path) -> int:
    section("Capture approved note")
    text = questionary.text("Approved summary", multiline=True, style=style()).unsafe_ask()
    sources: list[str] = []
    while True:
        source = questionary.text("Evidence path (optional; blank continues)", style=style()).unsafe_ask().strip()
        if not source:
            break
        sources.append(source)
    config = check_capture(root, text, sources)
    summary([("Project", root), ("Destination", f"{config.knowledge_path}/inbox/capture-UUID.md"),
             ("Approved summary", text), ("Evidence paths", ", ".join(sources) or "none")])
    if confirm("Save this approved note?"):
        print(literal(capture(root, text, sources).relative_to(root)))
    else:
        print("Cancelled.")
    return 0


def _record_label(record: object) -> str:
    if not isinstance(record, dict):
        return "none"
    return (f"{record.get('outcome', 'unknown')} - {record.get('scope', 'unknown')} "
            f"with {record.get('input_count', 'unknown')} input(s), "
            f"{record.get('duration_ms', 'unknown')} ms")


def _run_state_label(runs: dict[str, object]) -> str:
    if not runs.get("available"):
        reason = runs.get("reason") or "unknown"
        return f"unavailable ({reason})"
    state = runs.get("state")
    if state == "no-runs":
        if runs.get("lock_present") or runs.get("curation_lock_present"):
            return "no recorded run; lock file present (liveness unknown)"
        return "no recorded run"
    return str(state)


def _lock_label(runs: dict[str, object]) -> str:
    labels = []
    if runs.get("lock_present"):
        labels.append("run-history lock present")
    if runs.get("curation_lock_present"):
        labels.append("curation lock present")
    if not labels:
        return "none"
    return ", ".join(labels) + "; liveness unknown"


def _count_label(count: object, exact: object, reason: object) -> str:
    """Render one count and mark it when it is not an exact total."""
    text = str(count)
    if exact is True:
        return text
    detail = str(reason) if reason else ""
    if detail:
        return f"{text} (unverified: {detail})"
    return f"{text} (unverified)"


def _blocked_label(report: dict[str, object]) -> str:
    """Render the blocked count and mark it when it is a lower bound.

    The blocked count comes from the bounded inbox scan, so its exactness is
    the scan's own completeness, which the report states in
    ``blocked_inputs_exact``. A journal that cannot be read does not change
    which inbox entries are blocked, so it does not make this count a lower
    bound.
    """
    count = str(report.get("blocked_inputs", 0))
    if report.get("blocked_inputs_exact") is True:
        return count
    reason = str(report.get("inbox_reason") or "")
    if reason:
        return f"{count} (unverified: lower bound; {reason})"
    return f"{count} (unverified: lower bound)"


def _estimate_label(estimate: object) -> str:
    if not isinstance(estimate, dict):
        return "unknown"
    basis = f"{estimate.get('scope', 'inbox')} with {estimate.get('input_count', 0)} input(s)"
    if estimate.get("input_count_exact") is False:
        basis = f"{basis}, unverified"
    status_value = estimate.get("status")
    if status_value == "historical":
        return (f"{estimate.get('min_ms')}-{estimate.get('max_ms')} ms ({basis}, "
                f"{estimate.get('samples')} comparable successful runs; "
                "rough local historical range)")
    if status_value == "unavailable":
        # An unavailable estimate has two causes: a history that cannot be
        # read, and a basis the report could not count. The report names the
        # cause, so the label has to keep the two apart.
        reason = estimate.get("reason")
        if reason:
            return f"unknown ({reason}; {basis})"
        return f"unknown (history unavailable; {basis})"
    return (f"unknown ({basis}; {estimate.get('samples')} comparable successful run(s), "
            "needs at least 5)")


def inspect(root: Path) -> int:
    section("Inspect / status")
    report = status_report(root)
    runs = report["runs"]
    assert isinstance(runs, dict)
    outcome_counts = runs.get("outcome_counts")
    if isinstance(outcome_counts, dict):
        outcomes = ", ".join(
            f"{name}={outcome_counts.get(name, 0)}"
            for name in ("success", "partial", "failure", "cancelled")
        )
    else:
        outcomes = "unavailable"
    inbox_scan = ("complete" if report["inbox_complete"]
                  else f"incomplete ({report['inbox_reason'] or 'unknown'})")
    knowledge_scan = ("complete" if report["knowledge_complete"]
                      else f"incomplete ({report['knowledge_reason'] or 'unknown'})")
    summary([
        ("Pending receipts", _count_label(
            report["pending_receipts"],
            report.get("pending_receipts_exact"),
            report.get("inbox_reason"),
        )),
        ("Raw drops (pending)", _count_label(
            report["raw_drops"],
            report.get("raw_drops_exact"),
            report.get("inbox_reason"),
        )),
        ("Blocked inputs", _blocked_label(report)),
        ("Inbox scan", inbox_scan),
        ("Canonical pages", report["canonical_pages"]),
        ("Catalog records", report["catalog_records"]),
        ("Folders", report["folders"]),
        ("Knowledge scan", knowledge_scan),
        ("Run state", _run_state_label(runs)),
        ("Latest attempt", _record_label(runs.get("latest_attempt"))),
        ("Latest success", _record_label(runs.get("latest_success"))),
        ("Latest partial", _record_label(runs.get("latest_partial"))),
        ("Run outcomes", outcomes),
        ("Lock files", _lock_label(runs)),
        ("Worker liveness", "unknown (a lock file does not prove an active worker)"),
        ("Duration estimate", _estimate_label(runs.get("estimate"))),
    ])
    try:
        config = load_config(root)
        selection = effective_selection(config)
        summary([
            ("Harness", (
                f"{selection.harness or 'harness default (OpenCode)'} "
                f"({selection.harness_source})"
            )),
            ("Model", (
                f"{selection.model or 'inherited; provider, cost and endpoint unknown'} "
                f"({selection.model_source})"
            )),
            ("Hermes provider", (
                f"{selection.provider or 'none / inherited for Hermes'} "
                f"({selection.provider_source})"
            )),
        ])
    except (ProjectBrainError, OSError):
        summary([("Settings", "unavailable")])
    git = report["git"]
    assert isinstance(git, dict)
    if git.get("available"):
        git_rows = [
            ("Working tree", "modified" if git.get("dirty") else "clean"),
            ("Changed files", git.get("changed_files")),
            ("HEAD", git.get("head") or "no commits"),
            (
                "Upstream tracking",
                "configured" if git.get("has_upstream") else "none",
            ),
            ("Remote", git.get("remote")),
            ("Freshness", git.get("freshness")),
        ]
        if "ahead" in git and "behind" in git:
            git_rows.append(
                ("Tracking", f"{git['ahead']} ahead, {git['behind']} behind")
            )
        summary(git_rows)
    else:
        summary([("Git diagnostics", f"unavailable ({git.get('reason')})")])
    return 0


def menu(start: Path) -> int:
    section("Choose an action")
    action = questionary.select("What would you like to do?", choices=[
        questionary.Choice("Install integrations", value="install"),
        questionary.Choice("Initialize project", value="init"),
        questionary.Choice("Configure curator", value="configure"),
        questionary.Choice("Curate knowledge", value="curate"),
        questionary.Choice("Capture approved note", value="capture"),
        questionary.Choice("Inspect / status", value="inspect"),
        questionary.Choice("Exit", value="exit"),
    ], style=style()).unsafe_ask()
    if action == "exit":
        return 0
    if action == "install":
        return install()
    project = ask_text("Project path (inside an existing Git repository)", str(start))
    root = repository_root(Path(project).expanduser())
    if action == "init":
        return init(root)
    if action == "configure":
        return configure(root)
    if action == "curate":
        return curate(root)
    if action == "capture":
        return capture_note(root)
    return inspect(root)
