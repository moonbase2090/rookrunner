# Review-gated workflow trust

Status: accepted policy conditions, with identity and attestation design still
proposed. No automatic execution authorization is implemented by this document.

## Accepted conditions

A workflow-editing pull request from a trusted organization member or configured
agent may run automatically only after an independent reviewer gives `SHIP` at
its exact full head SHA. Forks remain blocked. Missing, stale, or negative review
evidence must not grant automatic workflow trust. An arbitrary bot identity does
not establish trusted authorship.

This policy does not authorize a live deployment, change an operator's poller
configuration, or supply an agent or reviewer identity mapping. Explicit
operator approvals remain separate from automatic review-based admission.

## Existing implementation

`poll.py` checks repository identity and commit trust before
`Pass._accept_pr_workflow` checks the workflow diff. By default a workflow edit
is refused. `--allow-pr-workflow` is an invocation-only operator exception by
author association, with a repository-permission fallback. It does not inspect
reviewer verdicts. `--allow-untrusted` is a different exception and does not
satisfy the workflow-edit gate.

GitHub issue comments and formal reviews expose a posting account. That account
can be shared by multiple independent reviewers and by a pull request author.
The existing implementation has no authenticated mapping from those reviewers
to independent identities. Account names or text naming a seat or model cannot
supply that proof.

`workflow_review.head_verdict` parses only a first-line `SHIP at FULL_SHA` or
`CHANGES at FULL_SHA` naming the supplied full head. A matching string does not
establish its author, API provenance, or independence. This helper is not wired
to execution admission while that identity boundary remains undecided.

## Proposed boundary

The poller would collect review evidence through the existing bounded GitHub
HTTP client. Parse account identity, full head, review state, event identity,
and time at that API boundary. Keep identity authorization separate from the
pure verdict parser and from worker execution. Do not let workflow contents
supply trusted identities or reviewer evidence.

Before acceptance, the policy must establish the same-repository boundary,
trusted author identity, independently authenticated reviewer identity, and
current-head `SHIP`, with no unresolved current-head `CHANGES`. Unavailable,
malformed, incomplete, or ambiguous evidence must leave the request refused.
A later comment must not silently turn an old head's approval into a new head's
approval. Review API pagination and failed reads must not turn partial evidence
into permission to run.

Two identity designs need an owner decision:

- Configure trusted immutable GitHub identities and require different author and
  reviewer accounts. This can authenticate an App author reviewed by another
  account. It cannot establish independence for reviewers sharing the author's
  GitHub account.
- Introduce an authenticated review attestation that identifies the independent
  reviewer separately from the shared posting account. Its issuer, credentials,
  scope, revocation, and immutable head binding need a separate contract.

Neither design is accepted here. Do not hardcode an App login, infer a reviewer
from prose, or treat all GitHub accounts of type `Bot` as authorized agents.
The reporting App identity does not identify the authorized authoring App.

## Required evidence

Focused checks must cover trusted member and configured-agent approvals,
unrecognized identities, forged verdict text, missing or stale heads, current
`CHANGES`, absent or withdrawn approvals, incomplete API reads, retries, and
forks. Exercise the actual poll admission path and verify accepted input identity
and durable results, rather than only parsing a string.

A behavior-changing PR requires clean-VM proof in the PR before independent
reviewer `SHIP`. A run is successful only at terminal `succeeded` with
`exit_code=0` for the identified input. A parsed verdict, trust status, or accepted
submission alone is not execution success.
