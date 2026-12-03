# Destination retention for `s3-to-backblaze`

## Context

`aws-lambda/lambda_function_s3-to-backblaze.py` copies every S3 bucket to Backblaze B2 and
never deletes. A key removed (or replaced by a shorter key set) in S3 therefore stays in B2
forever, and the object count - and the bill - only grows.

Nothing that already exists can answer "when did this key disappear?":

- the job checkpoint (`_backup-state/<job_id>.json`) is a per-run resume cursor keyed by a
  freshly generated `job_id`, so no later run ever reads it;
- S3 exposes no deletion time for the current version of a key (with versioning,
  `ListObjectVersions` reports delete markers - one call per 1 000 *versions*, and the
  hardening rule this function installs removes them);
- the destination index (`_dest_index`) only knows what B2 holds right now.

The moment has to be recorded by the function itself. `_process` already compares a source
page against the destination index on every run, so detection is free apart from a timestamp.

## Goal

Opt-in: with `"retention": {"enabled": true, "days": 30}` a B2 copy is deleted once the key
has been absent from the source listing for 30 days. Without the block, behaviour is
byte-for-byte what it is today (no extra S3 object, no delete call, no IAM change).

Safety rules, in order of importance:

1. A key that is still in the source is never deleted - not even by a stale or concurrent
   graveyard, because every candidate gets one source `HeadObject` before the delete.
2. One bad listing run can never delete anything: `MIN_CONFIRMATIONS = 2` distinct days.
3. Above `max_purge` expired copies nothing is deleted; the chain stops with
   `stop_reason: "purge_cap_exceeded"` and `notify_url` fires.
4. A bucket whose last listing saw zero source keys is never purged (an emptied or
   re-created bucket must not delete its own backup).
5. `dry_run: true` reports what would go and deletes nothing.

## Steps

1. **Constants** (`RETENTION_PREFIX`, `RETENTION_VERSION`, `MIN_CONFIRMATIONS`,
   `MAX_PURGE_PER_JOB`, `PURGE_BATCH`, `RETENTION_KEYS`) and a
   `_parse_retention()` next to `_parse_hardening()`. Deviations from `_parse_hardening`,
   both deliberate and documented in the code: `enabled` defaults to **false** (a
   destructive switch must not be armed by `"retention": {}`), and `days` / `max_purge`
   reject booleans (`True` would silently become `1`).

2. **Graveyard** - one JSON per source bucket under `_backup-state/retention/<bucket>.json`:

   ```json
   {"version": 1, "source_bucket": "b1", "dest_bucket": "my-backup",
    "dest_prefix": "aws/", "source_keys": 18723, "updated_at": "...",
    "entries": {"aws/b1/logs/app.log": {"first_missing": "2026-11-20",
                                        "date_runs": 3, "size": 1048576}}}
   ```

   Entries are keyed by the **full destination key**: prepending a constant prefix preserves
   ordering, so the merge join needs no second list, and the stored key is exactly what
   `delete_objects` consumes (a source-relative key would silently delete a non-existent
   key and report success). A file written for another `dest_bucket` / `dest_prefix` /
   `version` is left untouched and the bucket is reported as `layout_changed`.

3. **Detection in `_process`** - the index is stored as `(index, list(index))` and built once
   per bucket per invocation. Per page, a cursor (`positions[bucket]`, re-derived on resume
   from `current["last_key"]` with `bisect_right`) walks the destination keys in lockstep
   with the source page: destination keys before the source key are tombstoned, a matching
   key is un-tombstoned. The tail after the last source key is tombstoned when the bucket's
   listing completes. No usable index (denied, above `MAX_INDEX_KEYS`, unfinished) means no
   diff at all - `skipped: no_destination_index`.

   The graveyard is rewritten in the same step as the checkpoint, whenever a page changed
   something (not every N pages): `last_key` advances past pages that S3 has not seen yet,
   so a resumed invocation would silently skip their tombstones. If the graveyard PUT fails,
   `last_key` is rolled back and the next invocation redoes that page instead.

4. **Purge** - `_purge_step()`, resumable between `_process` returning `"done"` and
   `state["done"] = True`, with a plan phase so that "above the cap, delete nothing" is
   enforceable: count expired entries per bucket first (abort counting once the total
   exceeds `max_purge`), then delete `PURGE_BATCH` keys per `DeleteObjects` call with a
   per-key `delete_object` fallback (B2's S3 API does not document multi-object delete),
   deadline checked per key, entry removed only once the delete is acknowledged. A
   `max_purge` / `days` / `dry_run` change between invocations invalidates the plan, so
   raising the cap and re-invoking the same `job_id` recovers from a cap stall.

5. **Report** - `_result()` gains a `retention` block when enabled
   (`days`, `dry_run`, `max_purge`, `capped`, `tracked`, `expired`, `purged`,
   `would_purge`, `resurrected`, `pending`, `skipped`, `errors`). `ok` keeps its meaning
   (`stats.failed == 0`); purge errors never fail a backup.

6. **Docs** - `docs/aws-lambda.md` (parameter row, `#### Retention (optional)` section,
   purge step, `deleteFiles` capability row and its trade-off, return-value example, Notes
   bullet), module docstring, `README.md` feature table.

7. **Not changed** - no IAM change (`ReadSourceObjects` covers the source HEAD,
   `WriteJobCheckpoint` covers the graveyard), no `manifest.json` bump (the shared release
   pipeline is its only writer), `.gitignore` / `.dockerignore` untouched.

8. **Validation** - `python3 -m py_compile` plus a `/tmp` harness with stubbed
   `boto3`/`botocore` and a virtual `_mono()`: block absent (no retention object, no delete
   call), `dest_prefix` set vs empty (no spurious tombstones), key removed then recreated,
   `days: 0` with `MIN_CONFIRMATIONS`, 600 expired with `max_purge: 500` (stalled, nothing
   deleted) and the same job resumed with `max_purge: 1000`, a stale graveyard (source HEAD
   wins), an emptied bucket (`empty_source_bucket`), a bucket above `MAX_INDEX_KEYS`, and a
   budget exhausted mid-purge (hands off, resumes).

## Risks

- **Destructive by design.** Mitigated by explicit `enabled`, `dry_run`, two-day
  confirmations, the plan-phase cap, the empty-bucket guard and the per-key source HEAD.
  Residual risk: a genuinely large upstream deletion is purged with the same tooling once
  the operator raises `max_purge`.
- **Two jobs at once** still race on the shared graveyard (no conditional write); the
  source HEAD is what makes a resurrected entry harmless, and the docs keep advising one
  job at a time.
- **Graveyard write amplification** on the first run (every already-missing key is
  tombstoned at once), one small PUT per listing page that changed something - the same
  order of cost as the checkpoint write that already happens per page.
- **Retention needs a B2 lifecycle rule.** Even a successful purge may only hide a version
  (each re-copy already leaves a hidden one), so `daysFromHidingToDeleting` is what
  reclaims the storage. The function cannot set it (native B2 API only); documented.
- **Not available for the largest buckets**: above `MAX_INDEX_KEYS` the index cannot be
  built and nothing is tombstoned - a safe failure, documented.
- **`today` is per invocation**, so an invocation straddling UTC midnight can increment
  `date_runs` twice within one run. Inflation only; accepted.
