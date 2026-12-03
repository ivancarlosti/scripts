# Fix the n8n 300 s timeout on `s3-to-backblaze` and make incremental copies cheap

## Context

The n8n workflow started failing with `ECONNABORTED - timeout of 300000ms exceeded` when it
invoked the `AWS Lambda ICC` node (`s3-to-backblaze`). Three independent facts combine into
that symptom:

1. `n8n-nodes-base.awsLambda` v1 defaults to **Invocation Type = `RequestResponse`** and its
   axios client aborts at **300 000 ms** (`AwsLambda.node.ts`, hard-coded). Nothing in the node
   or the workflow can raise it.
2. The *first* invocation of a job ran the copy loop for the whole `max_seconds` budget
   (default 720 s) and only then answered `{"status": "running"}`. Only the chained async
   invocations returned fast, so a caller that waits can never be answered in time. The docs
   claimed "under a second" for all invocations, which was true only for the chained ones.
3. Because the node timed out, n8n retried it. `job_id` was generated inside the function, so
   every retry created a **new, independent job** that re-enumerated the account from scratch.
   That is the "it copies everything again" behaviour seen in the logs.

While in there, the incremental path itself was expensive: `_dest_exists` did one `HeadObject`
(B2 Class B transaction, one serial round trip) per key per run, so a 100 000-object account
burned ~100 000 transactions every day just to decide there was nothing to copy. The deadline
was also computed twice (hardening got `now + budget`, then copying got a *fresh*
`now + budget`), so an invocation could run for `hardening_time + max_seconds` and be
hard-killed by Lambda in the middle of an object.

## Goal

- The n8n node answers in milliseconds → no `ECONNABORTED`, with or without a node-level retry.
- A retried execution does not start a second copy of the account (idempotent by `job_id`).
- Unchanged objects are detected with **one `listFiles` page per 1 000 keys** instead of one
  `HeadObject` per key, while keeping the per-object `HEAD` as a bounded fallback.
- One deadline per invocation, shared by hardening and copying; a multipart upload that runs
  out of budget is aborted and re-queued instead of overrunning (and instead of leaving orphaned
  parts).
- Optionally detect **same-size content changes** (`"verify": "etag"`), not just size changes.
- Every existing behaviour and guardrail keeps working: `max_invocations`, `no_progress`,
  `recursive_loop_blocked`, `notify_url`, checkpoint resume, metadata encoding, hardening.

## Steps

1. **Kickoff in `lambda_handler`** — when the event creates a *new* job (`fresh`) and
   `sync_start` is false: build the state, set `invocations = 1`, save the checkpoint,
   `_hand_off()` and return `{"status": "running"}`. No B2 traffic, no copying.
2. **`sync_start` / `sync_seconds`** — opt-in synchronous start for tests and tiny accounts:
   `budget = min(max_seconds, sync_seconds or 240)`, comfortably inside the 300 s ceiling.
3. **Honour a caller-supplied `job_id`** — it used to be replaced by a random one whenever the
   checkpoint did not exist yet, which made a deterministic `job_id` useless for retries.
   Keep it (validated: `^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$`, because it becomes an S3 key).
4. **Single deadline** — compute `deadline = _mono() + budget` once and pass it to both
   `_harden_step` and `_process`.
5. **Destination index** — `_dest_index()` lists `{dest_prefix}{bucket}/` on B2 once per
   invocation and bucket (paginated `list_objects_v2`, page size 1 000, capped at
   `MAX_INDEX_KEYS = 250_000`), as `{key: (size, etag)}`. Source pages are filtered against it
   at listing time and the matches increment `skipped`. Above the cap, or if the listing does
   not fit in the budget, the function returns `None` and the old `_dest_exists` HEAD path is
   used.
6. **`verify`** — `"size"` (default) or `"etag"`. ETags are compared only when both sides are a
   plain 32-hex MD5 (`_comparable_etag`); multipart ETags (`…-N`) differ between S3 and B2 and
   fall back to the size check.
7. **Requeue** — `_copy_object` receives the deadline, checks it before each multipart part,
   aborts the upload and returns `"requeued"`. `_process` returns `"requeued"` so the caller
   hands off without tripping the `no_progress` guard, and counts attempts per item
   (`requeues`): after `MAX_REQUEUES = 3` the object is recorded as a failure so the job can
   finish.
8. **Docs** (`docs/aws-lambda.md`): corrected the "under a second" claim, new
   *Calling it from n8n* section (invocation type, deterministic `job_id`, retry guidance,
   `sync_start`), updated *What a job does*, payload table, B2 key capabilities, memory sizing.
9. **Validate** — `python3 -m py_compile`; a throwaway `/tmp` harness with fake S3/B2 clients,
   a stubbed `boto3` and a virtual clock asserting the 16 scenarios below.

## Validation

| Scenario | Expectation |
|----------|-------------|
| kickoff | `running`, one self-invocation, **zero** B2 calls, no budget consumed |
| chained invocation | copies the queued objects, `completed` |
| 1 000 unchanged objects | `skipped = 1000`, **one** destination listing, zero `HEAD`s |
| supplied `job_id` | kept as-is, checkpoint at `_backup-state/20261202-daily.json` |
| retry of a finished job | `completed`, no new `PutObject` |
| `verify: etag` | same-size/different-MD5 object re-copied; identical object skipped; `verify: size` skips both |
| hardening + copy | one shared deadline: copying gets nothing once hardening spent it |
| oversized object | aborted + requeued twice, then `failed = 1` with an explanatory message; job completes |
| `no_progress`, `recursive_loop_blocked`, `max_invocations` | unchanged `stalled` + `stop_reason` |
| invalid `job_id` | `ValueError`, nothing written |
| destination above `MAX_INDEX_KEYS` | falls back to one `HEAD` per key |
| key without `listFiles` | logs the error, falls back to `HEAD`, still copies |
| key without `listFiles` **and** `readFiles` | per-object failures reported, `ok: false`, no silent stall |

## Risks

- **Caller-visible change:** the first call of a new job now returns `running` instead of
  "whatever it managed to finish". A workflow that expected `completed` on the first call must
  set `"sync_start": true` (bounded by `sync_seconds`) or react to `notify_url`. This is
  documented in the *Return value* and *Calling it from n8n* sections.
- **Index memory:** 250 000 keys of `(size, etag)` tuples ≈ 40 MB inside a 512 MB function;
  above the cap the run is slower (HEAD per key) but correct.
- **ETag heuristics:** only single-part MD5s are comparable. A rewritten object that was
  uploaded multipart on either side is still detected by size only — `verify: etag` closes the
  common case, not every case.
- **Requeue vs. huge objects:** an object that cannot be copied inside one budget is retried
  three times and then reported as a failure. It never blocks the rest of the job.
- **`listFiles` capability:** the destination listing needs it (and the key must allow the
  prefix). A denial is logged and the run degrades to one `HEAD` per key instead of dying; if
  `readFiles` is missing too, the failures show up in `failures_sample` with `ok: false`.
  Called out in the docs with an `aws s3 ls` check.
- **No IAM change:** `list_objects_v2` on B2 is authorised by the B2 key, not by the AWS
  policy; `lambda_policy_s3-to-backblaze.json` stays as it is.
- **No manual version bumps:** `manifest.json` is the repository's version marker and the shared
  release pipeline (`semantic-release/stamp-version.mjs`) is its only writer — it audits the tree
  against the newest tag and stamps the next version itself. The `4.20.0` bump from the previous
  plan made that audit fail on every push, so it is reverted in
  `chore(version): sync files with v4.19.1` and the pipeline now picks the version up from the
  commit history (`feat` → minor).
- **Operational follow-up (outside the repo):** `aws lambda get-function-recursion-config
  --function-name s3-to-backblaze` must return `{"RecursiveLoop": "Allow"}` — otherwise the
  kickoff stops immediately as `stalled` / `recursive_loop_blocked`. In n8n keep
  `RequestResponse` (now fast), set a deterministic `job_id` and disable *Retry On Fail*.
