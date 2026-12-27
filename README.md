# Project Brain

Project Brain keeps a small, human-reviewed Markdown knowledge base in a project's Git repository. It helps teams carry forward durable decisions and facts without replacing the source documents they already trust. The CLI handles local setup and checks; an approved model can help curate when you configure and authorize one.

## How it works

```mermaid
flowchart LR
    A[Capture an approved summary] --> B[Curate and review]
    B --> C[Keep reviewed knowledge on the shelf]
    C --> D[Search with Git]
```

Captures are pending inbox records, not knowledge pages. Curation should check evidence, update the appropriate Markdown page, and leave anything unresolved pending. Project Brain has no `pb query` command; search the shelf with tools such as `git grep`. See [curation](docs/curation.md) for the full review and journal workflow.

## Five-minute start

You need Python 3.11 or later and Git. Clone and install the CLI, then try it in a disposable repository:

```sh
git clone https://github.com/HumanFace-Tech/projectbrain.git
cd projectbrain
python -m venv .venv
. .venv/bin/activate
python -m pip install .

sample=$(mktemp -d)
cd "$sample"
git init -q
printf '# Demo parser\n\nFacts are written as one JSON object per line.\n' > README.md
pb init
pb capture --summary 'Facts are written as one JSON object per line.' --source README.md
pb curate inbox
```

The final command previews the pending capture; it does not call a model or write a shelf page. This is the complete no-model quickstart. A real curation run needs a configured, approved model and harness, a separate `--run` invocation, and human review of the resulting diff. See [getting started](docs/getting-started.md) before running one.

When you're finished, leave the sample directory and remove it.

If Project Brain was installed with `uv tool install`, `pb update` previews and
runs the matching `uv tool install --force --reinstall` command after
confirmation (or `--yes`). It refuses source checkouts and the PEX artifact, and
it does not update installed harness profile assets; rerun `pb install` to
refresh those.

## What Project Brain is not

- It is not a replacement for source code, specifications, ADRs, or existing documentation.
- It does not automatically ingest conversations or treat captures as verified facts.
- It does not include a `pb query` feature, background worker, or automatic curation.
- A model's output and a clean lint result do not prove that knowledge is correct.
- Prompts and harness permissions are not a security sandbox.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success, including help, previews, no work, a declined confirmation, and clean lint. |
| `1` | Command failure, such as a refused install, failed recovery, failed harness launch, or lint findings. |
| `2` | Command-line usage error, such as an unknown option. |
| `130` | Cancellation by Ctrl+C or end of input. |

`pb curate --run` passes through a positive harness exit code, including `2`.
If there is no positive code to pass through, a signal, failed Claude dispatch,
or failed post-run checks produce `1`.

## Learn more

- [Getting started](docs/getting-started.md)
- [Hands-on test](docs/hands-on-test.md)
- [Open-source readiness](docs/open-source-readiness.md)
- [Curation and journal workflow](docs/curation.md)
- [Contributing](CONTRIBUTING.md)

## License

MIT. See [LICENSE](LICENSE).
