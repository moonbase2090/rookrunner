# Test failure policy

Every job starts **required**. All four policies run the job normally. Scheduling,
concurrency groups, workflow trust and approval rules stay the same. A test
that needs exclusive access to a resource can still be advisory.

| Policy | Use | GitHub App check on test exit 1 |
| --- | --- | --- |
| required | Correctness, security, data integrity, release checks | Failure |
| advisory | Useful evidence such as a timing target | Neutral |
| experimental | A new test being evaluated | Neutral |
| quarantined | A tracked intermittent failure with a deadline | Neutral until expiry |

## Register an observation

1. Keep mandatory checks in their existing workflows. Give each independently
   classified test or suite its own job in `.github/workflows/observations.yml`.
   Use the normal workflow review and polling setup. Start with a required run.

   ```yaml
   on: pull_request
   jobs:
     observe-latency:
       runs-on: ubuntu-latest
       steps:
         - id: test
           run: ./check-latency
   ```

2. Use an unconditional job with an `observe-` ID, no matrix or dependencies
   and an unconditional final shell step named by `id: test`. Perform setup
   in earlier steps. Reserve exit 1 from the test command for assertion
   failures. Report tool errors with another exit code. The worker cannot
   distinguish two causes of exit 1 within one command.
3. Read `input.plan_digest` from the baseline's `run.get` result. Propose a
   reviewed entry in `src/execution_core/test_policy.py`. For example, replace
   the placeholder with the observed digest and use your actual review and ticket.

   ```python
   REVIEWED = {
       ("acme/sample", "observe-latency", "<plan digest>"): {
           "policy": "quarantined",
           "review": "acme/sample#10",
           "ticket": "CI-123",
           "expires": "2027-01-15",
       },
   }
   ```

   Advisory and experimental entries take only policy and review. Reviewers
   must verify the reference and ensure no security, integrity or release gate
   is being moved. The worker validates the reference format offline.
4. Deploy the reviewed worker and matching GitHub App poller together. A PR in
   the tested repository cannot change the installed registry. A different
   plan digest requires new review. Remove the entry to restore required
   behavior for new submissions. Quarantine ends at 00:00 UTC on the stated
   date, including for jobs still running. Finished results keep their decision.

## Interpret results

Only a failed final test step with exit 1 after successful setup qualifies.
The original run, exit code, logs and failure state remain available. An
optional job uses a check while pending to avoid leaving a pending commit
status when the check finishes neutral. Legacy commit-status-only reporting
continues to report failure. Setup errors and cancellations follow their
existing reporting paths.

For observation jobs, `status.view` includes the policy and marks eligible
failures with `non_blocking`. The sample window is the worker's latest 20
runs across all projects. Counts compare completed tests sharing repository,
job, plan digest and image digest. A required observation that both passes
and fails on one tested commit gets `suggest_quarantine`. Investigate the
discrepancy before changing policy. Recommendations never alter gating.
