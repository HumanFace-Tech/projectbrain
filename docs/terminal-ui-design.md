# Inline terminal prompts

The interface is a small sequence of inline prompts, not a full-screen app.
The initial Textual direction was rejected and is not part of the product.

Use Questionary with prompt_toolkit for arrow-key single choices, Space-to-toggle
checkboxes, styled confirmations, and ordinary labeled text inputs where a path
or custom model name is needed. Output stays in terminal scrollback. No dashboard,
alternate screen, mouse-focused widgets, animations, or terminal-app lifecycle.
Keep presentation modest: a short heading, concise step descriptions, readable
aligned summaries, teal highlights, and explicit cancel/confirm choices. Honor
NO_COLOR and keep noninteractive output free of terminal escape sequences.

`pb` in a terminal offers an action menu. Existing commands and flags remain for
automation. `pb install` interactively detects integrations and lets users check
which to install; show all destinations and preflight every selected plan before
confirmation and writes. `pb configure` uses arrow choices for harness and inherited
versus custom model settings. Initialization and curation from the menu reuse
existing operations and their review/consent boundaries. No model, network probe,
or live-profile mutation occurs merely from entering a menu or selecting options.

Reuse safe repository and installer functions directly; do not invoke the CLI
through a shell. Ctrl+C/EOF cancels without treating a partial answer as consent.
Model runs use the ordinary terminal with no auto-approval flags. When curation
has no pending work, report that and do not launch anything. Paths and evidence
are displayed as literal text, not interpreted as markup or control sequences.

Verify prompt selection with prompt_toolkit pipe input and dummy output, plus
mocked flow tests for final confirmation, cancellation, and fake-home installation.
Keep tests proportional: no visual browser harness or full-screen screenshot suite
is needed. Preserve the unit and isolated installed-wheel lifecycle checks.
