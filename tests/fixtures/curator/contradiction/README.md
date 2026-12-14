# Token Checker

Token Checker decides whether an incoming request carries a valid API token.
It is the front door of the Ledger API service.

## What it does

A request arrives with a bearer token. Token Checker looks that token up in
the local token store and reports whether it is valid, expired, or revoked.
The lookup is a local read. The token decision is made inside this repository,
against data this repository already owns.

## Why the check is local

Token checks sit in front of every request. Keeping them local keeps the
decision in the process that owns the token store, avoids a network round trip
on the hot path, and keeps tokens from leaving the process. The project treats
"the check happens here" as a property of the design rather than an
optimization detail.

## Layout

- `docs/decisions.md` - bundled decision records, including the accepted
  decision about where token validation runs.
- `src/auth.py` - the token check entry point.

## Scope

This project contains the token checker only. There is no user interface, no
build pipeline, and no deployment automation.
