# Claude headless verification

This record documents the offline verification for task 2.1 of the
[Claude Code harness change](../openspec/changes/add-claude-code-harness/tasks.md).
It covers the documented Claude Code headless flags and their limits without a
real Claude binary, real profile, network request or model call. It does not add
production dispatch or a production tool allowlist.

## Documented contract checked

The official Claude Code documentation was checked through Context7 during this
task. It documents that:

- `--bare` with `-p` skips hooks, skills, commands, subagents, MCP servers,
  `CLAUDE.md` and the Claude.ai subscription login. An API or cloud credentials
  environment is needed instead.
- `--allowedTools` preapproves named tools.
- `--permission-mode dontAsk` denies most permission prompts that are not
  preapproved.
- `--output-format json` returns a result object.

The probe pins this synthetic invocation shape:

```sh
claude --bare -p "<synthetic prompt>" \
  --allowedTools "<synthetic tool fixture>" \
  --permission-mode dontAsk \
  --output-format json
```

The tool value is a test fixture token, not a Project Brain allowlist. No
production allowlist is defined or implied by this record, and preapproved
tools plus `dontAsk` are defense in depth, not isolation.

## Offline fake-executable probe

[`tests/test_claude_headless_probe.py`](../tests/test_claude_headless_probe.py)
creates a temporary fake executable named `claude`, then runs it from a
temporary working directory with a temporary home and `CLAUDE_CONFIG_DIR`. It
uses a minimal explicit environment, standard input from `/dev/null`, and no
terminal. The fake writes a JSON record in the temporary tree and emits a
synthetic result object.

The tests verify only caller-side contract and process handling:

- The exact flags, order, synthetic prompt and synthetic tool fixture reach the
  fake executable.
- Standard input is not a terminal and yields no bytes, so the invocation does
  not wait for interaction.
- Only explicitly supplied credential environment is present; ambient
  credential or sentinel variables from the test process do not leak in. A
  synthetic `ANTHROPIC_API_KEY` placeholder demonstrates explicit passing only
  and is not a real credential.
- The temporary profile directory stays untouched.
- A synthetic result object is parsed as success.
- A nonzero exit, malformed or non-result JSON, a result object with
  `is_error: true`, and a missing executable are reported as failures.
- A timed-out fake process is killed and reaped.

## What this does not prove

The fake executable is cooperative, so this probe is not evidence about real
Claude Code behavior. In particular, it cannot prove:

- that a real Claude Code binary accepts or enforces these flags;
- that `--bare` disables hooks, skills, commands, subagents, MCP servers,
  `CLAUDE.md` or subscription login;
- that `--allowedTools` or `--permission-mode dontAsk` enforces an allowlist or
  denies permission prompts;
- endpoint identity, credential authentication, provider or cloud terms, model
  identity, response quality or cost;
- timeout, cleanup, filesystem or network behavior of a real process;
- that the invocation is a sandbox or a production security boundary.

Some properties require separate verification with the actual installed
Claude Code version and an operator-approved environment; a live call requires
separate approval. A live call alone cannot establish an enforced outbound
boundary. Claude unattended dispatch remains unavailable rather than inferred
safe from a fake or a successful response.

## Live check against the local Qwen4 gateway (2026-12-20)

With operator approval for synthetic checks on the local Qwen4 gateway only
(`http://<gateway-ip>:<port>/v1`, model `example-local-model` on the local gateway), the
installed Claude Code 2.1.353 was run headlessly in a disposable HOME and
`CLAUDE_CONFIG_DIR` against that gateway through the CLI-owned loopback
route in `projectbrain/claude_dispatch.py`. The gateway speaks the Anthropic
Messages API; Claude Code posted to `/v1/messages?beta=true`.

Observed in that check:

- The CLI route forwarded the approved model to the pinned endpoint and
  refused nothing; the upstream reported `Qwen4-35B-A3B` in the response.
- `claude --bare -p ... --allowedTools "Bash,Read,Edit" --permission-mode
  dontAsk --output-format json` exited 0 with `is_error` false.
- That build exposes only `Bash`, `Read` and `Edit` in this mode; `Write`,
  `Glob` and `Grep` were not offered to the model. The allowlist therefore
  uses those three tools, and a file was written through `Bash`.
- `pb curate initial --harness claude ... --run --yes` completed against a
  synthetic repository with post-run lint passing and a run-history record.

Not established by that check: that Claude Code only contacts the loopback
route (it has no other credentials, but a process can still open other
sockets), that the model output is useful, or that the plaintext local peer
is authenticated. The check is not a sandbox test and no real profile was
read or written.

## Local checks

Run the targeted probe from the checkout:

```sh
python -m unittest discover -s tests -p 'test_claude_headless_probe.py' -v
ruff check tests/test_claude_headless_probe.py
```

The tests use temporary directories only. They make no model call and do not
read or modify a real Claude profile.
