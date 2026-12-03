"""
S3 -> Backblaze B2 backup, chunked across Lambda invocations.

Why this shape: a single 25-minute invocation does not fit inside Lambda's execution
limit, and n8n's AWS Lambda node aborts the HTTP request after 300 s (hard-coded
axios timeout, not configurable) when it waits for results. So the call that starts
a job is a *kickoff*: it writes the checkpoint, re-invokes itself asynchronously
(InvocationType=Event) and answers in well under a second. Every chained invocation
then works for a bounded time budget (~12 min, max_seconds), persists its progress
to S3 and hands the rest to the next invocation.

Copying is incremental: the destination prefix of each source bucket is listed with
ListObjectsV2 (one call per 1 000 keys) and the result is compared with the source
page, instead of one HeadObject per key. With "verify": "etag" the comparison also
covers content for single-part objects, so a same-size rewrite is copied again.

Recursion detection: AWS classifies a function that invokes itself as a *recursive
loop* and, by default (RecursiveLoop=Terminate), rejects the call after roughly 16
chained invocations with RecursiveInvocationException - which a long backup job
legitimately exceeds. The function must therefore be deployed with:

    aws lambda put-function-recursion-config \
        --function-name s3-to-backblaze --recursive-loop Allow

Turning the AWS guardrail off is only acceptable because the chain is bounded in
code: MAX_INVOCATIONS caps a job at 40 invocations (40 x max_seconds, ~8 h at
720 s). Every stop is reported as status="stalled" with a stop_reason
("max_invocations" | "recursive_loop_blocked" | "no_progress") and POSTed to
notify_url when one is configured, so a truncated backup never ends silently.

Invocation payload (sent by n8n). The call that starts a job copies nothing: it
returns {"status": "running", ...} immediately and the chain does the work, so the
caller never waits for a 720 s budget it cannot outlive. Set "sync_start": true to
work inside the caller's own invocation (bounded by "sync_seconds", useful for
tests and tiny accounts).
{
  "backblaze_key_id": "...",
  "backblaze_key": "...",
  "backblaze_endpoint": "s3.us-west-004.backblazeb2.com",
  "dest_bucket": "my-backup",
  "state_bucket": "my-state-bucket",    # S3 bucket in the same account, holds checkpoints
  "exclude_buckets": ["temp-bucket"],
  "dest_prefix": "",                    # optional key prefix on the destination
  "max_seconds": 720,                   # time budget per chained invocation (default 720)
  "sync_start": false,                  # true: also copy in the caller's invocation
  "sync_seconds": 240,                  # cap for sync_start, must stay under 300 s
  "verify": "size",                     # "size" (default) or "etag" (content-aware)
  "notify_url": "https://n8n.../webhook/backup-done",  # optional: POSTed when finished
  "job_id": "...",                      # optional and stable: makes retries idempotent

  # OPTIONAL: reconcile bucket settings before copying (omit = no change in behaviour)
  "hardening": {
    "enabled": true,                    # default true when the block is present
    "dry_run": false,                   # true: report only, never write
    "versioning": true,                 # PutBucketVersioning Status=Enabled
    "lifecycle": {                      # false to skip; true/{} for the defaults below
      "rule_id": "cleanup-old-deleted", # rules are merged BY ID, other rules untouched
      "prefix": "",                     # "" = entire bucket
      "noncurrent_days": 30,            # delete noncurrent versions 30 days after they age out
      "abort_mpu_days": 7,              # abort incomplete multipart uploads after 7 days
      "expired_delete_markers": true    # remove delete markers with no noncurrent versions
    },
    "exclude_buckets": ["legacy-*"],    # glob patterns, matched with fnmatch
    "include_excluded_buckets": false   # false: reuse the backup "exclude_buckets" list
  }
}

Hardening runs once per job (once per day, since n8n starts a new job each run), before
any object is copied, and is a no-op on buckets that already conform. It is idempotent:
every action is read -> compare -> write-if-needed -> read back to verify. A failure on
one bucket is recorded in the report and never aborts the backup.

Latin characters: object KEYS are UTF-8 and copy fine, but S3 user metadata is
transmitted as HTTP headers and botocore rejects anything outside US-ASCII, so every
metadata value goes through _ascii_metadata() (percent-encoding, reversible).

Return value (fast, synchronous - the time budget is spent in chained async
invocations, so no call ever waits long enough for n8n's 300 s ceiling):
{"status": "running" | "completed" | "stalled", "job_id": "...", "state": "s3://...",
 "ok": bool, "stats": {...}, "failures_sample": [...], "invocations": N,
 # "stalled" only: why the chain ended before the queue was empty
 "stop_reason": "max_invocations" | "recursive_loop_blocked" | "no_progress",
 "hardening": {"dry_run": false, "pending": 0, "unchanged": 12,
               "changes": [{"bucket": "b1", "changes": ["versioning: enabled",
                           "lifecycle: rule created (1 rule(s) in bucket)"]}],
               "errors": [{"bucket": "b2", "code": "InvalidBucketState", "error": "..."}]}}

Required permissions for the function role:
  s3:ListAllMyBuckets, s3:ListBucket, s3:GetObject on the source buckets,
  s3:PutObject / s3:GetObject on the state bucket,
  lambda:InvokeFunction on itself (scoped to the function ARN, not function:*),
  s3:GetBucketVersioning + s3:PutBucketVersioning      (hardening.versioning)
  s3:GetLifecycleConfiguration + s3:PutLifecycleConfiguration  (hardening.lifecycle)

Required capabilities of the Backblaze application key (these are B2 capabilities,
not IAM): listFiles to list the destination prefix, readFiles if the HEAD fallback
runs, writeFiles to upload. A multi-bucket key must allow at least the dest_prefix
that is being listed, otherwise the listing is denied.
"""

import fnmatch
import hashlib
import json
import logging
import os
import re
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

MULTIPART_THRESHOLD = 32 * 1024 * 1024   # above this: multipart fed by ranged GETs
PART_SIZE = 64 * 1024 * 1024             # 64 MB per part
MAX_PUT_SIZE = 5 * 1024 * 1024 * 1024    # put_object refuses objects larger than 5 GB
STATE_PREFIX = "_backup-state/"
MAX_FAILURES = 200                       # cap on the failure list kept in the checkpoint
# Hard cap on the self-invocation chain. AWS's recursion detector trips at ~16
# chained invocations, so the loop config is set to Allow (see the module
# docstring) and this constant is what actually bounds a job: 40 x max_seconds.
MAX_INVOCATIONS = 40
METADATA_VALUE_LIMIT = 700               # keeps total user metadata under S3's 2 KB cap
# n8n aborts the Invoke request at 300 s whatever the function does, so a caller
# that asks to do work synchronously ("sync_start") gets a budget that cannot
# outlive that timeout. The default kickoff path spends no budget at all.
SYNC_BUDGET = 240
# Upper bound for the destination index of one bucket (~40 MB at this size, values
# are (size, etag) tuples). Bigger buckets fall back to one HeadObject per key
# instead of risking an out-of-memory invocation.
MAX_INDEX_KEYS = 250_000
# An object that cannot be transferred inside one invocation budget is retried by
# later invocations; after this many attempts it is recorded as a failure so the
# job can still finish instead of chasing one object for 40 invocations.
MAX_REQUEUES = 3
# Job ids end up in S3 keys (and in the self-invocation payload), so a caller
# supplied one is validated instead of trusted.
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")

# Defaults for the lifecycle rule; identical to the console rule in the screenshot.
HARDEN_RULE_DEFAULTS = {
    "rule_id": "cleanup-old-deleted",
    "prefix": "",
    "noncurrent_days": 30,
    "abort_mpu_days": 7,
    "expired_delete_markers": True,
}
HARDEN_KEYS = {
    "enabled",
    "dry_run",
    "versioning",
    "lifecycle",
    "exclude_buckets",
    "include_excluded_buckets",
}

_BOTO_CFG = Config(
    retries={"max_attempts": 5, "mode": "standard"},
    connect_timeout=10,
    read_timeout=60,
    max_pool_connections=4,
)


def _mono():
    """Monotonic clock, isolated so tests can substitute a virtual clock."""
    return time.monotonic()


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _b2_region(endpoint):
    # s3.us-west-004.backblazeb2.com -> us-west-004
    parts = endpoint.split(".")
    if len(parts) >= 3 and parts[1]:
        return parts[1]
    return "us-west-004"


def _clients(event):
    """Source S3 client (default endpoint) and B2 client (S3-compatible endpoint)."""
    s3 = boto3.client("s3", config=_BOTO_CFG)
    b2 = boto3.client(
        "s3",
        endpoint_url=f"https://{event['backblaze_endpoint']}",
        aws_access_key_id=event["backblaze_key_id"],
        aws_secret_access_key=event["backblaze_key"],
        region_name=_b2_region(event["backblaze_endpoint"]),
        config=_BOTO_CFG,
    )
    return s3, b2


def _state_key(job_id):
    return f"{STATE_PREFIX}{job_id}.json"


def _load_state(s3, state_bucket, job_id):
    """Read the checkpoint; None when this job has never run."""
    try:
        obj = s3.get_object(Bucket=state_bucket, Key=_state_key(job_id))
        return json.loads(obj["Body"].read())
    except ClientError as e:
        if e.response["Error"]["Code"] in ("NoSuchKey", "404", "NotFound"):
            return None
        raise


def _save_state(s3, state_bucket, state):
    """Persist the checkpoint. Called after each listing page and every 50 objects."""
    state["updated_at"] = _now_iso()
    s3.put_object(
        Bucket=state_bucket,
        Key=_state_key(state["job_id"]),
        Body=json.dumps(state).encode(),
        ContentType="application/json",
    )


# --------------------------------------------------------------------------- #
# Hardening: parse the payload block
# --------------------------------------------------------------------------- #
def _parse_hardening(raw):
    """Normalise the optional 'hardening' block. Absent -> disabled (old behaviour)."""
    if not raw:
        return {"enabled": False}
    if raw is True:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("'hardening' must be an object (or true)")
    unknown = set(raw) - HARDEN_KEYS
    if unknown:
        logger.warning("ignoring unknown hardening keys: %s", sorted(unknown))

    lifecycle = None
    lc_raw = raw.get("lifecycle", False)
    if lc_raw:
        if lc_raw is True:
            lc_raw = {}
        if not isinstance(lc_raw, dict):
            raise ValueError("'hardening.lifecycle' must be an object, true or false")
        lifecycle = dict(HARDEN_RULE_DEFAULTS)
        lifecycle.update({k: v for k, v in lc_raw.items() if k in HARDEN_RULE_DEFAULTS})
        lifecycle["rule_id"] = str(lifecycle["rule_id"]).strip()
        lifecycle["prefix"] = str(lifecycle["prefix"] or "")
        lifecycle["noncurrent_days"] = int(lifecycle["noncurrent_days"])
        lifecycle["abort_mpu_days"] = int(lifecycle["abort_mpu_days"])
        lifecycle["expired_delete_markers"] = bool(lifecycle["expired_delete_markers"])
        if not lifecycle["rule_id"]:
            raise ValueError("'hardening.lifecycle.rule_id' cannot be empty")
        if lifecycle["noncurrent_days"] < 1:
            raise ValueError("'hardening.lifecycle.noncurrent_days' must be >= 1")
        if lifecycle["abort_mpu_days"] < 1:
            raise ValueError("'hardening.lifecycle.abort_mpu_days' must be >= 1")

    cfg = {
        "enabled": bool(raw.get("enabled", True)),
        "dry_run": bool(raw.get("dry_run", False)),
        "versioning": bool(raw.get("versioning", True)),
        "lifecycle": lifecycle,
        "exclude_buckets": [str(p) for p in (raw.get("exclude_buckets") or [])],
        "include_excluded_buckets": bool(raw.get("include_excluded_buckets", False)),
    }
    if cfg["enabled"] and not (cfg["versioning"] or cfg["lifecycle"]):
        logger.warning("hardening enabled but nothing to enforce; treating it as disabled")
        cfg["enabled"] = False
    return cfg


# --------------------------------------------------------------------------- #
# Hardening: enforce versioning + lifecycle on every bucket
# --------------------------------------------------------------------------- #
def _new_hardening_state(cfg, backup_buckets, all_buckets):
    """Build the one-shot reconciliation queue and its report holder."""
    h = cfg["hardening"]
    report = {
        "started_at": _now_iso(),
        "finished_at": None,
        "dry_run": h.get("dry_run", False),
        "changes": [],
        "unchanged": 0,
        "errors": [],
    }
    if not h.get("enabled"):
        return {"pending": [], "report": None}
    if h.get("include_excluded_buckets"):
        source = list(all_buckets)
    else:
        # Reuse the backup scope: buckets excluded from the backup stay untouched,
        # plus the state bucket (tiny versioned checkpoints, harmless to include).
        source = list(backup_buckets) + [cfg["state_bucket"]]
    patterns = h.get("exclude_buckets", [])
    targets = [
        b
        for b in dict.fromkeys(source)          # dedupe, keep order
        if not any(fnmatch.fnmatch(b, p) for p in patterns)
    ]
    logger.info(
        "hardening: %d bucket(s) queued (dry_run=%s, versioning=%s, lifecycle=%s)",
        len(targets),
        bool(h.get("dry_run")),
        bool(h.get("versioning")),
        bool(h.get("lifecycle")),
    )
    return {"cfg": h, "pending": targets, "report": report}


def _rule_prefix(rule):
    """Effective prefix of a rule, tolerating the legacy top-level Prefix field."""
    flt = rule.get("Filter")
    if isinstance(flt, dict):
        if "And" in flt:
            return json.dumps(flt["And"], sort_keys=True)
        return flt.get("Prefix") or ""
    return rule.get("Prefix") or ""


def _rule_conforms(rule, lc):
    """True when the rule already carries exactly the actions we want.

    Compared field by field, never by JSON equality: S3 returns equivalent rules
    with a different field order and with legacy fields, and a naive comparison
    would rewrite every bucket on every run (destroying the drift signal).
    """
    if rule.get("Status") != "Enabled":
        return False
    if _rule_prefix(rule) != lc["prefix"]:
        return False
    nve = rule.get("NoncurrentVersionExpiration") or {}
    if nve.get("NoncurrentDays") != lc["noncurrent_days"]:
        return False
    # "Retain 0 noncurrent versions" is expressed by omitting NewerNoncurrentVersions
    # (the API only accepts 1..100 there).
    if nve.get("NewerNoncurrentVersions"):
        return False
    aim = rule.get("AbortIncompleteMultipartUpload") or {}
    if aim.get("DaysAfterInitiation") != lc["abort_mpu_days"]:
        return False
    if lc["expired_delete_markers"] and not (rule.get("Expiration") or {}).get(
        "ExpiredObjectDeleteMarker"
    ):
        return False
    return True


def _build_rule(existing, lc):
    """Desired rule. Keys we don't manage (Transitions, ...) are preserved as-is."""
    rule = dict(existing) if existing else {}
    rule["ID"] = lc["rule_id"]
    rule["Status"] = "Enabled"
    rule["Filter"] = {"Prefix": lc["prefix"]}
    rule.pop("Prefix", None)                    # legacy field, cannot coexist with Filter
    rule["NoncurrentVersionExpiration"] = {"NoncurrentDays": lc["noncurrent_days"]}
    rule["AbortIncompleteMultipartUpload"] = {"DaysAfterInitiation": lc["abort_mpu_days"]}
    if lc["expired_delete_markers"]:
        rule["Expiration"] = {"ExpiredObjectDeleteMarker": True}
    elif (rule.get("Expiration") or {}).get("ExpiredObjectDeleteMarker"):
        rule.pop("Expiration")
    return rule


def _read_lifecycle(s3, bucket):
    """(rules, configured) — an unconfigured bucket returns ([], False), not an error."""
    try:
        resp = s3.get_bucket_lifecycle_configuration(Bucket=bucket)
        return resp.get("Rules", []), True
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code in ("NoSuchLifecycleConfiguration", "NoSuchLifecycle", "404", "NotFound"):
            return [], False
        raise


def _ensure_versioning(s3, bucket, dry_run):
    """Idempotent: enable versioning when it is off or suspended."""
    resp = s3.get_bucket_versioning(Bucket=bucket)
    status = resp.get("Status")
    if status == "Enabled":
        return []
    if resp.get("MFADelete") == "Enabled":
        raise RuntimeError(
            "MFA Delete is enabled on this bucket; versioning cannot be changed without MFA"
        )
    change = "versioning: enabled" if not status else f"versioning: {status.lower()} -> enabled"
    if dry_run:
        return [f"{change} (dry-run)"]
    s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
    if s3.get_bucket_versioning(Bucket=bucket).get("Status") != "Enabled":
        raise RuntimeError("put_bucket_versioning did not take effect")
    return [change]


def _ensure_lifecycle(s3, bucket, lc, dry_run):
    """Upsert our rule by ID; every other rule in the bucket is kept verbatim.

    PutBucketLifecycleConfiguration REPLACES the whole configuration, so a blind
    put would delete rules managed by Terraform / other tooling. Hence read-merge-write.
    """
    rules, configured = _read_lifecycle(s3, bucket)
    existing = next((r for r in rules if r.get("ID") == lc["rule_id"]), None)
    if existing is not None and _rule_conforms(existing, lc):
        return []
    if existing is None:
        action = "rule added" if configured else "rule created"
    else:
        action = "rule updated"
    if dry_run:
        return [f"lifecycle: {action} (dry-run)"]
    merged = [r for r in rules if r.get("ID") != lc["rule_id"]] + [_build_rule(existing, lc)]
    s3.put_bucket_lifecycle_configuration(
        Bucket=bucket, LifecycleConfiguration={"Rules": merged}
    )
    after, _ = _read_lifecycle(s3, bucket)
    applied = next((r for r in after if r.get("ID") == lc["rule_id"]), None)
    if applied is None or not _rule_conforms(applied, lc):
        raise RuntimeError("put_bucket_lifecycle_configuration did not take effect")
    return [f"lifecycle: {action} ({len(merged)} rule(s) in bucket)"]


def _harden_bucket(s3, bucket, h):
    changes = []
    if h.get("versioning"):
        changes.extend(_ensure_versioning(s3, bucket, h.get("dry_run", False)))
    if h.get("lifecycle"):
        changes.extend(_ensure_lifecycle(s3, bucket, h["lifecycle"], h.get("dry_run", False)))
    return changes


def _harden_step(s3, state, deadline):
    """Drain the reconciliation queue until the deadline. True = work left."""
    hs = state.get("hardening") or {}
    pending = hs.get("pending") or []
    if not pending:
        return False
    h, report = hs["cfg"], hs["report"]
    while pending:
        if _mono() >= deadline:
            return True
        bucket = pending.pop(0)
        try:
            changes = _harden_bucket(s3, bucket, h)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            report["errors"].append({"bucket": bucket, "code": code, "error": str(e)[:300]})
            logger.error("hardening %s: %s (code=%s)", bucket, e, code)
            continue
        except Exception as e:  # noqa: BLE001 - one bucket must not stop the sweep
            report["errors"].append({"bucket": bucket, "error": str(e)[:300]})
            logger.error("hardening %s failed: %s", bucket, e)
            continue
        if changes:
            report["changes"].append({"bucket": bucket, "changes": changes})
            logger.info("hardening %s: %s", bucket, "; ".join(changes))
        else:
            report["unchanged"] += 1
    report["finished_at"] = _now_iso()
    logger.info(
        "hardening finished: %d changed, %d already compliant, %d error(s)",
        len(report["changes"]),
        report["unchanged"],
        len(report["errors"]),
    )
    return False


def _new_state(job_id, cfg, all_buckets):
    """Build the initial work queue: one entry per source bucket plus a page cursor."""
    buckets = [
        b
        for b in all_buckets
        if b not in cfg["exclude_buckets"] and b != cfg["state_bucket"]
    ]
    logger.info("job %s: %d bucket(s) queued: %s", job_id, len(buckets), ", ".join(buckets))
    return {
        "job_id": job_id,
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "dest_bucket": cfg["dest_bucket"],
        "dest_prefix": cfg["dest_prefix"],
        # Work queue: [{"bucket": name, "token": continuation_token_or_null}, ...]
        "queue": [{"bucket": b, "token": None} for b in buckets],
        # Keys already listed from the current page but not copied yet, so a
        # resumed invocation never has to re-list (and re-HEAD) them.
        "pending": [],
        "stats": {"copied": 0, "skipped": 0, "failed": 0, "bytes": 0},
        "failures": [],
        "invocations": 0,
        "done": False,
        "hardening": _new_hardening_state(cfg, buckets, all_buckets),
    }


def _dest_exists(b2, bucket, key, size):
    """True when the destination already holds an object of the same size.

    Fallback only: used when the destination index cannot be built (a bucket above
    MAX_INDEX_KEYS or a listing that does not fit in the invocation budget).
    """
    try:
        head = b2.head_object(Bucket=bucket, Key=key)
        return head.get("ContentLength") == size
    except ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
            return False
        raise


def _comparable_etag(etag):
    """Lower-cased MD5 when the ETag is a plain single-part digest, else None.

    A multipart ETag ends in "-<parts>" and S3 and B2 compute it differently, so
    those can only be compared by size. Quoted and unquoted forms both occur.
    """
    value = (etag or "").strip().strip('"').lower()
    if len(value) == 32 and all(c in "0123456789abcdef" for c in value):
        return value
    return None


def _should_skip(entry, size, etag, verify):
    """True when the destination copy of this key is already good enough.

    'entry' is (size, etag) from _dest_index, or None when the key is absent.
    "size" (default) skips on equal length; "etag" also compares content when both
    sides expose a single-part MD5, so a same-size rewrite is copied again.
    """
    if entry is None:
        return False
    dest_size, dest_etag = entry
    if dest_size != size:
        return False
    if verify == "etag":
        source_md5, dest_md5 = _comparable_etag(etag), _comparable_etag(dest_etag)
        if source_md5 and dest_md5 and source_md5 != dest_md5:
            return False
    return True


def _dest_index(b2, dest_bucket, dest_prefix, deadline):
    """{key: (size, etag)} for one destination prefix, or None when unusable.

    One ListObjectsV2 per 1 000 keys replaces one HeadObject per key, which is what
    makes a daily incremental run cheap: a 100 000-object bucket costs 100 list
    calls instead of 100 000 HEADs - and the same again for every retried job.
    None means "no index available": the caller falls back to _dest_exists.
    """
    index = {}
    token = None
    while True:
        if _mono() >= deadline:
            logger.warning(
                "destination listing for %s did not fit in the budget; "
                "falling back to one HEAD per object", dest_prefix,
            )
            return None
        kwargs = {"Bucket": dest_bucket, "Prefix": dest_prefix, "MaxKeys": 1000}
        if token:
            kwargs["ContinuationToken"] = token
        resp = b2.list_objects_v2(**kwargs)
        for obj in resp.get("Contents", []):
            if len(index) >= MAX_INDEX_KEYS:
                logger.warning(
                    "destination prefix %s holds more than %d key(s); "
                    "falling back to one HEAD per object", dest_prefix, MAX_INDEX_KEYS,
                )
                return None
            index[obj["Key"]] = (obj.get("Size"), obj.get("ETag"))
        token = resp.get("NextContinuationToken")
        if not resp.get("IsTruncated") or not token:
            return index


def _ascii_metadata(value, limit=METADATA_VALUE_LIMIT):
    """Make a value safe for S3 user metadata.

    S3 object keys are UTF-8, so accented keys are perfectly legal - but user
    metadata is transmitted as HTTP headers and botocore rejects anything outside
    US-ASCII ("Non ascii characters found in S3 metadata"). Percent-encoding keeps
    it reversible (urllib.parse.unquote on the way back) and the length cap keeps
    the whole metadata set under S3's 2 KB limit; when truncating, a short hash is
    appended so two long keys never collide.
    """
    text = str(value)
    encoded = quote(text, safe="/-_. ")
    if len(encoded) > limit:
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
        encoded = f"{encoded[: limit - len(digest) - 1]}~{digest}"
    return encoded or "-"


def _copy_object(s3, b2, src_bucket, key, size, dest_bucket, dest_key, metadata, deadline):
    """Copy one object with bounded memory: "copied" or "requeued".

    Small objects: single get_object + put_object.
    Large objects: multipart upload fed by ranged GETs, so RAM usage stays flat
    and files above put_object's 5 GB limit work too.

    "requeued" means the invocation budget ran out mid-transfer: the multipart
    upload is aborted (no orphaned parts) and the object stays at the head of the
    pending queue for the next invocation. Without that check a single slow object
    could overrun the budget and get the whole invocation killed by Lambda,
    breaking the chain and losing the hand-off.
    """
    if size >= MULTIPART_THRESHOLD:
        mpu = b2.create_multipart_upload(
            Bucket=dest_bucket,
            Key=dest_key,
            Metadata=metadata,
            ContentType="application/octet-stream",
        )
        upload_id = mpu["UploadId"]
        parts, offset, number = [], 0, 1
        try:
            while offset < size:
                if _mono() >= deadline:
                    b2.abort_multipart_upload(
                        Bucket=dest_bucket, Key=dest_key, UploadId=upload_id
                    )
                    logger.info(
                        "budget exhausted while copying %s/%s; requeued for the next invocation",
                        src_bucket, key,
                    )
                    return "requeued"
                end = min(offset + PART_SIZE, size) - 1
                chunk = s3.get_object(
                    Bucket=src_bucket, Key=key, Range=f"bytes={offset}-{end}"
                )["Body"].read()
                resp = b2.upload_part(
                    Bucket=dest_bucket,
                    Key=dest_key,
                    UploadId=upload_id,
                    PartNumber=number,
                    Body=chunk,
                )
                parts.append({"ETag": resp["ETag"], "PartNumber": number})
                offset = end + 1
                number += 1
            b2.complete_multipart_upload(
                Bucket=dest_bucket,
                Key=dest_key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
            )
        except Exception:
            # Never leave orphaned parts consuming storage on the B2 side.
            try:
                b2.abort_multipart_upload(Bucket=dest_bucket, Key=dest_key, UploadId=upload_id)
            except Exception:
                logger.warning("could not abort multipart upload for %s", dest_key)
            raise
        return "copied"

    if size > MAX_PUT_SIZE:
        raise ValueError(f"object of {size} bytes exceeds the put_object limit")

    body = s3.get_object(Bucket=src_bucket, Key=key)["Body"].read()
    b2.put_object(
        Bucket=dest_bucket,
        Key=dest_key,
        Body=body,
        Metadata=metadata,
        ContentType="application/octet-stream",
    )
    return "copied"


def _record_failure(state, bucket, key, err):
    """Track a per-object failure without aborting the whole job."""
    state["stats"]["failed"] += 1
    if len(state["failures"]) < MAX_FAILURES:
        state["failures"].append({"bucket": bucket, "key": key, "error": str(err)[:300]})
    logger.error("failed %s/%s: %s", bucket, key, err)


def _process(s3, b2, state, cfg, deadline):
    """Drain the work queue until the deadline.

    Returns "done" when the queue is empty, "more" when work is left, and
    "requeued" when the budget ran out in the middle of one object - that object is
    still pending, so the caller must hand off without calling it "no progress".
    """
    dest_bucket = state["dest_bucket"]
    prefix = state["dest_prefix"]
    verify = cfg["verify"]
    indexes = {}                 # bucket -> {dest_key: (size, etag)} or None (=no index)
    since_save = 0

    while True:
        if _mono() >= deadline:
            return "more"

        if state["pending"]:
            item = state["pending"][0]
            key, size = item["Key"], item["Size"]
            if key.endswith("/"):      # zero-byte folder marker (old checkpoints only)
                state["pending"].pop(0)
                continue
            dest_key = f"{prefix}{item['bucket']}/{key}"
            metadata = {
                # percent-encoded on purpose: S3 metadata must be US-ASCII
                "original-bucket": _ascii_metadata(item["bucket"]),
                "original-key": _ascii_metadata(key),
                "original-key-encoding": "percent",
                "backup-time": _now_iso(),
            }
            requeued = False
            try:
                requeued = _copy_object(
                    s3, b2, item["bucket"], key, size, dest_bucket, dest_key,
                    metadata, deadline,
                ) == "requeued"
                if not requeued:
                    state["stats"]["copied"] += 1
                    state["stats"]["bytes"] += size
            except Exception as e:  # noqa: BLE001 - one bad object must not stop the job
                _record_failure(state, item["bucket"], key, e)

            if requeued:
                item["requeues"] = int(item.get("requeues", 0)) + 1
                if item["requeues"] >= MAX_REQUEUES:
                    # It will never fit in one budget: report it and move on so the
                    # job can finish instead of chasing one object forever.
                    _record_failure(
                        state, item["bucket"], key,
                        f"object of {size} bytes does not fit in one invocation budget",
                    )
                    state["pending"].pop(0)
                    continue
                return "requeued"

            state["pending"].pop(0)
            since_save += 1
            if since_save >= 50:
                _save_state(s3, cfg["state_bucket"], state)
                since_save = 0
            continue

        if not state["queue"]:
            return "done"              # nothing left to do

        # No pending page: list the next page of the bucket at the head of the queue.
        current = state["queue"][0]
        bucket = current["bucket"]
        kwargs = {"Bucket": bucket, "MaxKeys": 1000}
        if current.get("token"):
            kwargs["ContinuationToken"] = current["token"]
        resp = s3.list_objects_v2(**kwargs)
        contents = resp.get("Contents", [])

        dest_prefix = f"{prefix}{bucket}/"
        if bucket not in indexes:
            # Built once per invocation and bucket: rebuilding it for every page
            # would cost more than the HEADs it replaces.
            try:
                indexes[bucket] = _dest_index(b2, dest_bucket, dest_prefix, deadline)
            except ClientError as e:
                # Typically a key without listFiles, or a prefix outside its scope.
                # Degrade to the per-object HEAD path, which reports the same problem
                # per object instead of killing the invocation silently.
                logger.error(
                    "cannot list %s on B2 (%s); falling back to one HEAD per object",
                    dest_prefix, e.response.get("Error", {}).get("Code"),
                )
                indexes[bucket] = None
        index = indexes[bucket]

        pending, skipped = [], 0
        for obj in contents:
            key = obj["Key"]
            if key.endswith("/"):      # zero-byte folder marker
                continue
            dest_key = f"{dest_prefix}{key}"
            if index is None:
                # No index for this bucket: one HEAD per key, as before.
                try:
                    exists = _dest_exists(b2, dest_bucket, dest_key, obj["Size"])
                except ClientError as e:
                    _record_failure(state, bucket, key, e)
                    continue
                if exists:
                    skipped += 1
                    continue
            elif _should_skip(index.get(dest_key), obj["Size"], obj.get("ETag"), verify):
                skipped += 1
                continue
            pending.append({"bucket": bucket, "Key": key, "Size": obj["Size"]})
        state["pending"] = pending
        state["stats"]["skipped"] += skipped

        if resp.get("IsTruncated") and resp.get("NextContinuationToken"):
            current["token"] = resp["NextContinuationToken"]
        else:
            current["token"] = None
            state["queue"].pop(0)      # bucket fully listed
        _save_state(s3, cfg["state_bucket"], state)
        logger.info(
            "listed %d key(s) from %s: %d to copy, %d already on B2 (buckets left in queue: %d)",
            len(contents), bucket, len(pending), skipped, len(state["queue"]),
        )
        since_save = 0


def _self_invoke(event, job_id):
    """Hand the remaining work to a fresh invocation (async: returns immediately).

    Returns False when AWS refuses the call because the function still terminates
    recursion (PutFunctionRecursionConfig RecursiveLoop=Terminate, the default): the
    request fails with RecursiveInvocationException at ~16 chained invocations. That
    is a configuration problem, not a backup failure, so it is logged together with
    the command that fixes it and the caller gets a "stalled" result instead of an
    error - the checkpoint stays resumable once the config is corrected.
    """
    payload = dict(event)
    payload["job_id"] = job_id
    # "_function_name" is passed through on purpose: it overrides the environment
    # variable below so local tests can chain invocations without AWS.
    function_name = event.get("_function_name") or os.environ["AWS_LAMBDA_FUNCTION_NAME"]
    try:
        boto3.client("lambda").invoke(
            FunctionName=function_name,
            InvocationType="Event",
            Payload=json.dumps(payload).encode(),
        )
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code != "RecursiveInvocationException":
            raise
        logger.error(
            "job %s: AWS refused the self-invocation (%s) - the function still "
            "terminates recursive loops; run: aws lambda "
            "put-function-recursion-config --function-name %s --recursive-loop Allow",
            job_id, code, function_name,
        )
        return False
    logger.info("job %s: self-invoked, remaining work continues asynchronously", job_id)
    return True


def _stop(s3, cfg, state, event, reason):
    """End the chain with work left over, and say why.

    "stalled" keeps the meaning it already had for callers ("not finished, nothing
    more will happen"); stop_reason separates the causes. The result is POSTed to
    notify_url as well, because a stopped backup otherwise looks like a quiet night.
    """
    state["stopped_at"] = _now_iso()
    state["stop_reason"] = reason
    _save_state(s3, cfg["state_bucket"], state)
    logger.error(
        "job %s stopped after %d invocation(s): %s "
        "(copied=%d skipped=%d failed=%d, %d bucket(s) + %d key(s) left)",
        state["job_id"], state["invocations"], reason,
        state["stats"]["copied"], state["stats"]["skipped"], state["stats"]["failed"],
        len(state["queue"]), len(state["pending"]),
    )
    result = _result(state, cfg["state_bucket"], "stalled")
    result["stop_reason"] = reason
    if event.get("notify_url"):
        _notify(event["notify_url"], result)
    return result


def _hand_off(s3, cfg, state, event):
    """Checkpoint, then continue the job in a fresh invocation.

    This is the only place that chains invocations, so both guardrails live here:
      * MAX_INVOCATIONS caps the chain length instead of the AWS detector doing it.
      * A refused invocation ends the job as "stalled" rather than raising, so the
        caller still gets a useful answer and the alert path (notify_url) fires.
    """
    if state["invocations"] >= MAX_INVOCATIONS:
        return _stop(s3, cfg, state, event, "max_invocations")
    _save_state(s3, cfg["state_bucket"], state)
    if not _self_invoke(event, state["job_id"]):
        return _stop(s3, cfg, state, event, "recursive_loop_blocked")
    return _result(state, cfg["state_bucket"], "running")


def _notify(url, body):
    """Best-effort webhook (n8n) notification; never breaks the job."""
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:  # noqa: BLE001
        logger.warning("notification to %s failed: %s", url, e)


def _result(state, state_bucket, status):
    out = {
        "status": status,
        # False means the job finished but some objects are still missing upstream
        # of B2: check "failures_sample" and run again (a new job retries them).
        "ok": state["stats"]["failed"] == 0,
        "job_id": state["job_id"],
        "state": f"s3://{state_bucket}/{_state_key(state['job_id'])}",
        "stats": state["stats"],
        "failures_sample": state["failures"][:5],
        "invocations": state["invocations"],
    }
    hs = state.get("hardening") or {}
    if hs.get("report"):
        report = hs["report"]
        out["hardening"] = {
            "dry_run": report["dry_run"],
            "pending": len(hs.get("pending") or []),
            "finished_at": report["finished_at"],
            "changes": report["changes"],
            "unchanged": report["unchanged"],
            "errors": report["errors"],
        }
    return out


def lambda_handler(event, context):
    """Entry point. Starts a new job, or resumes one when the event carries a job_id."""
    required = (
        "backblaze_key_id",
        "backblaze_key",
        "backblaze_endpoint",
        "dest_bucket",
        "state_bucket",
    )
    missing = [k for k in required if not event.get(k)]
    if missing:
        raise ValueError(f"missing required parameters: {missing}")

    verify = str(event.get("verify", "size")).lower()
    if verify not in ("size", "etag"):
        raise ValueError("'verify' must be 'size' or 'etag'")

    cfg = {
        "state_bucket": event["state_bucket"],
        "dest_bucket": event["dest_bucket"],
        "dest_prefix": event.get("dest_prefix", ""),
        "exclude_buckets": event.get("exclude_buckets", []),
        "max_seconds": int(event.get("max_seconds", 720)),
        "sync_start": bool(event.get("sync_start", False)),
        "sync_seconds": int(event.get("sync_seconds", SYNC_BUDGET)),
        "verify": verify,
        "hardening": _parse_hardening(event.get("hardening")),
    }
    s3, b2 = _clients(event)

    job_id = event.get("job_id")
    if job_id:
        job_id = str(job_id)
        if not JOB_ID_RE.match(job_id):
            raise ValueError(
                "'job_id' must be 1-80 characters of A-Z, a-z, 0-9, dot, dash or underscore"
            )
    state = _load_state(s3, cfg["state_bucket"], job_id) if job_id else None
    fresh = state is None
    if fresh:
        # First invocation of a new job: enumerate buckets once, queue hardening too.
        # A caller-supplied job_id is kept so that a retried n8n execution resumes
        # this job instead of starting a second, concurrent copy of the account.
        job_id = job_id or f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
        all_buckets = [b["Name"] for b in s3.list_buckets()["Buckets"]]
        state = _new_state(job_id, cfg, all_buckets)
        _save_state(s3, cfg["state_bucket"], state)
    elif state.get("done"):
        # n8n retried a job that already finished: report it, upload nothing again.
        return _result(state, cfg["state_bucket"], "completed")

    # A stopped job is only resumed by an explicit external invocation (_stop never
    # self-invokes), so a resume gets a fresh chain budget: without this the
    # MAX_INVOCATIONS cap would be permanent for that job_id.
    if state.get("stop_reason"):
        state["resumed_at"] = _now_iso()
        state.pop("stop_reason", None)
        state["invocations"] = 0

    state["invocations"] += 1

    # Kickoff: the call that starts a job answers immediately. A caller that waits
    # for results (n8n's default) aborts at 300 s, while one chunk of work costs
    # max_seconds (720 by default), so the work goes to an async invocation and this
    # call only writes the checkpoint. "sync_start": true opts out for small jobs.
    if fresh and not cfg["sync_start"]:
        logger.info(
            "job %s: kickoff, %d bucket(s) queued, work continues asynchronously",
            job_id, len(state["queue"]),
        )
        return _hand_off(s3, cfg, state, event)

    # Keep 15 s of headroom for the checkpoint write and the self-invocation call.
    remaining = context.get_remaining_time_in_millis() / 1000.0
    budget = cfg["max_seconds"]
    if cfg["sync_start"]:
        # A synchronous start must finish before the caller's 300 s axios timeout.
        budget = min(budget, cfg["sync_seconds"])
    budget = min(budget, max(0.0, remaining - 15))
    if budget <= 0:
        return _hand_off(s3, cfg, state, event)

    # One deadline for the whole invocation: hardening and copying share it. Two
    # separate deadlines meant hardening could add its own budget on top and the
    # invocation got killed by Lambda in the middle of an object.
    deadline = _mono() + budget

    # Reconciliation comes first: it is cheap and keeps new buckets protected
    # before the first byte is copied. Resumes from the checkpoint if interrupted.
    if _harden_step(s3, state, deadline):
        return _hand_off(s3, cfg, state, event)

    before = dict(state["stats"])
    outcome = _process(s3, b2, state, cfg, deadline)

    if outcome == "requeued":
        # The budget ran out inside one object, which is still pending: that is a
        # budget event, not a stalled job. MAX_REQUEUES / MAX_INVOCATIONS bound it.
        return _hand_off(s3, cfg, state, event)

    if outcome == "more":
        if before == state["stats"] and state["invocations"] > 1:
            # No progress at all: do not chain invocations forever, report instead.
            logger.warning("job %s: no progress in this invocation, stopping the chain", job_id)
            return _stop(s3, cfg, state, event, "no_progress")
        return _hand_off(s3, cfg, state, event)

    # Everything copied (or skipped): close the job.
    state["done"] = True
    _save_state(s3, cfg["state_bucket"], state)
    logger.info(
        "job %s finished: copied=%d skipped=%d failed=%d bytes=%d",
        job_id,
        state["stats"]["copied"],
        state["stats"]["skipped"],
        state["stats"]["failed"],
        state["stats"]["bytes"],
    )
    if event.get("notify_url"):
        _notify(event["notify_url"], _result(state, cfg["state_bucket"], "completed"))
    return _result(state, cfg["state_bucket"], "completed")
