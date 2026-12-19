# Design

## Context

See the proposal and inbox-curation scenarios. Raw staging is local-only; CLI curation already refuses raw inbox inputs and any private storage. Native harness invocations bypass that guard, and shared-UID access and prompts do not provide isolation.

## Goals / Non-Goals

**Goals:** Keep sensitive and uncertain material private; bind human approval to a specific publication; detect obvious leaks without disclosing them in operational records.

**Non-Goals:** Calling models, proving semantic anonymity by pattern matching, weakening the existing raw/private-storage curation guard, or claiming to confine a native harness or hostile same-user process.

## Decisions

- Treat uncertain input as held, not implicitly safe. Pattern checks help identify obvious categories but cannot certify absence of sensitivity.
- Use a private, human-reviewed candidate without transmitting raw input to a model. Approval binds exact candidate bytes, source version, destination and expected destination state. A changed input, candidate or destination requires fresh approval. Rewriting may be done offline by the human acting as curator; an automatic rewrite is not a prerequisite for holding safely.
- Verify ignored, untracked, private storage and archive the raw version without overwrite before publication. Fail closed on ambiguous recovery; preserve the raw source and never delete it. Do not claim that a multi-file operation is atomic.
- Use content-free fixed diagnostics and metadata-only journals and manifests. Keep source-to-candidate associations in private storage. Preview of the candidate is intentionally shown only to the approving human, not emitted as an operational log.
- Apply bounded name/evaluation and private-text overlap checks before publication and during shelf lint. Incomplete archive scans block publication. Passing checks does not replace human judgment or prove anonymity.
- Preserve the existing CLI private-storage guard and explicitly document native invocation as outside that guard. Filesystem isolation remains an operator responsibility.

## Risks / Trade-offs

- Pattern checks miss paraphrase, indirect identifiers and novel phrasing → human review and default hold are mandatory.
- Private storage inside a repository can still be accessed by processes running with the same user's permissions → never treat ignore rules or harness instructions as confinement.
- Crashes between archive, publication and journal updates can create partial state → verify actual bytes and expected destination on retry; never infer approval.

## Migration Plan

Add the gate without reclassifying existing receipts as safe or modifying existing raw files. Document manual review, limitations and recovery. Rollback must not delete private source or archive copies.
