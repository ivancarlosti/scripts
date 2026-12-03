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
("max_invocations" | "recursive_loop_blocked" | "no_progress" |
"purge_cap_exceeded") and POSTed to notify_url when one is configured, so a
truncated backup never ends silently.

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

  # OPTIONAL: delete B2 copies X days after the key disappears from S3 (omit = never delete)
  "retention": {
    "enabled": true,                    # REQUIRED: default false, this switch deletes data
    "days": 30,                         # grace period, counted from the first run that missed it
    "dry_run": false,                   # true: report what would be deleted, delete nothing
    "max_purge": 500                    # above this many expired copies nothing is deleted
  }
}

Hardening runs once per job (once per day, since n8n starts a new job each run), before
any object is copied, and is a no-op on buckets that already conform. It is idempotent:
every action is read -> compare -> write-if-needed -> read back to verify. A failure on
one bucket is recorded in the report and never aborts the backup.

Retention is the opposite direction: it deletes from the destination, and it is the only
path in this function that destroys data. Every run compares the source page it already
lists with the destination index it already builds, so the moment a key disappears is
recorded for free in a per-bucket "graveyard" next to the checkpoints
(_backup-state/retention/<bucket>.json). A copy is deleted only after the key has been
missing on MIN_CONFIRMATIONS (2) different days and is at least "days" old, and only after
one HeadObject confirms it is still gone from the source - a stale graveyard (two jobs
racing on the same file) can therefore never delete a live key. Above "max_purge" expired
copies nothing is deleted: the chain stops with stop_reason="purge_cap_exceeded" instead of
mass-deleting, and a bucket whose last listing saw zero keys is never purged at all.

Latin characters: object KEYS are UTF-8 and copy fine, but S3 user metadata is
transmitted as HTTP headers and botocore rejects anything outside US-ASCII, so every
metadata value goes through _ascii_metadata() (percent-encoding, reversible).

Return value (fast, synchronous - the time budget is spent in chained async
invocations, so no call ever waits long enough for n8n's 300 s ceiling):
{"status": "running" | "completed" | "stalled", "job_id": "...", "state": "s3://...",
 "ok": bool, "stats": {...}, "failures_sample": [...], "invocations": N,
 # "stalled" only: why the chain ended before the queue was empty
 "stop_reason": "max_invocations" | "recursive_loop_blocked" | "no_progress"
              | "purge_cap_exceeded",
 "hardening": {"dry_run": false, "pending": 0, "unchanged": 12,
               "changes": [{"bucket": "b1", "changes": ["versioning: enabled",
                           "lifecycle: rule created (1 rule(s) in bucket)"]}],
               "errors": [{"bucket": "b2", "code": "InvalidBucketState", "error": "..."}]},
 # "retention" only when the block is enabled (capped=True <=> stalled/purge_cap_exceeded)
 "retention": {"days": 30, "dry_run": false, "max_purge": 500, "capped": false,
               "tracked": 12, "expired": 0, "purged": 0, "would_purge": 0,
               "resurrected": 0, "pending": 0,
               "skipped": [{"bucket": "b3", "reason": "no_destination_index"}],
               "errors": [{"bucket": "b1", "key": "aws/b1/x.log", "code": "AccessDenied"}]}}

Required permissions for the function role:
  s3:ListAllMyBuckets, s3:ListBucket, s3:GetObject on the source buckets,
  s3:PutObject / s3:GetObject on the state bucket,
  lambda:InvokeFunction on itself (scoped to the function ARN, not function:*),
  s3:GetBucketVersioning + s3:PutBucketVersioning      (hardening.versioning)
  s3:GetLifecycleConfiguration + s3:PutLifecycleConfiguration  (hardening.lifecycle)
Retention needs nothing new: the source HEAD is s3:GetObject (already granted) and the
graveyard lives under _backup-state/, covered by the state bucket permissions.

Required capabilities of the Backblaze application key (these are B2 capabilities,
not IAM): listFiles to list the destination prefix, readFiles if the HEAD fallback
runs, writeFiles to upload, deleteFiles for retention (without it every delete is
recorded as an error and nothing is removed). A multi-bucket key must allow at least
the dest_prefix that is being listed, otherwise the listing is denied.

A key with deleteFiles can destroy the backup it protects, which was not true before
retention existed: scope that key to dest_bucket (and dest_prefix) and keep it in a
separate, dedicated application key. DeleteObjects is requested first and degrades to
one DeleteObject per key, because B2's S3 API does not document the former. Deleting a
version frees the data only when B2 is not keeping older versions: set a lifecycle rule
on the destination bucket ("daysFromHidingToDeleting") to reclaim the space, since this
function cannot create one there (native B2 API only).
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
from bisect import bisect_right
from datetime import date, datetime, timezone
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

# Destination retention: the graveyard lives next to the job checkpoints, one file
# per source bucket. It is the only place that knows WHEN a key disappeared, which
# is what makes a grace period possible at all.
RETENTION_PREFIX = f"{STATE_PREFIX}retention/"
RETENTION_VERSION = 1
# An entry must have been missing on this many different days before its copy may
# be deleted: one truncated, denied or empty listing must never remove a backup.
MIN_CONFIRMATIONS = 2
# Per-job cap on deletions. Above it nothing is deleted and the chain stops with
# stop_reason="purge_cap_exceeded": a bootstrap purge of a bucket that was pruned
# before retention existed must be a decision, not a side effect. The operator can
# raise it for one run with "retention": {"max_purge": N} - no redeploy.
MAX_PURGE_PER_JOB = 500
# Keys per multi-object DELETE. B2's S3 API does not document DeleteObjects, so an
# unsupported answer degrades to one DeleteObject per key (idempotent, so a retry
# never fails on an already-deleted key).
PURGE_BATCH = 1000
RETENTION_KEYS = {"enabled", "days", "dry_run", "max_purge"}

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
# Retention: parse the payload block and build its state machine
# --------------------------------------------------------------------------- #
def _parse_retention(raw):
    """Normalise the optional 'retention' block. Absent -> disabled (old behaviour).

    Deliberately unlike _parse_hardening in two ways, because this switch deletes
    data: 'enabled' defaults to False (so an empty "retention": {} cannot arm it)
    and the integers reject booleans (bool is an int, so True would become day 1).
    """
    if not raw:
        return {"enabled": False}
    if raw is True:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("'retention' must be an object (or true)")
    unknown = set(raw) - RETENTION_KEYS
    if unknown:
        logger.warning("ignoring unknown retention keys: %s", sorted(unknown))

    days = raw.get("days", 30)
    if isinstance(days, bool):
        raise ValueError("'retention.days' must be an integer number of days")
    days = int(days)
    if days < 0:
        raise ValueError("'retention.days' must be >= 0")
    max_purge = raw.get("max_purge", MAX_PURGE_PER_JOB)
    if isinstance(max_purge, bool):
        raise ValueError("'retention.max_purge' must be an integer")
    max_purge = int(max_purge)
    if max_purge < 1:
        raise ValueError("'retention.max_purge' must be >= 1")

    cfg = {
        "enabled": raw.get("enabled") is True,
        "days": days,
        "dry_run": bool(raw.get("dry_run", False)),
        "max_purge": max_purge,
    }
    if not cfg["enabled"]:
        logger.info("retention block present but not enabled; no copy will be deleted")
    return cfg


def _new_retention_state(cfg, buckets):
    """Purge state machine: plan (count only) -> purge (delete) -> done."""
    r = cfg["retention"]
    if not r.get("enabled"):
        return {"pending": [], "report": None}
    return {
        "cfg": dict(r),
        "phase": "plan",
        # The policy the plan was built for: changing days/max_purge/dry_run between
        # invocations (a deliberate operator action) invalidates it.
        "plan_cfg": {
            "days": r["days"], "dry_run": r["dry_run"], "max_purge": r["max_purge"],
        },
        "plan_pending": list(buckets),   # graveyards not counted yet
        "planned": {},                   # bucket -> expired count (only when > 0)
        "capped": False,
        "pending": [],                   # buckets to purge, filled by the plan phase
        "report": {
            "dry_run": r["dry_run"],
            "tracked": 0,
            "expired": 0,
            "purged": 0,
            "would_purge": 0,
            "resurrected": 0,
            "skipped": [],
            "errors": [],
        },
    }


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
        # Scope of this job. Retention only ever touches what this job backs up
        # (and a resumed checkpoint from an older version may not have this key).
        "buckets": buckets,
        # Work queue: [{"bucket": name, "token": continuation_token_or_null,
        #               "last_key": last source key of the last listed page}, ...]
        "queue": [{"bucket": b, "token": None} for b in buckets],
        # Keys already listed from the current page but not copied yet, so a
        # resumed invocation never has to re-list (and re-HEAD) them.
        "pending": [],
        "stats": {"copied": 0, "skipped": 0, "failed": 0, "bytes": 0},
        "failures": [],
        "invocations": 0,
        "done": False,
        "hardening": _new_hardening_state(cfg, buckets, all_buckets),
        "retention": _new_retention_state(cfg, buckets),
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

# --------------------------------------------------------------------------- #
# Retention: the graveyard (one file per source bucket, next to the checkpoints)
# --------------------------------------------------------------------------- #
def _retention_key(bucket):
    return f"{RETENTION_PREFIX}{bucket}.json"


def _new_graveyard(bucket, cfg):
    return {
        "version": RETENTION_VERSION,
        "source_bucket": bucket,
        "dest_bucket": cfg["dest_bucket"],
        "dest_prefix": cfg["dest_prefix"],
        # Non-marker keys seen by the last COMPLETED listing of this bucket. 0 means
        # "the bucket looked empty", which never justifies a purge (see _retention_purge).
        "source_keys": None,
        "updated_at": None,
        "entries": {},
    }


def _load_graveyard(s3, cfg, bucket):
    """One bucket's graveyard; None when the file belongs to another layout.

    A file written for a different destination bucket/prefix/version is not an
    error: its keys point at copies this job is not looking at, so it is left
    untouched and the bucket is reported as skipped.
    """
    key = _retention_key(bucket)
    try:
        obj = s3.get_object(Bucket=cfg["state_bucket"], Key=key)
        data = json.loads(obj["Body"].read())
    except ClientError as e:
        if e.response["Error"]["Code"] in ("NoSuchKey", "404", "NotFound"):
            return _new_graveyard(bucket, cfg)
        raise
    if (
        not isinstance(data, dict)
        or data.get("version") != RETENTION_VERSION
        or data.get("dest_bucket") != cfg["dest_bucket"]
        or data.get("dest_prefix") != cfg["dest_prefix"]
        or not isinstance(data.get("entries"), dict)
    ):
        logger.warning("retention: s3://%s/%s was written for another layout; leaving it alone",
                       cfg["state_bucket"], key)
        return None
    return data


def _save_graveyard(s3, cfg, bucket, graveyard):
    graveyard["updated_at"] = _now_iso()
    s3.put_object(
        Bucket=cfg["state_bucket"],
        Key=_retention_key(bucket),
        Body=json.dumps(graveyard, separators=(",", ":")).encode(),
        ContentType="application/json",
    )


def _persist_graveyard(s3, cfg, bucket, graveyard, report):
    """Save one graveyard; a failure is reported, never fatal.

    Losing a save only delays a purge (the key is tombstoned again on the next page
    or run), while aborting the invocation would abort the backup with it.
    """
    try:
        _save_graveyard(s3, cfg, bucket, graveyard)
        return True
    except ClientError as e:
        report["errors"].append({
            "bucket": bucket, "code": e.response.get("Error", {}).get("Code", ""),
        })
        logger.error("retention %s: cannot save the graveyard: %s", bucket, e)
        return False


def _tombstone(graveyard, dest_key, size, today):
    """Record that dest_key was absent from the source listing today.

    date_runs counts *different days*, not runs: a job resumed later on the same day
    must not count as a second confirmation. first_missing is never moved, otherwise
    a key that keeps being missing would never expire. Returns True when the entry
    changed, so the caller can keep the file and the page cursor in step.
    """
    entries = graveyard["entries"]
    entry = entries.get(dest_key)
    if entry is None:
        entries[dest_key] = {
            "first_missing": today, "date_runs": 1, "size": size,
        }
        return True
    changed = False
    if entry.get("first_missing") != today:
        entry["date_runs"] = int(entry.get("date_runs", 1)) + 1
        changed = True
    if entry.get("size") != size:
        entry["size"] = size          # last size seen, reported only
        changed = True
    return changed


def _untombstone(graveyard, dest_key):
    """The key is in the source again: keep the copy and forget the entry."""
    return graveyard["entries"].pop(dest_key, None) is not None


def _skip_once(report, bucket, reason):
    """Note that a bucket was skipped, once: the diff runs on every page."""
    if not any(s.get("bucket") == bucket for s in report["skipped"]):
        report["skipped"].append({"bucket": bucket, "reason": reason})


# --------------------------------------------------------------------------- #
# Retention: detect disappeared keys while the page is already in memory
# --------------------------------------------------------------------------- #
def _diff_page(dest_prefix, keys, index, pos, contents, graveyard, today):
    """Tombstone/un-tombstone one source page against the destination index.

    Both sides are in full destination-key order: 'keys' is list(index) (ascending,
    the order ListObjectsV2 returns) and each source key is prefixed with the SAME
    constant dest_prefix, which preserves ordering. That is deliberate - it needs no
    second sorted list and no per-key re-lookup, and the graveyard ends up storing
    exactly the key a DELETE takes (a source-relative key would delete a key that
    does not exist, which S3 reports as success).

    pos is the cursor into 'keys', carried across pages and, through
    current["last_key"] + bisect_right, across invocations. Returns
    (pos, last non-marker source key of the page, number of entries changed).
    """
    last_src = None
    changed = 0
    for obj in contents:
        key = obj["Key"]
        if key.endswith("/"):          # zero-byte folder marker, never copied
            continue
        last_src = key
        dest_key = f"{dest_prefix}{key}"
        while pos < len(keys) and keys[pos] < dest_key:
            if not keys[pos].endswith("/"):     # ignore destination folder markers
                if _tombstone(graveyard, keys[pos], index[keys[pos]][0], today):
                    changed += 1
            pos += 1
        if pos < len(keys) and keys[pos] == dest_key:
            if _untombstone(graveyard, dest_key):
                changed += 1
            pos += 1
    return pos, last_src, changed


def _diff_tail(keys, index, pos, graveyard, today):
    """Everything after a bucket's last source key is missing from the source too."""
    changed = 0
    while pos < len(keys):
        if not keys[pos].endswith("/"):
            if _tombstone(graveyard, keys[pos], index[keys[pos]][0], today):
                changed += 1
        pos += 1
    return pos, changed


def _graveyard_for(s3, cfg, bucket, graveyards, report):
    """Lazily load (once per invocation) one bucket's graveyard."""
    if bucket not in graveyards:
        try:
            graveyards[bucket] = _load_graveyard(s3, cfg, bucket)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            report["errors"].append({"bucket": bucket, "code": code, "error": str(e)[:300]})
            logger.error("retention %s: cannot read the graveyard: %s (code=%s)",
                         bucket, e, code)
            graveyards[bucket] = None
        if graveyards[bucket] is None:
            _skip_once(report, bucket, "layout_changed")
    return graveyards[bucket]


# --------------------------------------------------------------------------- #
# Retention: delete expired copies from B2
# --------------------------------------------------------------------------- #
def _source_key_of(dest_prefix, bucket, dest_key):
    """Inverse of the copy key layout; None when the entry does not match it."""
    head = f"{dest_prefix}{bucket}/"
    if not dest_key.startswith(head) or len(dest_key) == len(head):
        return None
    return dest_key[len(head):]


def _source_alive(s3, bucket, key):
    """True when the key is still in the source bucket (one HEAD).

    Only a 404 counts as gone: a 403 or a network error keeps the copy, so every
    failure of this feature leans towards "did not delete".
    """
    try:
        s3.head_object(Bucket=bucket, Key=key)
        return True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return False
        if e.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
            return False
        raise


def _delete_one_by_one(b2, dest_bucket, chunk):
    """One DeleteObject per key; (deleted, errors). A 404 is already deleted."""
    deleted, errors = [], []
    for key in chunk:
        try:
            b2.delete_object(Bucket=dest_bucket, Key=key)
            deleted.append(key)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code in ("404", "NoSuchKey", "NotFound"):
                deleted.append(key)
                continue
            errors.append({"key": key, "code": code, "error": str(e)[:200]})
    return deleted, errors


def _delete_chunk(b2, dest_bucket, chunk):
    """Delete up to PURGE_BATCH keys; returns (deleted keys, errors).

    DeleteObjects first, then one DeleteObject per key when B2 answers that it does
    not implement the multi-object form: its S3-compatible API is partial and the
    operation is not documented, so both paths have to work. With Quiet only
    failures come back, hence "everything that is not in Errors is deleted".
    """
    try:
        resp = b2.delete_objects(
            Bucket=dest_bucket,
            Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": True},
        )
    except (ClientError, NotImplementedError) as e:
        code = ""
        if isinstance(e, ClientError):
            code = e.response.get("Error", {}).get("Code", "")
        logger.warning(
            "multi-object delete not available on %s (%s); deleting one key at a time",
            dest_bucket, code or type(e).__name__,
        )
        return _delete_one_by_one(b2, dest_bucket, chunk)
    failures = resp.get("Errors") or []
    failed = {f.get("Key") for f in failures if f.get("Key")}
    deleted = [k for k in chunk if k not in failed]
    errors = [
        {"key": f.get("Key"), "code": f.get("Code", ""), "error": str(f.get("Message", ""))[:200]}
        for f in failures
    ]
    return deleted, errors


def _expired_keys(graveyard, r, today):
    """Destination keys whose grace period is over, in destination-key order."""
    out = []
    for dest_key, entry in graveyard["entries"].items():
        if int(entry.get("date_runs", 1)) < MIN_CONFIRMATIONS:
            continue
        try:
            missing_since = date.fromisoformat(str(entry.get("first_missing")))
        except (TypeError, ValueError):
            continue          # hand-edited or corrupt entry: never act on it
        if (today - missing_since).days >= r["days"]:
            out.append(dest_key)
    return sorted(out)


def _purge_keys(s3, b2, cfg, bucket, graveyard, keys, r, report, deadline):
    """Delete the copies of *keys*. Returns (purged, changed, complete).

    Every candidate gets one source HEAD first. That is what makes a stale graveyard
    harmless: two chains can race on the same file (no conditional write on S3), so a
    lost update can resurrect an entry for a key that exists - and that key must never
    lose its copy. 'complete' is False only when the budget ran out; the entries stay
    tracked, and the next invocation redoes them (deletes are idempotent).
    """
    purged = changed = 0
    batch = []
    for dest_key in keys:
        if _mono() >= deadline:
            return purged, changed, False
        source_key = _source_key_of(cfg["dest_prefix"], bucket, dest_key)
        if source_key is None:
            # Written for another layout (e.g. dest_prefix changed without moving the
            # copies): dropping the entry is the only safe action.
            graveyard["entries"].pop(dest_key, None)
            changed += 1
            report["errors"].append(
                {"bucket": bucket, "key": dest_key, "code": "BadGraveyardKey"}
            )
            logger.error("retention: %s does not match the key layout of %s; dropping it",
                         dest_key, bucket)
            continue
        try:
            alive = _source_alive(s3, bucket, source_key)
        except ClientError as e:
            report["errors"].append({
                "bucket": bucket, "key": dest_key,
                "code": e.response.get("Error", {}).get("Code", ""),
            })
            logger.error("retention %s: cannot HEAD %s: %s", bucket, source_key, e)
            continue
        if alive:
            graveyard["entries"].pop(dest_key, None)
            changed += 1
            report["resurrected"] += 1
            logger.warning("retention %s: %s is back in the source; keeping the copy",
                           bucket, source_key)
            continue
        batch.append(dest_key)

    if r["dry_run"]:
        for dest_key in batch:
            logger.info("retention (dry-run) %s: would delete %s", bucket, dest_key)
        report["would_purge"] += len(batch)
        return purged, changed, True

    for start in range(0, len(batch), PURGE_BATCH):
        if _mono() >= deadline:
            return purged, changed, False
        deleted, errors = _delete_chunk(b2, cfg["dest_bucket"], batch[start:start + PURGE_BATCH])
        for dest_key in deleted:
            graveyard["entries"].pop(dest_key, None)
            purged += 1
        changed += len(deleted)
        for err in errors:
            err["bucket"] = bucket
            report["errors"].append(err)
            logger.error("retention %s: deleting %s failed: %s",
                         bucket, err.get("key"), err.get("code"))
    return purged, changed, True


def _retention_plan(s3, cfg, state, deadline):
    """Count expired entries before deleting anything. False = plan complete.

    A cap cannot be enforced while draining (bucket 1 would already be gone when
    bucket 2 pushes the total over it), so the count comes first - and the count stops
    as soon as it exceeds the cap, since in that case nothing is deleted anyway.
    """
    rs = state["retention"]
    report, r = rs["report"], rs["cfg"]
    today = datetime.now(timezone.utc).date()
    while rs["plan_pending"]:
        if _mono() >= deadline:
            return "more"
        bucket = rs["plan_pending"][0]
        try:
            graveyard = _load_graveyard(s3, cfg, bucket)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            report["errors"].append({"bucket": bucket, "code": code, "error": str(e)[:300]})
            logger.error("retention %s: cannot read the graveyard: %s (code=%s)",
                         bucket, e, code)
            rs["plan_pending"].pop(0)
            continue
        rs["plan_pending"].pop(0)
        if graveyard is None:
            _skip_once(report, bucket, "layout_changed")
            continue
        expired = _expired_keys(graveyard, r, today)
        report["tracked"] += len(graveyard["entries"])
        report["expired"] += len(expired)
        if expired:
            rs["planned"][bucket] = len(expired)
        if not r["dry_run"] and report["expired"] > r["max_purge"]:
            rs["capped"] = True
            logger.error(
                "retention: at least %d expired cop(ies) exceed max_purge=%d; deleting "
                "nothing (re-run with \"retention\": {\"max_purge\": N} to allow it)",
                report["expired"], r["max_purge"],
            )
            return "capped"
    rs["phase"] = "purge"
    rs["pending"] = list(rs["planned"])
    logger.info(
        "retention: %d tracked key(s), %d expired, %d bucket(s) to purge (dry_run=%s)",
        report["tracked"], report["expired"], len(rs["pending"]), r["dry_run"],
    )
    return False


def _retention_purge(s3, b2, cfg, state, deadline):
    """Delete expired copies, bucket by bucket. "more" = out of budget."""
    rs = state["retention"]
    report, r = rs["report"], rs["cfg"]
    today = datetime.now(timezone.utc).date()
    while rs["pending"]:
        if _mono() >= deadline:
            return "more"
        bucket = rs["pending"][0]
        try:
            graveyard = _load_graveyard(s3, cfg, bucket)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            report["errors"].append({"bucket": bucket, "code": code, "error": str(e)[:300]})
            logger.error("retention %s: cannot read the graveyard: %s (code=%s)",
                         bucket, e, code)
            rs["pending"].pop(0)
            continue
        if graveyard is None:
            _skip_once(report, bucket, "layout_changed")
            rs["pending"].pop(0)
            continue
        if not graveyard["entries"]:
            rs["pending"].pop(0)
            continue
        if graveyard.get("source_keys") == 0:
            # Every tracked key is "missing" because the bucket itself was emptied or
            # re-created: purging here would delete the whole backup. A human decides
            # this one (delete the graveyard file to allow it).
            _skip_once(report, bucket, "empty_source_bucket")
            logger.error(
                "retention %s: the last listing saw 0 source keys but %d cop(ies) are "
                "tracked; refusing to purge (check the bucket, then delete s3://%s/%s)",
                bucket, len(graveyard["entries"]), cfg["state_bucket"],
                _retention_key(bucket),
            )
            rs["pending"].pop(0)
            continue

        keys = _expired_keys(graveyard, r, today)
        purged, changed, complete = _purge_keys(
            s3, b2, cfg, bucket, graveyard, keys, r, report, deadline
        )
        report["purged"] += purged
        if changed and not r["dry_run"]:
            _persist_graveyard(s3, cfg, bucket, graveyard, report)
        if not complete:
            return "more"
        rs["pending"].pop(0)
        logger.info("retention %s: %d expired, %d deleted", bucket, len(keys), purged)
    return False


def _purge_step(s3, b2, cfg, state, deadline):
    """Run the retention state machine.

    False = nothing left, "more" = out of budget (hand off), "capped" = the cap was
    exceeded and nothing was deleted (the caller stops the chain with a stop_reason).
    """
    rs = state.get("retention") or {}
    if not rs.get("report"):
        return False
    if rs.get("phase") == "done":
        return False
    current = cfg["retention"]
    if not current.get("enabled"):
        # Disarmed between invocations: delete nothing, keep the tracking data.
        logger.warning("retention: disabled in this invocation; no copy will be deleted")
        return False
    # The policy of THIS invocation wins over the one stored in the checkpoint: that
    # is what lets an operator raise max_purge (or test with days: 1) and simply
    # invoke the same job_id again.
    r = rs["cfg"]
    r.update({
        "days": current["days"],
        "dry_run": current["dry_run"],
        "max_purge": current["max_purge"],
    })
    want = {"days": r["days"], "dry_run": r["dry_run"], "max_purge": r["max_purge"]}
    if rs.get("plan_cfg") != want:
        # The policy changed between invocations - typically the operator raised
        # max_purge after a cap stall. Count again instead of acting on the old plan.
        logger.info("retention: policy changed since the plan was built; counting again")
        rs["plan_cfg"] = want
        rs["phase"] = "plan"
        rs["plan_pending"] = list(state.get("buckets") or [])
        rs["planned"] = {}
        rs["pending"] = []
        rs["capped"] = False
        rs["report"].update({"tracked": 0, "expired": 0})
    if rs["phase"] == "plan":
        outcome = _retention_plan(s3, cfg, state, deadline)
        if outcome:
            return outcome
    outcome = _retention_purge(s3, b2, cfg, state, deadline)
    if outcome == "more":
        return "more"
    rs["phase"] = "done"
    report = rs["report"]
    logger.info(
        "retention finished: %d tracked, %d expired, %d deleted (%d in dry-run), "
        "%d resurrected, %d error(s), %d bucket(s) skipped",
        report["tracked"], report["expired"], report["purged"], report["would_purge"],
        report["resurrected"], len(report["errors"]), len(report["skipped"]),
    )
    return False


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
    # bucket -> (index, list(index)) or None (=no index). The sorted list is built
    # once per bucket per invocation so the retention diff only moves a cursor.
    indexes = {}
    positions = {}               # bucket -> cursor into list(index)
    graveyards = {}              # bucket -> graveyard dict or None (loaded lazily)
    retention = cfg["retention"]
    diff_buckets = set(state.get("buckets") or []) if retention["enabled"] else set()
    report = (state.get("retention") or {}).get("report")
    today = datetime.now(timezone.utc).date().isoformat()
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
                index = _dest_index(b2, dest_bucket, dest_prefix, deadline)
            except ClientError as e:
                # Typically a key without listFiles, or a prefix outside its scope.
                # Degrade to the per-object HEAD path, which reports the same problem
                # per object instead of killing the invocation silently.
                logger.error(
                    "cannot list %s on B2 (%s); falling back to one HEAD per object",
                    dest_prefix, e.response.get("Error", {}).get("Code"),
                )
                index = None
            # list(index) is ascending (ListObjectsV2 order) and built once, so the
            # retention diff below moves a cursor instead of re-sorting per page.
            indexes[bucket] = (index, list(index)) if index is not None else None
        built = indexes[bucket]
        index = built[0] if built else None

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

        finished = not (resp.get("IsTruncated") and resp.get("NextContinuationToken"))
        if bucket in diff_buckets:
            current["seen"] = int(current.get("seen", 0)) + sum(
                1 for o in contents if not o["Key"].endswith("/")
            )
            if built is None:
                # No index (denied, or above MAX_INDEX_KEYS): nothing can be compared,
                # so nothing is tombstoned - and therefore nothing is purged here.
                _skip_once(report, bucket, "no_destination_index")
            else:
                if positions.get(bucket) is None:
                    # Resumed invocation: rebuild the cursor from the last key the
                    # previous one diffed (persisted in the checkpoint).
                    positions[bucket] = bisect_right(
                        built[1], f"{dest_prefix}{current.get('last_key') or ''}"
                    )
                graveyard = _graveyard_for(s3, cfg, bucket, graveyards, report)
                if graveyard is not None:
                    previous = current.get("last_key")
                    positions[bucket], last_src, changed = _diff_page(
                        dest_prefix, built[1], built[0], positions[bucket],
                        contents, graveyard, today,
                    )
                    if last_src is not None:
                        current["last_key"] = last_src
                    if finished:
                        positions[bucket], tail_changed = _diff_tail(
                            built[1], built[0], positions[bucket], graveyard, today
                        )
                        changed += tail_changed
                        # 0 here means the whole bucket looked empty, which forbids a
                        # purge until a listing sees a key again (see _retention_purge).
                        graveyard["source_keys"] = current["seen"]
                    if changed or finished:
                        # Saved per page, not every N pages: the cursor below is
                        # persisted in the same checkpoint, so a resumed invocation
                        # that starts after last_key must never miss these entries.
                        if not _persist_graveyard(s3, cfg, bucket, graveyard, report):
                            # Not on S3 yet: move the cursor back so the next
                            # invocation redoes this page instead of skipping it.
                            current["last_key"] = previous

        if finished:
            current["token"] = None
            state["queue"].pop(0)      # bucket fully listed
        else:
            current["token"] = resp["NextContinuationToken"]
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
    rs = state.get("retention") or {}
    if rs.get("report"):
        r, report = rs["cfg"], rs["report"]
        out["retention"] = {
            "days": r["days"],
            "dry_run": r["dry_run"],
            "max_purge": r["max_purge"],
            # True <=> the cap was hit: nothing was deleted and the job stalled.
            "capped": bool(rs.get("capped")),
            "tracked": report["tracked"],
            "expired": report["expired"],
            "purged": report["purged"],
            # dry-run only: what would have been deleted.
            "would_purge": report["would_purge"],
            # Entries dropped because the key reappeared before its grace period ended.
            "resurrected": report["resurrected"],
            # Buckets still to purge (0 = this part of the job is finished).
            "pending": len(rs.get("pending") or []) + len(rs.get("plan_pending") or []),
            "skipped": report["skipped"],
            "errors": report["errors"],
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
        "retention": _parse_retention(event.get("retention")),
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

    # Retention enabled after this job was created (or a checkpoint written by an
    # older version): give it a state machine, scoped to the buckets this job knows.
    if cfg["retention"]["enabled"] and not (state.get("retention") or {}).get("report"):
        scope = state.get("buckets") or [b["bucket"] for b in state.get("queue") or []]
        state["buckets"] = scope
        state["retention"] = _new_retention_state(cfg, scope)

    if cfg["retention"]["enabled"]:
        logger.info(
            "job %s: retention: delete copies %d day(s) after the key disappears from "
            "the source (dry_run=%s, max_purge=%d, scope=%d bucket(s))",
            job_id, cfg["retention"]["days"], cfg["retention"]["dry_run"],
            cfg["retention"]["max_purge"], len(state.get("buckets") or []),
        )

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

    # The queue is empty: prune the destination copies whose grace period is over.
    # Only here, after _process has diffed every page of every bucket, so the plan
    # always sees today's tombstones. Resumable and idempotent like the rest.
    purge = _purge_step(s3, b2, cfg, state, deadline)
    if purge == "more":
        return _hand_off(s3, cfg, state, event)
    if purge == "capped":
        return _stop(s3, cfg, state, event, "purge_cap_exceeded")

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
