# Research notes

Project Brain takes inspiration from external work but implements only the behavior documented in the source tree. A research link is not a dependency, endorsement, security guarantee, or claim that an integration has been tested.

## Accepted direction

- **Karpathy's LLM Wiki** is an inspiration for ingest, query, and lint as knowledge-maintenance activities. Project Brain differs by keeping human-authored Markdown and existing project sources authoritative. See [the original gist](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f).
- **arc42** is a coverage checklist for topics such as context, constraints, components, runtime, deployment, decisions, quality, and risks. It is not a mandatory directory structure or a requirement to create every section. See [arc42 overview](https://arc42.org/overview/).
- **Agent Skills** provides a portable directory and `SKILL.md` format used by the bundled skill. See the [specification](https://agentskills.io/specification).
- **OpenCode** and **Hermes** provide native skill invocation. OpenCode also supports the installed command and curator agent. Hermes uses `/project-brain` as a skill invocation, not a custom named-agent format. See the official [OpenCode skills](https://opencode.ai/docs/skills/), [commands](https://opencode.ai/docs/commands/), [agents](https://opencode.ai/docs/agents/), [CLI](https://opencode.ai/docs/cli/), and [config](https://opencode.ai/docs/config/) pages, and the Hermes [skills](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills), [CLI](https://hermes-agent.nousresearch.com/docs/reference/cli-commands), and [configuration](https://hermes-agent.nousresearch.com/docs/user-guide/configuration) guides.

The current integration code and installed asset files remain the authority for behavior. Harness docs can change; check them against the version in use.

Hermes's CLI contract has an important mode distinction. Its current CLI reference says `hermes chat -q` seeds an interactive session on a real TTY unless `--oneshot` is supplied; non-TTY use implies one-shot behavior. Project Brain therefore launches `hermes chat --oneshot -q ...` explicitly. Recheck the [Hermes CLI reference](https://hermes-agent.nousresearch.com/docs/reference/cli-commands) against the installed release before relying on automation, because one-shot flags and TTY behavior are harness contracts, not Project Brain guarantees.

## Next-revision harness checks

- **Model picker (PB-001):** OpenCode v2.4.1 confirms `opencode models` in its local help, without a JSON option. The [CLI reference](https://opencode.ai/docs/cli/commands/) describes advertised model listing, and the [upstream implementation](https://github.com/anomalyco/opencode/blob/ee91f190c5786e2d2ae71bbbdc91230568dedec4/packages/opencode/src/cli/cmd/models.ts) emits one `provider/model` ID per line. Use the bare command, with no refresh or extra flags. Local help was checked; enumeration against a real profile was not. A missing, empty, malformed, failed, or timed-out catalog leaves manual entry available and unverified.
- **Worker route (PB-002):** Current CLI curation waits for the harness process. [OpenCode agents](https://opencode.ai/docs/agents/) documents native child sessions, not headless dispatch of a subagent-only identity through `opencode run --agent`. [Hermes delegation](https://hermes-agent.nousresearch.com/docs/user-guide/features/delegation) documents background work in sessions that can receive later completions; one-shot CLI runs wait for children. Keep inputs pending with `pb curate inbox` as the explicit manual fallback until a Project Brain worker route is verified for permissions, completion, cancellation, and shared-worktree safety. A background harness server alone is not that route.

## No-pip packaging prototype (PB-004)

Start with [PEX](https://docs.pex-tool.org/) for Linux servers that already have
compatible Python. For the prototype, replace `path/to/projectbrain.whl` with
the path to the built wheel:

```sh
pex path/to/projectbrain.whl -c pb -o pb
```

Keep the default layout: PEX's
`--venv` layout, even with `--venv-site-packages-copies`, introduced symlinks that
the installer correctly rejected.

The default layout passed `--help`, fake-home dry run and install, project init,
and lint on Linux x86_64 with Python 3.11 and no pip in the runtime environment.
Build tooling used pip; the installed artifact did not. It still needs host
Python, Git, a writable PEX cache, and a harness for model-backed use. This was
one local smoke test, not a release or a target-server compatibility claim.

For delivery, pin build inputs, verify artifact checksums, and test on the
target distro and architecture, including offline runtime, terminal interaction,
and upgrade/rollback. `pipx` still requires an installer on the target. A
[PEX scie](https://docs.pex-tool.org/scie.html) or a PyInstaller binary can bundle
Python if the server lacks it, at the cost of platform-specific builds and
additional maintenance.

## Deferred candidates

Obsidian is a possible visual client, not a required dependency. LiveSync and Easy Git were named as synchronization candidates in the original brainstorm, but Project Brain has not verified, deployed, or integrated them. Synchronization is a separate engineering problem from semantic curation. Any pilot must test concurrent edits, deletes, identity/path mapping, recovery, encryption and access policy, and publication behavior before being treated as safe.

The repository brainstorm also records the original direction and other proposed components. It is historical input rather than a feature list or implementation contract. The [initial design](design.md) and live code define current boundaries.

## Accepted and rejected assumptions

- Accepted: one reusable shared skill; harness-native models and permissions; knowledge stored in the project repository; existing ADRs and specification systems remain in place.
- Accepted: arc42 can help check coverage, but no mandatory arc42 skeleton is imposed.
- Rejected for current scope: a second custom tool-using agent runtime and direct API-key handling by Project Brain.
- Rejected: model output as authority, a clean linter as proof of correctness, a single vault as an access boundary, and Git as a backup for uncommitted drafts.
- Deferred: sync bridge and multi-device vault, scheduler, durable queue, semantic revision cursor, and automatic session capture.

## Sources

Original research references are listed in [`brainstorm.md`](../brainstorm.md). Their presence there documents inspiration, not validation. This page calls out the sources relevant to the current skills and architecture without asserting that optional products have been piloted.
