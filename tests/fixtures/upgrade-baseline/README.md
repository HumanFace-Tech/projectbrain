# Upgrade baseline fixture

`profile/` contains exact copies of the bundled Project Brain assets committed at
baseline commit `1085d2385ac3a217b43354e262ef21f241f60452` (`chore: establish
Project Brain baseline`). They were captured from the public version-controlled
source under `projectbrain/assets/` and renamed into the installed profile layout:
`skills/project-brain/...` stays in place, while `opencode/commands/` and
`opencode/agents/` map to `commands/` and `agents/`. No user profile data,
credentials, secrets, or private project content is included.

The files are checked in statically so tests can exercise an upgrade from the
baseline without Git history, network access, or a real harness profile.

`SHA256SUMS` pins the SHA-256 digest of every file under `profile/`. Verify the
fixture from this directory with `sha256sum -c SHA256SUMS`. The manifest test in
`tests/test_upgrade_lifecycle.py` checks the same digests and rejects any entry
whose path escapes `profile/` with a `..` segment.
