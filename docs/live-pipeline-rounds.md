# Live pipeline rounds

Synthetic repositories and a disposable profile only. Model per round is recorded. No real profile data.

## Round 1 (2026-12-20) - blocked by harness flags

- Repo: synthetic README plus .projectbrain.toml; disposable HOME/XDG with a copied OpenCode config.
- Command: `pb curate initial --harness opencode --model opencode-go/deepseek-v4.1-flash --run --yes`.
- Result: exit 1, no edits. Harness error: `Unrecognized flag: --dir in command opencode run`.
- Analysis: `curation_plan` builds `opencode run --dir <root> --model ...`; the installed OpenCode build (`opencode --version`: opencode v2.4.2) rejects `--dir`. This is a pipeline/harness compatibility defect independent of model quality; fix the argv (or document and select the compatible binary) before the next live round.
- Not yet tried: `opencode-go/deepseek-v4.1-flash-fast`, any variant suffix, or a different installed opencode binary.
