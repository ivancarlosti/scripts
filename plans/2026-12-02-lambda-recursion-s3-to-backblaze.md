# Stop the recursive-loop alert for `s3-to-backblaze` with in-code guardrails

## Context

`aws-lambda/lambda_function_s3-to-backblaze.py` copies every S3 bucket to Backblaze B2 as a
chunked job: each invocation works for `max_seconds` (default 720 s), checkpoints to S3 and
re-invokes itself with `InvocationType=Event` until the work queue is empty. Nothing capped
that chain, so a full-account copy chained invocations indefinitely.

AWS classifies a function that invokes itself as a **recursive loop**. With the default
`RecursiveLoop=Terminate` the platform rejects the async self-invocation with
`RecursiveInvocationException` (`put-function-recursion-config` defaults), emits the
`RecursiveInvocationsDropped` metric and raises an AWS Health notification. At
`max_seconds: 720` the ~16-invocation ceiling is reached after ≈3.2 h of continuous work,
i.e. a large backup can never finish — and every daily n8n run produced the same alert.

The n8n workflow calls the function over the API and must not change: the payload and the
fast-returning `{"status": "running"}` response have to stay as they are.

## Goal

- The alert stops without touching the n8n workflow or the invocation payload.
- The function may chain as long as its own configured budget allows, but the chain is
  **bounded in code** so `Allow` does not trade an AWS guardrail for an unbounded loop.
- A chain that stops early is never silent: `status: "stalled"` plus a `stop_reason`, an
  error log line, and the existing `notify_url` webhook.
- Document the requirement, the guardrails and the CloudWatch consequences, and narrow the
  self-invoke IAM permission from every function in every account to this function.

## Steps

1. **Apply the recursion config** (the actual unblock, no deploy needed). This is a
   control-plane setting on the function, so it cannot be done from the n8n AWS Lambda node
   (which only calls `Invoke`) or through the invocation payload:

   ```bash
   aws lambda put-function-recursion-config \
     --function-name s3-to-backblaze --recursive-loop Allow
   aws lambda get-function-recursion-config --function-name s3-to-backblaze
   ```

   The console path is the same API and therefore equivalent: *Lambda → Functions →
   `s3-to-backblaze` → Configuration → Recursive loop detection → Edit → Allow recursive
   loops → Save* (`PutFunctionRecursionConfig`, `PUT /2024-08-31/.../recursion-config`).

2. **`lambda_function_s3-to-backblaze.py`**
   - `MAX_INVOCATIONS = 40` constant (40 × `max_seconds` ≈ 8 h) with the reasoning inline.
   - `_self_invoke()` now returns a bool: `False` when AWS answers
     `RecursiveInvocationException`, and the error line carries the exact
     `put-function-recursion-config` command that fixes it. Other `ClientError`s still raise.
   - New `_hand_off()` — the single place that chains invocations: checks `MAX_INVOCATIONS`,
     checkpoints, invokes, and turns a refusal into a `stalled` result.
   - New `_stop()` — persists `stop_reason` + `stopped_at`, logs stats and the remaining
     queue, returns `status: "stalled"` and POSTs it to `notify_url`.
   - All three former self-invoke sites (`budget <= 0`, hardening unfinished, work left) go
     through `_hand_off()`; the no-progress branch goes through `_stop("no_progress")`.
   - A job resumed after a stop resets its own invocation counter (`resumed_at`), otherwise
     the cap would be permanent for that `job_id`.
   - Module docstring documents the config requirement, the cap and `stop_reason`.
3. **`lambda_policy_s3-to-backblaze.json`**: `SelfInvokeForContinuation` scoped from
   `arn:aws:lambda:*:*:function:*` to `arn:aws:lambda:*:*:function:s3-to-backblaze`.
4. **`docs/aws-lambda.md`**: new "Recursion config (required)" subsection (CLI, verification,
   "cannot be set from the n8n node" callout, guardrail table, monitoring note), `stop_reason`
   in the return value, updated step 8 of "What a job does", narrowed IAM description in the
   policy table, settings table row.
5. **`manifest.json`**: `4.19.1` → `4.20.0`.
6. **Validate**: `python3 -m py_compile`, plus a stubbed local chain simulation (fake
   `boto3`, fake S3/B2) covering the cap, the refusal, error propagation and the normal
   hand-off.

## Risks

- **The AWS safety net is off.** `Allow` permits unlimited recursion by design; the only
  bounds are `MAX_INVOCATIONS` and the per-invocation budget. If the cap constant is ever
  removed or raised carelessly, a misbehaving job can chain (and bill) for a long time.
- **`RecursiveInvocationsDropped` disappears** from CloudWatch once `Allow` is set — existing
  alarms on that metric become permanently silent. Alarm on `Errors` and on the
  `job ... stopped:` log line instead.
- **Behaviour change for callers:** a stopped job now returns `stop_reason` and (for the
  first time) POSTs `stalled` results to `notify_url`. Consumers that assume `notify_url`
  only ever delivers `completed` must tolerate the new status; a stopped job also looks like
  a failure to any workflow branching on `ok`.
- **Resume semantics:** a stop resets the chain counter on the next external invocation, so a
  workflow retry loop could keep restarting a job that stalls for a real reason (e.g. B2
  throttling). The `stop_reason` and the notification are what make that visible.
- **Hardening scope unchanged:** `PutBucketVersioning` / `PutBucketLifecycleConfiguration` on
  `arn:aws:s3:::*` still lets the copy identity change settings on every bucket in the
  account. Narrowing that (separate role for hardening) is deliberately out of scope here.
- **No AWS CLI on this host**, so step 1 and the post-change alert checks must be run from a
  workstation with credentials.
