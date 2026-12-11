# Off-host log archive

Status: implemented in this tree. Off unless a deployment configures it.
No bucket, token or endpoint is part of this repository.

## Why

A worker keeps every run record and its stored output in its state database,
and folder pruning never removes them. They are lost only when the state
directory is lost, for example when a host is rebuilt. Then a failed check's
log can no longer be opened. The archive keeps a copy of each finished run in
an S3-compatible bucket, so `run.get`, `run.logs` and the dashboard still
answer for it.

## What is copied

When a run reaches a terminal state (`succeeded`, `failed`, `cancelled` or
`lost`), the worker owes an upload. It records that in the same transaction
as the terminal record, so a crash cannot drop it. A background thread
uploads three objects under `<prefix>runs/<run_id>/`:

| Object | Content |
| --- | --- |
| `output.log` | The run's stored output, the same bytes `run.logs` serves. Workflow output is stored after masking, so the copy is masked too. |
| `worker.log` | The worker process's own journal lines between the run's start and finish: `journalctl _PID=<worker pid> --since=@<start> --until=@<finish+1>`, at most 1 MiB. |
| `manifest.json` | The run record, the byte counts, and a note when journal lines are missing (no `journalctl`, no start time, or a failed read). It is written last, so it marks a complete copy. |

The journal window is tied to the run by time and process only. With several
runs at once, one run's window can include lines about another. The worker
prints diagnostics, never secrets.

A later save of a finished run, such as a cleanup confirmed after `lost`,
uploads the copy again. Runs that finished before an archive was configured
are not uploaded.

## Failures

An upload failure never changes the run. The copy stays owed and is retried
after 30 seconds, doubling to at most an hour, and again after a restart.
`worker.describe` reports the archive under `log_archive`:

- `{"state": "unconfigured"}` when no archive is set. Nothing leaves the host.
- `{"state": "configured", ...}` with the endpoint, bucket, region, prefix,
  whether reads use a separate credential, the counts of `pending`, `archived`
  and `retrying` copies, and `last_error`. No credential or key id is shown.

## Reading a copy

`run.get` and `run.logs` look in the archive only for a run id this state
does not hold. `run.logs` pages are byte ranges of `output.log`, with the
same cursor shape as local logs. If the archive cannot be read, the error
stays `RUN_NOT_FOUND` and its message says why, for example `HTTP 403` for a
write-only token.

The dashboard opens a run by id:

```sh
python -m execution_core --state "$STATE" dashboard --run "$RUN_ID"
```

A GitHub check run's `external_id` is the run id.

## Configuration

```sh
python -m execution_core --state "$STATE" worker --repository "$REPO" \
  --log-archive-endpoint https://<account>.r2.cloudflarestorage.com \
  --log-archive-bucket <bucket> \
  --log-archive-prefix <host-or-repo>/ \
  --log-archive-credentials /etc/rookrunner/archive-write.json \
  --log-archive-read-credentials /etc/rookrunner/archive-read.json
```

- The endpoint is the service's https origin without a path. Plain http is
  accepted only on loopback, for tests. Requests use path-style addresses
  and Signature Version 4.
- `--log-archive-region` defaults to `auto`, which R2 expects. Use the
  bucket's region for S3.
- A credentials file is JSON with exactly `access_key_id` and
  `secret_access_key`. It must be a regular file that group and others
  cannot read.
- Endpoint, bucket and credentials are given together or not at all.

### Credentials

- Uploads need object write only. A write-only token scoped to the one bucket,
  one per worker, is the intended shape.
- Reading a copy back needs object read. Pass it with
  `--log-archive-read-credentials`. Without it, reads use the upload token,
  which works only if that token can also read.

### Retention

The worker deletes nothing in the bucket. Set a lifecycle rule on the bucket
that expires objects after 30 days, or another limit the deployment chooses.
For S3:

```json
{
  "Rules": [
    {
      "ID": "expire-run-copies",
      "Status": "Enabled",
      "Filter": { "Prefix": "" },
      "Expiration": { "Days": 30 }
    }
  ]
}
```

R2 sets the same rule as an object lifecycle rule ("delete objects after 30
days") in the bucket's settings. Scope the rule's prefix to the archive
prefix if the bucket holds other data.

## Verification

`tests/test_log_archive.py` checks the signer against the published S3
Signature Version 4 GET Object example. Real workers run against a local fake
S3 server, which recomputes each request's signature from the wire, allows
the write token only PUT and the read token only GET, and serves byte ranges.
The tests cover:

- a failed run uploaded, its state directory deleted, then read back by a new
  worker through `run.get`, paged `run.logs` and `dashboard --run`;
- the journal window, using a stand-in `journalctl` on PATH;
- no archive configured: nothing uploaded, and the lost run stays lost;
- failing uploads: the run keeps its result and the failure is reported;
- a write-only token: the read-back is refused, and the message says so.

No live bucket was used.
