# Decisions and specification integration

## Discover decisions in place

Search headings, tables, indexes, and links as well as ADR directories. A project
may bundle many decisions into `design.md`. Identify each decision by its real
title/ID, section anchor, status, scope, rationale, and supersession relationships.
Read the surrounding status text; numbering alone does not imply acceptance.

Maintain a `decision-index` page only when it helps readers. Summarize the effect
and link to the original file or bundled heading. Do not copy full ADRs, renumber
them, move them, or write new authoritative decisions during routine curation.
Preserve rejected and superseded decisions as history with explicit relationships.

## OpenSpec

Distinguish current specs from active changes containing proposals, deltas,
designs, and tasks. Inspect archive entries as historical evidence; archive
membership alone does not prove a feature is deployed or still current. Follow
the project's actual paths and statuses, not a guessed fixed layout. Link current
requirements, accepted decisions, and implementation separately. Report apparent
promotion or archive inconsistencies without changing the source specification.

## Spec Kit

Locate the project's constitution and feature specs/plans/tasks/checklists. Read
their current status and acceptance evidence. A plan is intent, a task checkbox
is a progress claim, and source/tests are observed implementation. Do not infer
completion or acceptance from branch numbers, directory names, or a template's
default status. Record which requirement or decision a knowledge claim refers to.

## Reconcile without rewriting history

For each affected topic, identify the accepted intent, observed implementation,
and any still-active proposal. If they agree, cite each for its own role. If they
disagree, describe the divergence and its practical risk, then record the needed
decision or missing evidence. Do not mark an ADR superseded unless an authoritative
source explicitly establishes that relationship.

For example, an accepted decision requires local storage while an active proposal
suggests a hosted service. Keep local storage as accepted intent, label the hosted
design as a proposal, and check code before describing current runtime behavior.
If code already uses hosting, record a contradiction rather than quietly promoting
the proposal or editing the original decision.
