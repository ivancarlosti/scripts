# AWS Lambda Scripts

> Part of the [scripts](../README.md) collection.

Collection of Python Lambda functions for AWS infrastructure management, cost tracking, backup monitoring, and DNS export — designed to be invoked remotely by **n8n** workflows.

---

## ⚙️ Configuration

| Setting | Value |
|---------|-------|
| **Runtime** | Python 3.13+ |
| **Architecture** | arm64 or x86_64 (arm64 is cheaper) |
| **Timeout** | 1 minute for most functions; **15 minutes** for `s3-to-backblaze` (must exceed `max_seconds`, default 720 s) |
| **Permissions** | Attach the corresponding `lambda_policy_*.json` to the function's IAM role |
| **Recursion config** | `RecursiveLoop=Allow` for `s3-to-backblaze` only — see [Recursion config](#recursion-config-required) |

---

## 📋 Lambda Functions

### [`lambda_function_addtag.py`](../aws-lambda/lambda_function_addtag.py)
**Purpose:** Propagates a `Tenant` tag across untagged AWS resources by tracing ownership from EC2 instances.

**Resources processed:**
| Resource | Tenant Source |
|----------|---------------|
| AMIs | Extracts instance ID from AMI name/description, then reads the instance's `Tenant` tag |
| EBS Volumes | Reads `Tenant` from attached EC2 instance or its AMI |
| EBS Snapshots | Reads `Tenant` from the source volume |
| Network Interfaces (ENIs) | Reads `Tenant` from attached EC2 instance |
| Elastic IPs (EIPs) | Reads `Tenant` from associated EC2 instance |
| KMS Keys | Uses the KMS alias name (stripping `alias/` prefix) as the `Tenant` value |
| Route53 Hosted Zones | Uses the zone's description/comment as the `Tenant` value |

**Behavior:** Skips already-tagged resources. Returns a detailed JSON report listing each resource's type, ID, tenant value, and status (`TagAdded`, `AlreadyTagged`, or an error description).

---

### [`lambda_function_backup-alert.py`](../aws-lambda/lambda_function_backup-alert.py)
**Purpose:** Monitors AWS Backup jobs and surfaces failures for alerting.

- Queries for jobs in `FAILED` or `EXPIRED` state within the **last 1 day**.
- Calls `describe_backup_job` on each result to pull extended details.
- Returns a JSON array with: `BackupJobId`, `ResourceArn`, `BackupVaultName`, `Status`, `StatusMessage`, `CompletionDate`, `BackupType`, `BytesTransferred`, `IAMRoleArn`.

---

### [`lambda_function_counting.py`](../aws-lambda/lambda_function_counting.py)
**Purpose:** Counts resources grouped by `Tenant` tag for asset tracking and billing allocation.

- **EC2 instances:** Scans `sa-east-1` and `us-east-1` regions. Groups by `(Tenant, SKU)`. Includes a hardcoded SKU map for `t3a.*` and `t4g.*` instance families. Unidentified instance types appear as `UNIDENTIFIED`.
- **Route53 hosted zones:** Groups by `Tenant` tag (zones without a tag appear as `_NoTag`).
- Returns a report with: `Tenant`, `AWS_product`, `Asset Count`, `SKU`, and `AWS_resources` (comma-separated names).

---

### [`lambda_function_dailyusage.py`](../aws-lambda/lambda_function_dailyusage.py)
**Purpose:** Queries AWS Cost Explorer for **daily** unblended cost breakdown.

- Groups by `Tenant` tag and `USAGE_TYPE` dimension.
- Derives a human-readable service name: `EC2 (Instance)`, `EC2 (EBS Storage)`, `VPC (NAT Gateway)`, `Data Transfer`, `S3`, `Lambda`, `Tax`, or `Other Services`.
- Defaults to **yesterday** if no `start_date`/`end_date` is provided in the event.
- Filters out zero-cost entries. Returns `Date`, `Tenant`, `Service`, `Usage_Detail`, and `Cost_USD`.

---

### [`lambda_function_monthlyusage.py`](../aws-lambda/lambda_function_monthlyusage.py)
**Purpose:** Queries AWS Cost Explorer for **monthly** unblended cost breakdown.

- Groups by `Tenant` tag and `SERVICE` dimension.
- Defaults to the **previous full month** if no date range is provided.
- Untagged resources appear as `_NoTag`.
- Returns `Tenant`, `Service`, and `Cost (USD)`.

---

### [`lambda_function_route53-bind.py`](../aws-lambda/lambda_function_route53-bind.py)
**Purpose:** Exports all Route53 hosted zones in **BIND zone file format**.

- Reads the real SOA and NS records from each hosted zone.
- Appends all other resource records with proper TTL and formatting.
- Uses `@` for the root domain name.
- Returns a JSON array with `domain` and `bind_file` (the full zone file as a string).

---

### [`lambda_function_s3-to-backblaze.py`](../aws-lambda/lambda_function_s3-to-backblaze.py)
**Purpose:** Mirrors every S3 bucket (with optional exclusions) to a **Backblaze B2** bucket through B2's S3-compatible API — as a **chunked, resumable job** with optional versioning/lifecycle hardening and optional **destination retention** (delete a B2 copy N days after the key disappears from S3).

**Why it is chunked:** a full account copy does not fit in Lambda's 15-minute limit, and the n8n AWS Lambda node aborts the `Invoke` request after **300 s** (`RequestResponse` mode, hard-coded axios timeout, not configurable). So the invocation that *starts* a job is a **kickoff**: it writes the checkpoint, re-invokes itself asynchronously (`InvocationType=Event`) and returns `{"status": "running"}` in well under a second — it copies nothing itself. Every chained async invocation then works for a bounded budget (`max_seconds`, default 720 s) and hands the rest to the next one. That is why the caller never sees `ECONNABORTED` at 300 s. See [Calling it from n8n](#calling-it-from-n8n).

#### Recursion config (required)

A function that invokes itself is a **recursive loop** as far as Lambda is concerned. With the
default `RecursiveLoop=Terminate`, AWS rejects the async self-invocation with
`RecursiveInvocationException` after ~16 chained invocations — about 3.2 h of work at
`max_seconds: 720` — and every long backup ends up as a "recursive loop" alert. Allow it, and
let the code bound the chain instead:

```bash
aws lambda put-function-recursion-config \
  --function-name s3-to-backblaze --recursive-loop Allow

# verify
aws lambda get-function-recursion-config --function-name s3-to-backblaze
# {"RecursiveLoop": "Allow"}
```

Equivalent console route: **Lambda → Functions → `s3-to-backblaze` → Configuration → Recursive
loop detection → Edit → Allow recursive loops → Save**. Both routes write the same value through
`PutFunctionRecursionConfig` (`PUT /2024-08-31/functions/<FunctionName>/recursion-config`,
`RecursiveLoop: Allow | Terminate`, default `Terminate`), so use whichever is at hand — the CLI
just leaves a copy-pasteable record. The setting is **per function** (there is no account-wide
switch), so confirm you are editing `s3-to-backblaze` in the region it lives in. Verify with the
`get-function-recursion-config` call above, or with a CloudTrail `PutFunctionRecursionConfig`
event. It applies to future invocations only — an invocation AWS already dropped is not retried —
and the `_backup-state/` checkpoint makes a restarted job cheap.

> **It cannot be set from the n8n node.** `RecursiveLoop` is a function-level (control-plane)
> setting; the AWS Lambda node only calls `Invoke` (data plane), so no payload field can change
> it — unknown payload keys are ignored, and `_function_name` is a local-test seam only. Either
> run the CLI command once, or call
> `PUT https://lambda.<region>.amazonaws.com/2024-08-31/functions/s3-to-backblaze/recursion-config`
> with `{"RecursiveLoop": "Allow"}` over SigV4 — that needs `lambda:PutFunctionRecursionConfig`,
> which [`remotecall_policy_lambda.json`](../aws-lambda/remotecall_policy_lambda.json) does not
> grant on purpose (the n8n user should not be able to reconfigure functions).

| Guardrail | Effect |
|-----------|--------|
| `MAX_INVOCATIONS = 40` (code) | the job stops as `stalled` / `stop_reason: max_invocations` after 40 invocations — ≈8 h at the default budget |
| `RecursiveInvocationException` (code) | if the config is ever set back to `Terminate`, the job stops as `stalled` / `recursive_loop_blocked` instead of failing, and the log line carries the command that fixes it |
| `no_progress` (code) | an invocation that neither copies nor skips anything ends the chain |
| `MAX_PURGE_PER_JOB = 500` (code) | retention: more expired copies than this means **nothing** is deleted; the job stops as `stalled` / `stop_reason: purge_cap_exceeded` |
| `MAX_REQUEUES = 3` (code) | an object that cannot be transferred inside one invocation budget is handed to the next invocation twice more, then recorded as a failure (and **aborted**, never left as orphaned parts) so the job can still finish |
| `notify_url` | every stopped job is POSTed the `stalled` result, so a truncated backup is never silent |
| resume | an external re-invocation of a stopped job resets the chain counter (`resumed_at`), so the cap is not permanent for that `job_id` |

> **⚠️ `Allow` removes an AWS safety net.** It is acceptable here only because the chain is
> capped in code. Never set it on a function whose recursion is bounded by nothing.
>
> With `Allow` in place, `RecursiveInvocationsDropped` stops being emitted: alarm on `Errors`
> and on the `job ... stopped:` log line instead of on that metric.

#### Calling it from n8n

The AWS Lambda node (`n8n-nodes-base.awsLambda`) defaults to **Invocation Type = `RequestResponse`**
and waits for the function to return; its HTTP client gives up after **300 000 ms** whatever the
function timeout is. That is exactly the `ECONNABORTED` / `timeout of 300000ms exceeded` error this
function used to produce: an invocation used to spend its whole 720 s budget before answering.

With the kickoff behaviour, `RequestResponse` is safe again — the answer arrives in milliseconds:

| Setting | Value | Why |
|---------|-------|-----|
| **Invocation Type** | `RequestResponse` (default) | the kickoff returns immediately; you also get the `job_id` and the checkpoint location back |
| **Invocation Type** (alternative) | `Event` ("Continue Workflow") | fire-and-forget; the node returns `Accepted` with no body, so use `notify_url` to learn the outcome |
| **Retry On Fail** | **disable**, or set *Max Tries* to 1 and add an explicit `Wait` + re-invoke | each retry without a stable `job_id` starts **another** job: two chains then copy the same account concurrently |
| **Job ID** (custom payload) | `{{ $now.toFormat('yyyyMMdd') }}-daily` | makes the run idempotent — a retry of the same execution resumes the existing job instead of starting a new one |
| **Timeout** (node) | leave at the 300 s default | the function answers long before that |

`job_id` is validated (`A-Z a-z 0-9 . _ -`, max 80 chars) because it becomes part of the checkpoint
key `s3://<state_bucket>/_backup-state/<job_id>.json`. Send the **same** `job_id` on every retry of
the same run: the second call finds the checkpoint, sees `done: true` and only re-reports the result
(`"status": "completed"`), re-uploading nothing.

Two payload flags control the synchronous path, mainly for tests and tiny accounts:

| Key | Default | Effect |
|-----|---------|--------|
| `sync_start` | `false` | `true` copies inside the caller's own invocation (bounded by `sync_seconds`) instead of handing off — the first call answers with the final result |
| `sync_seconds` | `240` | Cap for `sync_start`; keep it comfortably below the caller's 300 s timeout |

#### Event payload

| Key | Required | Description |
|-----|----------|-------------|
| `backblaze_key_id` | ✅ | B2 application key ID |
| `backblaze_key` | ✅ | B2 application key secret |
| `backblaze_endpoint` | ✅ | S3-compatible endpoint, e.g. `s3.us-west-004.backblazeb2.com` (the B2 region is derived from it) |
| `dest_bucket` | ✅ | Destination B2 bucket name |
| `state_bucket` | ✅ | S3 bucket **in the same account** holding the job checkpoints |
| `exclude_buckets` | — | S3 bucket names to skip (the `state_bucket` is always skipped) |
| `dest_prefix` | — | Optional key prefix on the destination |
| `max_seconds` | — | Time budget per **chained** invocation, default `720` (12 min); the function timeout must exceed it |
| `verify` | — | `size` (default) skips when the size matches; `etag` also compares the MD5 when both sides expose a single-part ETag, so a same-size rewrite is copied again |
| `sync_start` | — | `true` copies **inside the caller's invocation**, capped by `sync_seconds` — see [Calling it from n8n](#calling-it-from-n8n) |
| `sync_seconds` | — | Cap for `sync_start`, default `240` (must stay below the caller's 300 s timeout) |
| `notify_url` | — | Optional webhook (n8n) POSTed with the final result |
| `job_id` | — | Optional **stable** id, e.g. `20261202-daily`; generated by the function when omitted and kept when supplied, so a retried execution resumes the same job. Sending the `job_id` of a finished job only re-reports it |
| `hardening` | — | Optional bucket settings reconciliation — see below |
| `retention` | — | Optional destination cleanup: delete a B2 copy `days` after the key disappears from S3 — see [Retention](#retention-optional) |

```json
{
  "backblaze_key_id": "0033...",
  "backblaze_key": "...",
  "backblaze_endpoint": "s3.us-west-004.backblazeb2.com",
  "dest_bucket": "my-backup",
  "state_bucket": "my-backup-state",
  "exclude_buckets": ["temp-bucket"],
  "dest_prefix": "aws/",
  "max_seconds": 720,
  "verify": "size",
  "job_id": "20261202-daily",
  "notify_url": "https://n8n.example.com/webhook/backup-done",
  "hardening": {
    "enabled": true,
    "dry_run": false,
    "versioning": true,
    "lifecycle": true
  },
  "retention": {
    "enabled": true,
    "days": 30,
    "dry_run": false,
    "max_purge": 500
  }
}
```

#### Backblaze application key

The destination is reached through B2's **S3-compatible API**, so the application key needs these B2
*capabilities* (they are **not** IAM permissions, and no AWS policy change is involved):

| Capability | Needed for |
|------------|-----------|
| `listFiles` | listing `s3://<dest_bucket>/<dest_prefix><source-bucket>/` to build the index of existing copies (the normal path) |
| `readFiles` | `HeadObject` / `GetObject`, i.e. only the fallback used when the destination holds more than 250 000 keys under that prefix or the listing does not fit in the budget |
| `writeFiles` | `PutObject` and the multipart uploads |
| `deleteFiles` | **retention only** — `DeleteObjects`, or one `DeleteObject` per key when B2 does not implement the multi-object form. Without it every purge is recorded in `retention.errors` and nothing is removed |

> **⚠️ Retention changes the blast radius of the key.** A `deleteFiles` key can destroy the backup
> it is supposed to protect, which was not true before. Scope it to the destination bucket (and
> prefix) and keep it in a **separate, dedicated** application key, so a leaked backup credential
> cannot delete the copies. `DeleteObjects` is tried first and falls back to one `DeleteObject` per
> key, because B2's S3 API does not document the multi-object form.

A key restricted to **several buckets** must also allow at least the prefix being listed
(`dest_prefix` plus every source bucket name); otherwise the destination listing is denied. Sanity
check with the same key from a workstation:

```bash
aws s3 ls --endpoint-url https://s3.us-west-004.backblazeb2.com s3://my-backup/aws/
```

If the listing *is* denied, the function logs `cannot list … on B2` and degrades to one
`HeadObject` per key (slower, same result). If the key cannot read either, every key lands in
`failures_sample` and the job reports `ok: false` instead of stalling silently.

#### What a job does

1. Enumerates all buckets once (skipping `exclude_buckets` and `state_bucket`) and writes the work queue to `s3://<state_bucket>/_backup-state/<job_id>.json`.
2. Runs the optional **hardening** pass before copying anything, so new buckets are protected before the first byte is copied. Hardening and copying share **one** deadline, so the invocation cannot run for `max_seconds` on each of them.
3. Lists each source bucket with `ListObjectsV2` (1 000 keys per page) and copies to `{dest_prefix}{source-bucket}/{key}` — **no timestamp folder**, so the destination layout is stable and re-runs are incremental.
4. Filters each page against the **destination index**: the matching prefix is listed on B2 once per invocation and bucket (`ListObjectsV2`, 1 000 keys per call, capped at 250 000 keys) and every key already present with the same size is dropped from the page and counted as `skipped`. This replaces one `HeadObject` per key, so 100 000 unchanged objects cost ~100 `listFiles` calls instead of 100 000 of them — and B2 bills listing as Class A (cheap) instead of Class B. With `"verify": "etag"` the MD5 is compared too, so a same-size object whose content changed is copied again; multipart ETags (`…-3`) are not comparable across S3/B2 and fall back to the size check. With `retention` enabled the same page is also **diffed** against that index, which is what records the moment a key disappears (see [Retention](#retention-optional)).
5. Copies objects **≥ 32 MB** with a multipart upload fed by 64 MB ranged GETs: memory stays flat and objects above `put_object`'s 5 GB limit are supported. Failed multipart uploads are aborted, never left as orphaned parts.
6. Checkpoints after every listing page and every 50 objects. When the budget runs out — or runs out **inside** a multipart upload, which is then aborted and re-queued — it self-invokes and resumes from the checkpoint (no re-listing, no re-`HEAD` of already-processed keys).
7. Records per-object failures (up to 200; the response keeps the first 5) and **never aborts the whole job** for one bad object — a new job retries them.
8. Stops the chain with `"status": "stalled"` instead of looping forever, and says why in `stop_reason`: `no_progress` (an invocation copied and skipped nothing), `max_invocations` (the 40-invocation cap), `recursive_loop_blocked` (AWS refused the self-invocation) or `purge_cap_exceeded` (retention found more expired copies than `max_purge`).
9. **Retention only:** once every bucket has been listed, deletes the B2 copies whose grace period is over — plan first (count, abort above the cap), then purge. Runs after the diff so the plan always sees the tombstones of the current run.

#### Object metadata

| Key | Value |
|-----|-------|
| `original-bucket` | Source bucket name |
| `original-key` | Source key, **percent-encoded** |
| `original-key-encoding` | Always `percent` |
| `backup-time` | UTC timestamp of the copy |

Object **keys** are UTF-8 and copy as-is, but S3 user metadata is sent as HTTP headers and botocore rejects anything outside US-ASCII. Metadata values are therefore percent-encoded (reversible with `urllib.parse.unquote`) and capped at 700 chars (with a short hash appended when truncated) to stay under S3's 2 KB metadata limit.

#### Hardening (optional)

Reconciles bucket settings idempotently — read, compare, write only if needed, read back to verify. It runs once per job. Omit the block to keep the previous copy-only behaviour.

| Key | Default | Effect |
|-----|---------|--------|
| `enabled` | `true` (when the block is present) | Master switch |
| `dry_run` | `false` | Report intended changes without writing |
| `versioning` | `true` | `PutBucketVersioning Status=Enabled` on every target bucket |
| `lifecycle` | `false` (or `true` / object) | Upserts one lifecycle rule, **merged by ID**; all other rules are preserved verbatim |
| `exclude_buckets` | `[]` | Glob patterns (`fnmatch`) of buckets to leave untouched |
| `include_excluded_buckets` | `false` | `false` reuses the backup scope (backup buckets + `state_bucket`); `true` targets every bucket |

Lifecycle defaults (override any key inside `lifecycle`): `rule_id` `cleanup-old-deleted`, `prefix` `""` (whole bucket), `noncurrent_days` `30`, `abort_mpu_days` `7`, `expired_delete_markers` `true`.

> **⚠️ Side effects:** enabling versioning increases storage cost and cannot be undone without deleting versions first. Buckets with **MFA Delete** enabled fail that bucket only (recorded in `hardening.errors`). Run once with `"dry_run": true` and review `hardening.changes` before applying.

#### Retention (optional)

Deletes a B2 copy `days` after the key disappeared from its source bucket. Omit the block and
nothing is ever deleted (the previous behaviour, byte for byte).

| Key | Default | Effect |
|-----|---------|--------|
| `enabled` | `false` | Master switch. **Must be `true`**: an empty `"retention": {}` does not arm it |
| `days` | `30` | Grace period, counted from the first run that listed the bucket without the key |
| `dry_run` | `false` | Report what would be deleted, delete nothing (never trips the cap) |
| `max_purge` | `500` | Above this many expired copies **nothing** is deleted; raise it for one deliberate purge |

How the disappearing moment is recorded: every run already compares each source page with the
destination index, so the diff is free. A destination key that is not in the page is tombstoned in
`_backup-state/retention/<source-bucket>.json`, one small JSON per bucket (versioned, keyed by the
**full destination key**, `first_missing` + `date_runs` + `size`); a key that comes back is
un-tombstoned. A copy is deleted only when **all** of these hold:

1. it was missing on at least **2 different days** (`MIN_CONFIRMATIONS`) — one truncated, denied or
   empty listing can never delete anything;
2. `days` have passed since the first of those days;
3. one `HeadObject` on the source still says the key is gone — a stale graveyard (two jobs racing on
   the same file: S3 has no conditional write) can therefore never delete a live key;
4. the total stays under `max_purge`, and the bucket's last listing did not see **zero** keys (an
   emptied or re-created bucket must not delete its own backup).

```json
# what would go, today
{"retention": {"enabled": true, "days": 30, "dry_run": true}, "job_id": "20261203-daily", ...}
```

Above the cap the job finishes the copy phase, deletes nothing and reports
`"status": "stalled"`, `stop_reason: purge_cap_exceeded`, `retention.capped: true`. Review
`retention.expired`, then re-invoke the **same** `job_id` with a higher `max_purge` — the plan is
rebuilt from the new policy, no redeploy needed. A bucket in `retention.skipped` was left alone:
`no_destination_index` (over 250 000 keys under that prefix, or the listing was denied — nothing can
be compared), `empty_source_bucket`, `layout_changed` (the file belongs to another
`dest_bucket`/`dest_prefix`; it is never overwritten).

> **⚠️ Retention needs a B2 lifecycle rule to actually free space.** An object deleted through the
> S3 API is *hidden*, not erased, in a bucket with versions (and every re-copy already leaves hidden
> versions behind). Add the lifecycle rule `daysFromHidingToDeleting` on the destination bucket in
> the B2 console — the function cannot create it (that is the native B2 API, not the S3 one). With
> `deleteFiles` the application key can also delete what it protects: scope it to the destination
> bucket and keep it separate.


Every invocation returns quickly — the kickoff in milliseconds, the chained ones when their budget is spent — and the real work continues asynchronously.

- The **first** call of a new job answers `"status": "running"` (it only writes the checkpoint and
  hands off), unless `"sync_start": true` is set. Use `notify_url`, or read the checkpoint
  `s3://<state_bucket>/_backup-state/<job_id>.json`, to learn the outcome.

```json
{
  "status": "running | completed | stalled",
  "ok": true,
  "job_id": "20261121T162400Z-1a2b3c4d",
  "state": "s3://my-backup-state/_backup-state/20261121T162400Z-1a2b3c4d.json",
  "stats": {"copied": 1234, "skipped": 56, "failed": 0, "bytes": 123456789},
  "failures_sample": [],
  "invocations": 3,
  "stop_reason": "max_invocations | recursive_loop_blocked | no_progress | purge_cap_exceeded",
  "retention": {
    "days": 30,
    "dry_run": false,
    "max_purge": 500,
    "capped": false,
    "tracked": 12,
    "expired": 0,
    "purged": 0,
    "would_purge": 0,
    "resurrected": 0,
    "pending": 0,
    "skipped": [{"bucket": "b3", "reason": "no_destination_index"}],
    "errors": [{"bucket": "b1", "key": "aws/b1/x.log", "code": "AccessDenied"}]
  },
  "hardening": {
    "dry_run": false,
    "pending": 0,
    "changes": [{"bucket": "b1", "changes": ["versioning: enabled", "lifecycle: rule created (1 rule(s) in bucket)"]}],
    "unchanged": 12,
    "errors": []
  }
}
```

- `ok: false` means the job finished but some objects still failed upstream of B2 — check `failures_sample` and run a new job to retry them.
- `stop_reason` is present **only** when `status` is `"stalled"`: the checkpoint keeps the queue, so an external re-invocation resumes the same `job_id` where it stopped.
- the `retention` block appears **only** when the block is enabled: `purged` counts real deletions, `would_purge` the dry-run ones, `resurrected` the entries dropped because the key came back, `pending` how many buckets are still to purge (`0` = this part is finished).
- `notify_url` receives this same object when the job completes **or** stops.

#### Function settings

| Setting | Value |
|---------|-------|
| **Timeout** | **15 minutes** — must be greater than `max_seconds` (the code keeps 15 s of headroom) |
| **Memory** | 512 MB recommended (small objects are read fully, multipart buffers 64 MB per part, and the destination index takes ~40 MB at its 250 000-key cap) |
| **IAM policy** | [`lambda_policy_s3-to-backblaze.json`](../aws-lambda/lambda_policy_s3-to-backblaze.json) |

---

## 🔐 IAM Policy Files

Each Lambda function requires its corresponding policy attached to its execution role:

| Policy File | Function | Key Permissions |
|-------------|----------|-----------------|
| [`lambda_policy_addtag.json`](../aws-lambda/lambda_policy_addtag.json) | `addtag` | `ec2:Describe*` + `ec2:CreateTags`, `kms:ListAliases` + `kms:ListResourceTags` + `kms:TagResource`, `route53:ListHostedZones` + `route53:ListTagsForResource` + `route53:ChangeTagsForResource` |
| [`lambda_policy_backup-alert.json`](../aws-lambda/lambda_policy_backup-alert.json) | `backup-alert` | `backup:ListBackupJobs`, `backup:DescribeBackupJob` |
| [`lambda_policy_counting.json`](../aws-lambda/lambda_policy_counting.json) | `counting` | `route53:ListHostedZones` + `route53:ListTagsForResource`, `ec2:DescribeInstances` |
| [`lambda_policy_dailyusage.json`](../aws-lambda/lambda_policy_dailyusage.json) | `dailyusage` | Full Cost Explorer read-only suite (`ce:Get*`) |
| [`lambda_policy_monthlyusage.json`](../aws-lambda/lambda_policy_monthlyusage.json) | `monthlyusage` | Full Cost Explorer read-only suite (`ce:Get*`) |
| [`lambda_policy_route53-bind.json`](../aws-lambda/lambda_policy_route53-bind.json) | `route53-bind` | `route53:ListHostedZones`, `route53:ListResourceRecordSets` |
| [`lambda_policy_s3-to-backblaze.json`](../aws-lambda/lambda_policy_s3-to-backblaze.json) | `s3-to-backblaze` | `s3:ListAllMyBuckets`, `s3:GetBucketLocation`, `s3:ListBucket`, `s3:GetObject`, `s3:GetObjectVersion`; `s3:PutObject` scoped to `arn:aws:s3:::*/_backup-state/*`; `lambda:InvokeFunction` (self-continuation, scoped to `arn:aws:lambda:*:*:function:s3-to-backblaze`); `s3:GetBucketVersioning` + `s3:PutBucketVersioning` and `s3:GetLifecycleConfiguration` + `s3:PutLifecycleConfiguration` for hardening. Retention needs nothing extra: the source `HeadObject` is covered by `s3:GetObject` and the graveyard by `*/_backup-state/*` |

---

## 🔗 Remote Invocation

To invoke Lambda functions from external services (e.g., n8n), create an IAM user and attach the shared policy:

| File | Description |
|------|-------------|
| [`remotecall_policy_lambda.json`](../aws-lambda/remotecall_policy_lambda.json) | Grants `lambda:InvokeFunction` on all functions, plus `lambda:ListFunctions`, `lambda:GetFunction`, `lambda:GetAccountSettings`, and `lambda:ListTags`. |

---

## 📝 Notes

- **AddTag:** Uses KMS alias names (without `alias/` prefix) and Route53 zone descriptions as `Tenant` tag sources.
- **Backup Alert:** Uses a 1-day lookback window to gather failed and expired job alerts.
- **Billing / AddTag:** Both rely on the `Tenant` tag being present on resources for accurate grouping.
- **Counting:** SKU map is hardcoded; unrecognized instance types are labeled `UNIDENTIFIED`.
- **S3 → B2:** The backup role needs `lambda:InvokeFunction` on itself (self-continuation) and the function timeout must exceed `max_seconds`. Writes to the AWS account are limited to `s3:PutObject` under `*/_backup-state/*`; B2 writes are authorised by the B2 application key, not by this policy. `s3:GetObjectVersion` is granted but not used by the current code path (it copies the latest version of each key) — remove it if you prefer a tighter policy. `lambda:InvokeFunction` is scoped to `arn:aws:lambda:*:*:function:s3-to-backblaze` (append `:*` if you ever invoke a qualified version or alias).
- **S3 → B2 recursion:** because the function invokes itself, it must be deployed with `RecursiveLoop=Allow` — otherwise AWS drops the chain after ~16 invocations (≈3.2 h at the default budget) and the account gets a "recursive loop" alert. `MAX_INVOCATIONS = 40` in the code, not the platform, is what bounds the job: see [Recursion config](#recursion-config-required).
- **S3 → B2 from n8n:** the node waits 300 s and then aborts, which is why the first call only kicks the job off and returns `{"status": "running"}`. Keep `RequestResponse` (it now answers in milliseconds), give the workflow a **stable `job_id`** (`{{ $now.toFormat('yyyyMMdd') }}-daily`) and disable *Retry On Fail*: a retry without a stable `job_id` starts a second job, and two chains then enumerate and copy the same account concurrently (the copies are idempotent, the wasted B2 transactions and the duplicate `invocations` are not). See [Calling it from n8n](#calling-it-from-n8n).
- **S3 → B2 credentials:** the B2 keys travel in the event payload of every self-invocation (Lambda keeps the payload of asynchronous invocations while retrying) and are **never** written to the checkpoint. Use a dedicated B2 application key scoped to the destination bucket, rotate it periodically, and inject it from n8n credentials rather than hard-coding it in the workflow.
- **S3 → B2 retention:** opt-in and off by default (`"retention": {"enabled": true}`), it deletes from the **destination** — the only code path in this function that destroys data. Two confirmations on two different days, the grace period, a per-key source `HeadObject`, the `max_purge` cap and the empty-bucket guard are all there so that a broken run cannot wipe a backup; start with `"dry_run": true` and read `retention.would_purge` before arming it. Pair it with a `daysFromHidingToDeleting` lifecycle rule on the B2 bucket, otherwise the deleted versions keep costing storage. Buckets whose destination prefix holds more than 250 000 keys are skipped (`no_destination_index`) because the diff needs the index.

---

<!-- footer -->
---

## 🧑‍💻 Consulting and technical support

- For personal support and queries, please submit a new issue to have it addressed.
- For commercial related questions, please [**contact me**][ivancarlos] for consulting costs.

| 🩷 Project support |
| :---: |
| If you found this project helpful, consider [**buying me a coffee**][buymeacoffee] |
| Thanks for your support, it is much appreciated! |

[ivancarlos]: https://ivancarlos.me
[buymeacoffee]: https://www.buymeacoffee.com/ivancarlos
