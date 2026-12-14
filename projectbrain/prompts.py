from __future__ import annotations

import os
import sys
from dataclasses import replace
from pathlib import Path

import questionary
from prompt_toolkit import print_formatted_text
from prompt_toolkit.formatted_text import FormattedText

from .curation import MODES, curation_plan, run_curation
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
    status,
)

MODE_DESCRIPTIONS = {
    "initial": "Build knowledge from existing project sources",
    "inbox": "Review pending approved notes",
    "changes": "Review local project changes",
    "lint": "Review knowledge structure and consistency",
    "full": "Review all discovered project sources",
}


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
    return int(refused)


def effective_selection(config: Config, user_path: Path | None = None) -> Selection:
    """Resolve the effective settings from the project file and user defaults.

    `user_path` is the user-level file to read, so an isolated home is used
    instead of the ambient user configuration.
    """
    user_defaults = load_user_defaults(user_path or global_config_path())
    return resolve_selection(Layer(), Layer.from_config(config),
                             user_defaults.layer() if user_defaults else Layer())


def settings(root: Path, config: Config) -> Config:
    harness = questionary.select(
        "Curator harness", choices=[
            questionary.Choice("Harness default (inherited)", value="default"),
            questionary.Choice("OpenCode", value="opencode"),
            questionary.Choice("Hermes", value="hermes"),
        ], default=config.harness or "default", style=style(),
    ).unsafe_ask()
    harness = None if harness == "default" else harness
    model_choice = questionary.select(
        "Model selection", choices=[
            questionary.Choice("Inherited model (user default or harness model)", value="inherit"),
            questionary.Choice("Custom model", value="custom"),
        ], default="custom" if config.model else "inherit", style=style(),
    ).unsafe_ask()
    model = None
    if model_choice == "custom":
        model = ask_text(
            "Model (provider/model for OpenCode; model name for Hermes)",
            config.model or "",
        ).strip()
    provider = None
    if harness == "hermes":
        provider = ask_text(
            "Hermes provider (optional; blank inherits)",
            config.provider or "",
        ).strip() or None
    elif config.provider:
        print("Hermes provider will be cleared for OpenCode.")
    return check_config(root, replace(config, harness=harness, model=model, provider=provider))


def choose_scope() -> str | None:
    scope = questionary.select(
        "Save curator settings to", choices=[
            questionary.Choice(
                "Project file (.projectbrain.toml) — committed with this repository",
                value="project"),
            questionary.Choice(
                "User defaults — shared by your projects, not committed", value="user"),
        ], default="project", style=style(),
    ).unsafe_ask()
    return scope if scope in {"project", "user"} else None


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
    if scope is None:
        print("Cancelled.")
        return 0
    if scope == "user":
        path = user_path or global_config_path()
        current = user_defaults or UserDefaults()
        chosen = settings(root, Config(version=1, knowledge_path="knowledge",
                                       harness=current.harness, model=current.model,
                                       provider=current.provider))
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
        else:
            print("Cancelled.")
        return 0
    chosen = settings(root, config or load_config(root))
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
        config = settings(root, replace(config, knowledge_path=knowledge))
    planned = initialization_plan(root, config)
    review_settings(root, config, effective_selection(config))
    for path in planned:
        print(literal(f"  {path} ({'preserve' if path.exists() else 'create'})"))
    if confirm("Initialize this project?"):
        created = initialize(root, config)
        print(f"Initialized/adopted {literal(config.knowledge_path)}; created {len(created)} files.")
    else:
        print("Cancelled.")
    return 0


def curate(root: Path) -> int:
    section("Curate knowledge")
    mode = questionary.select(
        "Curation scope", choices=[questionary.Choice(f"{mode}: {MODE_DESCRIPTIONS[mode]}", value=mode)
                                   for mode in MODES], default="inbox", style=style(),
    ).unsafe_ask()
    config = load_config(root)
    selection = effective_selection(config)
    config = check_config(root, replace(config, harness=selection.harness, model=selection.model,
                                        provider=selection.provider))
    plan = curation_plan(root, mode, config)
    review_settings(root, config, selection)
    summary([("Scope", MODE_DESCRIPTIONS[mode]), ("Input paths", len(plan.inputs))])
    if plan.no_work:
        print("No pending work; no harness launched.")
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


def inspect(root: Path) -> int:
    section("Inspect / status")
    facts = status(root)
    config = load_config(root)
    review_settings(root, config, effective_selection(config))
    summary([("Working tree", "modified" if facts["dirty"] else "clean"),
             ("HEAD", facts["head"] or "no commits"),
             ("Upstream", facts["upstream"] or "none"), ("Remote", facts["remote"]),
             ("Freshness", facts["freshness"])])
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
