# Poll state size and job placement: proposals

Status: proposed. Nothing here is accepted direction or implemented behavior.
No engine change should start until a reviewer has accepted a design.

## 1. Poll state size

### What happens today

`poll.json` is read with a hard 1 MiB limit and must be mode 0600. A file over
the limit, or one that does not parse, stops the pass with `STATE_INVALID`.

When the engine saves, a state over the limit is trimmed once: it drops entries
from `completed` whose `status_sha` and `tested_commit` do not appear anywhere
else in the state, then fails with "poll state is over the size limit" if it
is still too large.

### Measured on two busy repositories (compact JSON, bytes)

| section | pods | saas |
|---|---|---|
| completed | 710 000 | 441 000 |
| tips | 27 000 | 16 000 |
| pulls | 24 000 | 0 |
| submissions | 400 | 14 000 |
| trust_statuses | 2 900 | 7 400 |
| refusals + workflow_refusals | 4 900 | 6 800 |
| total | 770 000 | 486 000 |

`completed` is 90 percent of the file and holds 1 400 to 2 000 retired entries.
The trim keeps an entry whenever its commit shows up in any other section.
Counting that on the two states above: 1 334 of 1 414 retired entries (saas) and
1 943 of 1 953 (pods) are kept this way, almost all because `tips` names their
commit (1 297 and 1 190) or, for pods, `pulls` does (1 909). Those sections hold
commits of branches and pull requests that no longer matter, so the trim removes
little and the file grows with every push until a pass fails.

Two further effects add entries nobody needs:

- Runs queued for a head that was superseded, or for a pull request that has
  since merged, stay queued until they get a slot, then run and are retired.
- Branch-push runs duplicate the pull request merge-ref run for the same head.

### Proposal

1. Decide liveness from what can still matter, not from any mention. A commit is
   live only if it is the current tip of an open pull request or of the default
   branch, or belongs to a submission that is not yet retired. Mentions in `tips`
   or `trust_statuses` do not keep a `completed` entry.
2. Keep a bounded tail regardless: the newest N retired entries per context and
   ref (suggest 3), so a retry still finds its base.
3. Prune `tips`, `pulls`, `trust_statuses` and the refusal lists to refs that
   still exist upstream, on the pass that already lists them.
4. On every pass, drop queued entries for a pull request that is closed and for
   a head that is no longer the pull request head. Report each as a skip with a
   reason so the journal shows it.
5. Keep the hard limit as the backstop. Never write above it; if trimming cannot
   get below, stop with the existing error.

Tests: a state over the limit shrinks below it and keeps every open pull request
head; a retired entry for a deleted branch is dropped; a retry for a live head
still finds its base; a queued entry for a merged pull request is dropped and
reported.

Open question: whether the cap on retired entries needs to be configurable per
repository.

## 2. Preferring one host for a job

### What exists

A place already takes an optional `jobs` list. A place with `jobs` accepts only
those job ids, and the poller skips it for any other job; a job with no
accepting place waits with reason `capacity`. So a rule that keeps a job off a
host needs no engine change, only a different `--place` argument.

### Why

The browser job of one pull request ran on the slower host and hit the job
timeout in its gates step after 26 minutes. The same job takes about 8 minutes
on the faster host. 
### Proposal

1. Configuration only: give the slower place a `jobs` list of every configured
   job except `browser`. The browser job then waits for the faster host.
2. Cost: `browser` is serialized behind the faster host's single slot, so a
   queue of browser jobs is slower in wall time than today's split. Measure
   queue depth before and after for a week.
3. Alternative, if serialization hurts: raise the job timeout for `browser` in
   the workflow. This hides a slow host rather than choosing a fast one.
4. Alternative needing engine work: a soft preference, where a place lists
   `prefer` jobs and others use it only when the preferred place is full for a
   set time. Not proposed until measurements show the hard rule is too slow.

Tests for the configuration change: a poll pass with the new `--place` list
places `browser` only on the fast host, places every other job on either host,
and leaves `browser` waiting with reason `capacity` when the fast host is full.

Rollout: change the pass script, run one pass, check the skip summary, keep the
previous script as the restore file. Do not change it before this proposal is
reviewed.
