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

`pb` in a terminal offers an inline action menu. Arrow keys move the selection and
Enter chooses it. The status inspection is a menu option and can be reached with
arrow navigation. Existing commands and flags remain for automation. `pb install`
interactively detects integrations and lets users check which to install; show all
destinations and preflight every selected plan before confirmation and writes.
`pb configure` uses arrow choices for harness and inherited versus custom model
settings. Initialization and curation from the menu reuse existing operations
and their review/consent boundaries. The verified terminal flow for status ran
without calling a harness, changing the project or profile, or printing private
file content.

Reuse safe repository and installer functions directly; do not invoke the CLI
through a shell. Ctrl+C/EOF cancels without treating a partial answer as consent.
Model runs use the ordinary terminal with no auto-approval flags. When curation
has no pending work, report that and do not launch anything. Paths and evidence
are displayed as literal text, not interpreted as markup or control sequences.

The PTY end-to-end tests exercise arrow-key navigation to status, `NO_COLOR`,
Ctrl+C cancellation at the menu, and EOF cancellation during configuration.
Cancellation exits 130 without project or home writes. With stdin or stdout not
attached to a terminal, bare `pb` prints help without starting prompts or emitting
terminal escapes.

The model-picker PTY test uses disposable profiles and fake harness executables.
Its fake `opencode models` command exits unsuccessfully, so the prompt offers
manual model entry and marks the entered ID unverified. It verifies settings
persistence, not that the model exists or can run. This test makes no model call
and does not verify production harness behavior.
