#!/usr/bin/env python3
"""
s3sync.py - Automated Cloud Storage Backup & Sync Utility

Works with AWS S3 and S3-compatible emulators (MinIO, LocalStack).

Bucket layout
  private/...   default for everything; needs credentials or a pre-signed URL
  public/...    objects uploaded with --public; readable by anyone (bucket policy)

Commands
  setup-bucket  Create the bucket and apply the private/public access rules
  upload        Upload one or more files (private by default, --public for public/)
  list          List objects with size, date and access level
  info          Show one object's metadata and tags
  sync          Back up a folder, uploading only new or changed files, and write a report
  download      Download one object, or a whole prefix with --recursive
  presign       Generate a time-limited pre-signed download URL
  verify        Prove the access rules and pre-signed URL expiry work

Run `python s3sync.py <command> -h` for the options of each command.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import mimetypes
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import boto3
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError, ProfileNotFound

try:  # optional: read settings from a .env file next to the script / in the cwd
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

PUBLIC_PREFIX = "public/"
PRIVATE_PREFIX = "private/"
MAX_PRESIGN_SECONDS = 7 * 24 * 3600  # SigV4 limit: 7 days
DEFAULT_EXCLUDES = [".DS_Store", "Thumbs.db", "desktop.ini", "*.tmp", "~$*"]
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules"}
REPORTS_DIR = Path("reports")


class UserError(Exception):
    """An error with a message meant for the person running the tool."""


# --------------------------------------------------------------------------- #
# Configuration and clients
# --------------------------------------------------------------------------- #
class Settings:
    def __init__(self, args: argparse.Namespace):
        if load_dotenv:
            load_dotenv()
        self.bucket = getattr(args, "bucket", None) or os.getenv("S3_BUCKET")
        self.region = (
            getattr(args, "region", None)
            or os.getenv("AWS_REGION")
            or os.getenv("AWS_DEFAULT_REGION")
            or "us-east-1"
        )
        self.endpoint = getattr(args, "endpoint_url", None) or os.getenv("S3_ENDPOINT_URL") or None
        self.profile = getattr(args, "profile", None) or os.getenv("AWS_PROFILE") or None
        self.project = os.getenv("PROJECT_TAG", "codenova-task2")
        if not self.bucket:
            raise UserError("No bucket set. Put S3_BUCKET=<name> in .env or pass --bucket <name>.")
        problem = bucket_name_problem(self.bucket)
        if problem:
            raise UserError(problem)

    @property
    def is_aws(self) -> bool:
        return self.endpoint is None


BUCKET_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789-.")
# Account regional namespace names: <prefix>-<12-digit account id>-<region>-an (S3 feature since March 2026)
_REGION = r"[a-z]{2}(?:-[a-z]+)+-\d+"
ACCOUNT_REGIONAL_RE = re.compile(rf"^(?P<prefix>.+)-(?P<account>\d{{12}})-(?P<region>{_REGION})-an$")
SUFFIX_IN_MIDDLE_RE = re.compile(rf"^(?P<good>.+?-\d{{12}}-{_REGION}-an)-")


def _bucket_issues(name: str) -> list[str]:
    issues = []
    if not 3 <= len(name) <= 63:
        issues.append(f"it is {len(name)} characters long (must be 3-63)")
    bad = sorted(set(c for c in name if c not in BUCKET_CHARS))
    if bad:
        kinds = []
        if any(c.isupper() for c in bad):
            kinds.append("capital letters")
        if "_" in bad:
            kinds.append("underscores")
        if any(c.isspace() for c in bad):
            kinds.append("spaces")
        if any(c in "\"'" for c in bad):
            kinds.append("quote marks")
        shown = " ".join(repr(c) for c in bad)
        issues.append(f"it contains {shown}" + (f" ({', '.join(kinds)} are not allowed)" if kinds else ""))
    if name and not (name[0].isalnum() and name[-1].isalnum()):
        issues.append("it must start and end with a lowercase letter or number")
    if ".." in name:
        issues.append("it has two dots in a row")
    if name.count(".") == 3 and all(p.isdigit() for p in name.split(".")):
        issues.append("it looks like an IP address")
    if SUFFIX_IN_MIDDLE_RE.match(name):
        issues.append("the account regional suffix (-<account-id>-<region>-an) must be at the very end")
    if name.startswith(("xn--", "sthree-", "amzn-s3-demo-")):
        issues.append("it starts with a prefix AWS reserves")
    if name.endswith(("-s3alias", "--ol-s3", ".mrap", "--x-s3", "--table-s3")):
        issues.append("it ends with a suffix AWS reserves")
    return issues


def bucket_name_problem(name: str) -> str | None:
    """Check S3 bucket naming rules locally so the error says exactly what is wrong."""
    issues = _bucket_issues(name)
    if not issues:
        return None
    middle = SUFFIX_IN_MIDDLE_RE.match(name.strip().lower())
    if middle:  # e.g. mybucket-123456789012-us-east-1-an-extra -> mybucket-123456789012-us-east-1-an
        suggestion = middle["good"]
    else:
        suggestion = "".join(c if c in BUCKET_CHARS else "-" for c in name.strip().strip("\"'").lower())
        suggestion = "-".join(p for p in suggestion.split("-") if p)[:63].strip(".-")
    if _bucket_issues(suggestion):
        suggestion = "yourname-codenova-task2-backup"
    return (f"Bucket name {name!r} is not valid: " + "; ".join(issues) + ".\n"
            "Rules: 3-63 characters, only lowercase letters, numbers and hyphens (dots allowed but best avoided).\n"
            f"Fix S3_BUCKET in .env, for example: S3_BUCKET={suggestion}")


def make_session(cfg: Settings) -> boto3.Session:
    try:
        return boto3.Session(profile_name=cfg.profile, region_name=cfg.region)
    except ProfileNotFound:
        raise UserError(
            f"AWS profile '{cfg.profile}' not found. Run `aws configure --profile {cfg.profile}` first."
        )


def make_client(cfg: Settings, unsigned: bool = False):
    """S3 client. unsigned=True builds anonymous requests (used to test public/private access)."""
    config = Config(
        signature_version=UNSIGNED if unsigned else "s3v4",
        # Emulators on localhost need path-style URLs; AWS prefers virtual-hosted style.
        s3={"addressing_style": "path" if cfg.endpoint else "virtual"},
        retries={"max_attempts": 5, "mode": "standard"},
    )
    return make_session(cfg).client("s3", region_name=cfg.region, endpoint_url=cfg.endpoint, config=config)


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def human_size(n: int | float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%d %H:%M:%S UTC")


def ns_to_iso(ns: int) -> str:
    return iso(datetime.fromtimestamp(ns / 1e9, tz=timezone.utc))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def ascii_only(value: str) -> str:
    # S3 user metadata must be ASCII
    return value.encode("ascii", "replace").decode("ascii")


def print_table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [len(h) for h in headers]
    for row in rows:
        widths = [max(w, len(str(c))) for w, c in zip(widths, row)]
    print("  ".join(h.ljust(w) for h, w in zip(headers, widths)).rstrip())
    print("  ".join("-" * w for w in widths))
    for row in rows:
        print("  ".join(str(c).ljust(w) for c, w in zip(row, widths)).rstrip())


def unique_report_path(stem: str, ext: str) -> Path:
    """reports/<stem>.<ext>, adding -2, -3 ... if a report from the same second already exists."""
    REPORTS_DIR.mkdir(exist_ok=True)
    path, n = REPORTS_DIR / f"{stem}.{ext}", 2
    while path.exists():
        path, n = REPORTS_DIR / f"{stem}-{n}.{ext}", n + 1
    return path


def parse_tags(pairs: list[str] | None) -> dict[str, str]:
    tags: dict[str, str] = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise UserError(f"Tag '{pair}' must look like key=value")
        k, v = pair.split("=", 1)
        if not k.strip():
            raise UserError(f"Tag '{pair}' has an empty key")
        tags[k.strip()] = v.strip()
    return tags


def build_key(relative: str, public: bool, prefix: str | None = None) -> str:
    """public/<prefix>/<relative> or private/<prefix>/<relative>, always with forward slashes."""
    relative = relative.replace("\\", "/").lstrip("/")
    prefix = (prefix or "").replace("\\", "/").strip("/")
    base = PUBLIC_PREFIX if public else PRIVATE_PREFIX
    return base + (f"{prefix}/" if prefix else "") + relative


def is_public_key(key: str) -> bool:
    return key.startswith(PUBLIC_PREFIX)


def iter_objects(s3, bucket: str, prefix: str = ""):
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        yield from page.get("Contents", [])


def public_url(cfg: Settings, key: str) -> str:
    """Plain (unsigned) URL of an object - what an anonymous visitor would open."""
    anon = make_client(cfg, unsigned=True)
    return anon.generate_presigned_url("get_object", Params={"Bucket": cfg.bucket, "Key": key})


def http_get(url: str) -> tuple[int, str]:
    """GET a URL with no AWS credentials. Returns (status, S3 error code/message or '')."""
    try:
        with urllib.request.urlopen(url, timeout=20) as resp:
            resp.read()
            return resp.status, ""
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        detail = ""
        for tag in ("Code", "Message"):
            start, end = body.find(f"<{tag}>"), body.find(f"</{tag}>")
            if start != -1 and end != -1:
                detail += body[start + len(tag) + 2 : end] + " "
        return e.code, detail.strip()


# --------------------------------------------------------------------------- #
# Core upload
# --------------------------------------------------------------------------- #
def upload_file(s3, cfg: Settings, path: Path, key: str, extra_tags: dict[str, str], sha: str | None = None) -> int:
    """Upload with metadata (hash + timestamp) and object tags. Returns bytes uploaded."""
    st = path.stat()
    sha = sha or sha256_file(path)
    public = is_public_key(key)
    tags = {"visibility": "public" if public else "private", "project": cfg.project, "uploaded-by": "s3sync"}
    tags.update(extra_tags)
    if len(tags) > 10:
        raise UserError("S3 allows at most 10 tags per object (3 are added automatically).")
    extra = {
        "ContentType": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
        "Metadata": {
            "sha256": sha,
            "mtime-ns": str(st.st_mtime_ns),
            "mtime-utc": ns_to_iso(st.st_mtime_ns),
            "source-host": ascii_only(socket.gethostname()),
        },
        "Tagging": urlencode(tags),
    }
    s3.upload_file(str(path), cfg.bucket, key, ExtraArgs=extra)
    return st.st_size


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_setup_bucket(args, cfg: Settings) -> int:
    s3 = make_client(cfg)
    b = cfg.bucket

    # 1. Create the bucket (idempotent)
    params: dict = {"Bucket": b}
    if cfg.region != "us-east-1":
        params["CreateBucketConfiguration"] = {"LocationConstraint": cfg.region}
    regional = ACCOUNT_REGIONAL_RE.match(b)
    if regional and cfg.is_aws:
        if regional["region"] != cfg.region:
            raise UserError(f"The bucket name ends in the account regional suffix for {regional['region']}, "
                            f"but AWS_REGION is {cfg.region}. Set AWS_REGION={regional['region']} in .env.")
        params["BucketNamespace"] = "account-regional"
        print(f"[i] Name ends in -<account-id>-<region>-an: creating it in your account regional namespace")
    try:
        s3.create_bucket(**params)
        print(f"[+] Created bucket {b} in {cfg.region}")
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code == "BucketAlreadyOwnedByYou":
            print(f"[=] Bucket {b} already exists in your account - reusing it")
        elif code == "BucketAlreadyExists":
            raise UserError(f"The name '{b}' is taken by someone else. Bucket names are global - pick another.")
        else:
            raise

    # 2. Block Public Access: keep ACLs blocked, allow a bucket *policy* to grant public read
    try:
        s3.put_public_access_block(
            Bucket=b,
            PublicAccessBlockConfiguration={
                "BlockPublicAcls": True,
                "IgnorePublicAcls": True,
                "BlockPublicPolicy": False,
                "RestrictPublicBuckets": False,
            },
        )
        print("[+] Block Public Access: ACLs blocked, bucket policy allowed to grant public/* read")
    except ClientError as e:
        if cfg.is_aws:
            raise
        print(f"[!] Emulator does not support Block Public Access ({e.response['Error']['Code']}) - skipped")

    # 3. Default encryption at rest (SSE-S3)
    try:
        s3.put_bucket_encryption(
            Bucket=b,
            ServerSideEncryptionConfiguration={
                "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
            },
        )
        print("[+] Default encryption: SSE-S3 (AES-256)")
    except ClientError as e:
        if cfg.is_aws:
            raise
        print(f"[!] Emulator does not support default encryption ({e.response['Error']['Code']}) - skipped")

    # 4. Optional versioning (lets you restore older copies of a file)
    if args.versioning:
        s3.put_bucket_versioning(Bucket=b, VersioningConfiguration={"Status": "Enabled"})
        print("[+] Versioning enabled")

    # 5. Bucket policy: public read for public/* only; everything else stays private
    statements = [
        {
            "Sid": "PublicReadForPublicPrefixOnly",
            "Effect": "Allow",
            "Principal": {"AWS": ["*"]},
            "Action": ["s3:GetObject"],
            "Resource": [f"arn:aws:s3:::{b}/{PUBLIC_PREFIX}*"],
        }
    ]
    if cfg.is_aws:  # emulators usually run on plain http, so only enforce TLS on real AWS
        statements.append(
            {
                "Sid": "DenyInsecureTransport",
                "Effect": "Deny",
                "Principal": "*",
                "Action": "s3:*",
                "Resource": [f"arn:aws:s3:::{b}", f"arn:aws:s3:::{b}/*"],
                "Condition": {"Bool": {"aws:SecureTransport": "false"}},
            }
        )
    policy = {"Version": "2012-10-17", "Statement": statements}

    for attempt in range(5):  # Block Public Access changes can take a few seconds to apply
        try:
            s3.put_bucket_policy(Bucket=b, Policy=json.dumps(policy))
            break
        except ClientError as e:
            if e.response["Error"]["Code"] == "AccessDenied" and attempt < 4:
                time.sleep(3)
                continue
            if e.response["Error"]["Code"] == "AccessDenied":
                raise UserError(
                    "AWS refused the public-read bucket policy. Check S3 console > 'Block Public Access "
                    "settings for this account': the two *policy* settings must be off, and your IAM user "
                    "needs s3:PutBucketPolicy (see iam-policy.json)."
                )
            raise
    print(f"[+] Bucket policy applied: anyone can read {PUBLIC_PREFIX}*, everything else is private")
    if args.show_policy:
        print(json.dumps(policy, indent=2))
    print(f"\nDone. Private area: s3://{b}/{PRIVATE_PREFIX}   Public area: s3://{b}/{PUBLIC_PREFIX}")
    return 0


def cmd_upload(args, cfg: Settings) -> int:
    s3 = make_client(cfg)
    tags = parse_tags(args.tag)
    if args.key and len(args.files) > 1:
        raise UserError("--key only works with a single file")
    rows = []
    for f in args.files:
        path = Path(f)
        if not path.is_file():
            raise UserError(f"Not a file: {f}")
        key = args.key or build_key(path.name, args.public, args.prefix)
        if args.key and args.public and not key.startswith(PUBLIC_PREFIX):
            key = PUBLIC_PREFIX + key.lstrip("/")
        size = upload_file(s3, cfg, path, key, tags)
        rows.append([str(path), key, human_size(size), "public" if is_public_key(key) else "private"])
    print_table(["LOCAL FILE", "S3 KEY", "SIZE", "ACCESS"], rows)
    print(f"\nUploaded {len(rows)} file(s) to s3://{cfg.bucket}")
    return 0


def cmd_list(args, cfg: Settings) -> int:
    s3 = make_client(cfg)
    rows, total = [], 0
    for obj in iter_objects(s3, cfg.bucket, args.prefix or ""):
        total += obj["Size"]
        row = [
            obj["Key"],
            human_size(obj["Size"]),
            obj["LastModified"].strftime("%Y-%m-%d %H:%M:%S"),
            "public" if is_public_key(obj["Key"]) else "private",
        ]
        if args.tags:
            tagset = s3.get_object_tagging(Bucket=cfg.bucket, Key=obj["Key"])["TagSet"]
            row.append(", ".join(f"{t['Key']}={t['Value']}" for t in tagset))
        rows.append(row)
    headers = ["KEY", "SIZE", "LAST MODIFIED (UTC)", "ACCESS"] + (["TAGS"] if args.tags else [])
    if rows:
        print_table(headers, rows)
    print(f"\n{len(rows)} object(s), {human_size(total)} in s3://{cfg.bucket}/{args.prefix or ''}")
    return 0


def cmd_info(args, cfg: Settings) -> int:
    s3 = make_client(cfg)
    try:
        head = s3.head_object(Bucket=cfg.bucket, Key=args.key)
    except ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
            raise UserError(f"No object with key '{args.key}'")
        raise
    tags = s3.get_object_tagging(Bucket=cfg.bucket, Key=args.key)["TagSet"]
    print(f"Key            : {args.key}")
    print(f"Size           : {human_size(head['ContentLength'])} ({head['ContentLength']} bytes)")
    print(f"Content-Type   : {head.get('ContentType')}")
    print(f"Last modified  : {iso(head['LastModified'])}")
    print(f"ETag           : {head.get('ETag')}")
    print(f"Encryption     : {head.get('ServerSideEncryption', 'none reported')}")
    print(f"Access         : {'public' if is_public_key(args.key) else 'private'}")
    print("Metadata       :")
    for k, v in sorted(head.get("Metadata", {}).items()):
        print(f"  {k:<13}: {v}")
    print("Tags           :")
    for t in tags:
        print(f"  {t['Key']:<13}: {t['Value']}")
    if is_public_key(args.key):
        print(f"Public URL     : {public_url(cfg, args.key)}")
    return 0


def _should_skip(rel: str, name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(name, p) or fnmatch.fnmatch(rel, p) for p in patterns)


def cmd_sync(args, cfg: Settings) -> int:
    s3 = make_client(cfg)
    root = Path(args.local_dir).resolve()
    if not root.is_dir():
        raise UserError(f"Not a folder: {args.local_dir}")
    tags = parse_tags(args.tag)
    patterns = DEFAULT_EXCLUDES + (args.exclude or [])
    # Each folder gets its own area (private/<folder>/...) so --delete never touches other backups
    prefix = root.name if args.prefix is None else args.prefix
    remote_prefix = build_key("", args.public, prefix)
    started = utc_now()
    t0 = time.perf_counter()

    # One LIST call per 1000 objects gives us size + date for everything already backed up
    remote = {o["Key"]: o for o in iter_objects(s3, cfg.bucket, remote_prefix)}

    results, seen = [], set()
    bytes_up = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            rel = path.relative_to(root).as_posix()
            if _should_skip(rel, name, patterns):
                continue
            key = remote_prefix + rel
            seen.add(key)
            st = path.stat()
            local_time = ns_to_iso(st.st_mtime_ns)
            r = remote.get(key)
            sha = None

            # ---- the selective-sync decision ----
            if r is None:
                action, reason = "new", "not in bucket yet"
            elif r["Size"] != st.st_size:
                action, reason = "modified", f"size changed ({human_size(r['Size'])} -> {human_size(st.st_size)})"
            else:
                meta = s3.head_object(Bucket=cfg.bucket, Key=key).get("Metadata", {})
                stored_ns = meta.get("mtime-ns")
                if stored_ns == str(st.st_mtime_ns):
                    action, reason = "unchanged", "same size and timestamp"
                else:
                    sha = sha256_file(path)
                    if meta.get("sha256") == sha:
                        action, reason = "unchanged", "timestamp differs but SHA-256 identical"
                    else:
                        newer = stored_ns is None or st.st_mtime_ns > int(stored_ns)
                        when = meta.get("mtime-utc", "unknown")
                        reason = (f"newer timestamp ({local_time} > {when}), content changed" if newer
                                  else "content changed (SHA-256 differs)")
                        action = "modified"

            if action in ("new", "modified") and not args.dry_run:
                try:
                    bytes_up += upload_file(s3, cfg, path, key, tags, sha)
                except (ClientError, OSError) as e:
                    action, reason = "failed", str(e)
            results.append({"file": rel, "key": key, "action": action, "reason": reason,
                            "size": st.st_size, "local_mtime": local_time})

    # Objects in the bucket that no longer exist locally
    for key in sorted(set(remote) - seen):
        if args.delete:
            if not args.dry_run:
                s3.delete_object(Bucket=cfg.bucket, Key=key)
            results.append({"file": "-", "key": key, "action": "deleted",
                            "reason": "missing locally (--delete)", "size": remote[key]["Size"], "local_mtime": "-"})
        else:
            results.append({"file": "-", "key": key, "action": "remote-only",
                            "reason": "missing locally (kept; use --delete to remove)",
                            "size": remote[key]["Size"], "local_mtime": "-"})

    duration = time.perf_counter() - t0
    counts = {a: sum(1 for r in results if r["action"] == a)
              for a in ("new", "modified", "unchanged", "deleted", "remote-only", "failed")}
    report = {
        "started_at": iso(started),
        "duration_seconds": round(duration, 2),
        "bucket": cfg.bucket,
        "local_dir": str(root),
        "remote_prefix": remote_prefix,
        "dry_run": args.dry_run,
        "summary": {**counts, "bytes_uploaded": bytes_up},
        "files": results,
    }

    # Console output
    mode = "DRY RUN - nothing uploaded" if args.dry_run else "LIVE"
    print(f"Sync {root} -> s3://{cfg.bucket}/{remote_prefix}  [{mode}]\n")
    shown = [r for r in results if args.verbose or r["action"] != "unchanged"]
    if shown:
        print_table(["ACTION", "FILE", "SIZE", "REASON"],
                    [[r["action"].upper(), r["file"] if r["file"] != "-" else r["key"],
                      human_size(r["size"]), r["reason"]] for r in shown])
        print()
    print(f"new={counts['new']}  modified={counts['modified']}  unchanged={counts['unchanged']}  "
          f"deleted={counts['deleted']}  remote-only={counts['remote-only']}  failed={counts['failed']}  "
          f"uploaded={human_size(bytes_up)}  time={duration:.2f}s")

    if not args.no_report:
        json_path, md_path = write_sync_report(report)
        print(f"Report: {json_path}  |  {md_path}")
    return 1 if counts["failed"] else 0


def write_sync_report(report: dict) -> tuple[Path, Path]:
    stem = f"sync-{utc_now().strftime('%Y%m%d-%H%M%S')}" + ("-dryrun" if report["dry_run"] else "")
    md_path = unique_report_path(stem, "md")
    json_path = md_path.with_suffix(".json")
    json_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    s = report["summary"]
    lines = [
        f"# Sync report - {report['started_at']}",
        "",
        f"- **Bucket:** `{report['bucket']}`",
        f"- **Local folder:** `{report['local_dir']}`",
        f"- **Remote prefix:** `{report['remote_prefix']}`",
        f"- **Mode:** {'dry run (nothing uploaded)' if report['dry_run'] else 'live'}",
        f"- **Duration:** {report['duration_seconds']} s",
        "",
        "| New | Modified | Unchanged | Deleted | Remote-only | Failed | Uploaded |",
        "|---:|---:|---:|---:|---:|---:|---:|",
        f"| {s['new']} | {s['modified']} | {s['unchanged']} | {s['deleted']} | {s['remote-only']} "
        f"| {s['failed']} | {human_size(s['bytes_uploaded'])} |",
        "",
        "| Action | File | S3 key | Size | Reason |",
        "|---|---|---|---:|---|",
    ]
    for r in report["files"]:
        lines.append(f"| {r['action']} | {r['file']} | `{r['key']}` | {human_size(r['size'])} | {r['reason']} |")
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, md_path


def _download_one(s3, cfg: Settings, key: str, dest: Path) -> list[str]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    s3.download_file(cfg.bucket, key, str(dest))
    meta = s3.head_object(Bucket=cfg.bucket, Key=key).get("Metadata", {})
    integrity = "no hash stored"
    if "sha256" in meta:
        integrity = "OK" if sha256_file(dest) == meta["sha256"] else "MISMATCH"
    if "mtime-ns" in meta:  # restore the original modification time, like a real backup restore
        ns = int(meta["mtime-ns"])
        os.utime(dest, ns=(ns, ns))
    try:
        shown = dest.resolve().relative_to(Path.cwd())  # shorter, friendlier path in the table
    except ValueError:
        shown = dest
    return [key, shown.as_posix(), human_size(dest.stat().st_size), integrity]


def cmd_download(args, cfg: Settings) -> int:
    s3 = make_client(cfg)
    rows = []
    if args.recursive:
        prefix = args.key if args.key.endswith("/") else args.key + "/"
        out_root = Path(args.dest or ".").resolve()
        for obj in iter_objects(s3, cfg.bucket, prefix):
            if obj["Key"].endswith("/"):
                continue
            target = (out_root / obj["Key"][len(prefix):]).resolve()
            if out_root not in target.parents:  # refuse keys like ../../etc
                print(f"[!] Skipping unsafe key {obj['Key']}")
                continue
            rows.append(_download_one(s3, cfg, obj["Key"], target))
        if not rows:
            raise UserError(f"No objects under '{prefix}'")
    else:
        name = args.key.rsplit("/", 1)[-1]
        dest = Path(args.dest) if args.dest else Path(name)
        if args.dest and (args.dest.endswith(("/", "\\")) or dest.is_dir()):
            dest = dest / name  # a folder was given: keep the object's file name
        try:
            rows.append(_download_one(s3, cfg, args.key, dest))
        except ClientError as e:
            if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                raise UserError(f"No object with key '{args.key}'")
            raise
    print_table(["S3 KEY", "SAVED TO", "SIZE", "INTEGRITY"], rows)
    bad = sum(1 for r in rows if r[3] == "MISMATCH")
    print(f"\nDownloaded {len(rows)} file(s)" + (f", {bad} failed the SHA-256 check" if bad else ""))
    return 1 if bad else 0


def cmd_presign(args, cfg: Settings) -> int:
    if not 1 <= args.expires <= MAX_PRESIGN_SECONDS:
        raise UserError(f"--expires must be between 1 and {MAX_PRESIGN_SECONDS} seconds (7 days)")
    s3 = make_client(cfg)
    try:
        s3.head_object(Bucket=cfg.bucket, Key=args.key)
    except ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
            raise UserError(f"No object with key '{args.key}'")
        raise
    params = {"Bucket": cfg.bucket, "Key": args.key}
    if args.download_name:
        params["ResponseContentDisposition"] = f'attachment; filename="{args.download_name}"'
    url = s3.generate_presigned_url("get_object", Params=params, ExpiresIn=args.expires)
    expires_at = utc_now() + timedelta(seconds=args.expires)
    print(url)
    print(f"\nValid for {args.expires} s - until {iso(expires_at)}")
    creds = make_session(cfg).get_credentials()
    if creds and creds.token:
        print("[!] You are using temporary credentials: the URL also stops working when that session ends.")
    return 0


def cmd_verify(args, cfg: Settings) -> int:
    s3 = make_client(cfg)
    stamp = utc_now().strftime("%Y%m%d%H%M%S")
    priv_key = f"{PRIVATE_PREFIX}_verify/secret-{stamp}.txt"
    pub_key = f"{PUBLIC_PREFIX}_verify/hello-{stamp}.txt"
    for key, body in ((priv_key, b"private test object\n"), (pub_key, b"public test object\n")):
        s3.put_object(Bucket=cfg.bucket, Key=key, Body=body, ContentType="text/plain",
                      Tagging=urlencode({"visibility": "public" if is_public_key(key) else "private",
                                         "project": cfg.project, "purpose": "verify"}))
    print(f"Uploaded test objects:\n  {priv_key}\n  {pub_key}\n")

    checks: list[dict] = []

    def check(name: str, expected: str, ok: bool, got: str) -> None:
        checks.append({"check": name, "expected": expected, "got": got, "result": "PASS" if ok else "FAIL"})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: expected {expected}, got {got}")

    status, detail = http_get(public_url(cfg, priv_key))
    check("Private object, no credentials", "403", status == 403, f"{status} {detail}".strip())

    status, detail = http_get(public_url(cfg, pub_key))
    check("Public object, no credentials", "200", status == 200, f"{status} {detail}".strip())

    body = s3.get_object(Bucket=cfg.bucket, Key=priv_key)["Body"].read()
    check("Private object, with IAM credentials", "readable", body == b"private test object\n", "readable")

    url = s3.generate_presigned_url("get_object", Params={"Bucket": cfg.bucket, "Key": priv_key},
                                    ExpiresIn=args.expires)
    status, detail = http_get(url)
    check(f"Pre-signed URL ({args.expires}s) before expiry", "200", status == 200, f"{status} {detail}".strip())

    wait = args.expires + 5
    print(f"... waiting {wait}s for the pre-signed URL to expire")
    time.sleep(wait)
    status, detail = http_get(url)
    check(f"Pre-signed URL after {wait}s", "403", status == 403, f"{status} {detail}".strip())
    if status != 403 and not cfg.is_aws:
        print("     note: some local emulators (e.g. moto) don't enforce pre-signed URL expiry - "
              "run verify against real S3 or MinIO for this check")

    if not args.keep:
        for key in (priv_key, pub_key):
            s3.delete_object(Bucket=cfg.bucket, Key=key)
        print("\nRemoved the test objects (use --keep to leave them).")

    passed = sum(1 for c in checks if c["result"] == "PASS")
    print(f"\n{passed}/{len(checks)} checks passed")

    md = unique_report_path(f"verify-{stamp}", "md")
    lines = [f"# Access verification - {iso(utc_now())}", "", f"Bucket: `{cfg.bucket}`", "",
             "| Check | Expected | Got | Result |", "|---|---|---|---|"]
    lines += [f"| {c['check']} | {c['expected']} | {c['got']} | {c['result']} |" for c in checks]
    md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Report: {md}")
    return 0 if passed == len(checks) else 1


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    g = common.add_argument_group("connection (override .env)")
    g.add_argument("--bucket", default=argparse.SUPPRESS, help="bucket name (env S3_BUCKET)")
    g.add_argument("--region", default=argparse.SUPPRESS, help="AWS region (env AWS_REGION)")
    g.add_argument("--profile", default=argparse.SUPPRESS, help="AWS CLI profile (env AWS_PROFILE)")
    g.add_argument("--endpoint-url", default=argparse.SUPPRESS,
                   help="S3-compatible endpoint, e.g. http://localhost:5055 for moto_server (env S3_ENDPOINT_URL)")

    p = argparse.ArgumentParser(prog="s3sync", description="S3 backup & sync utility", parents=[common])
    sub = p.add_subparsers(dest="command", required=True, metavar="command")

    sp = sub.add_parser("setup-bucket", parents=[common], help="create the bucket and apply access rules")
    sp.add_argument("--versioning", action="store_true", help="keep older versions of overwritten files")
    sp.add_argument("--show-policy", action="store_true", help="print the bucket policy that was applied")
    sp.set_defaults(func=cmd_setup_bucket)

    sp = sub.add_parser("upload", parents=[common], help="upload one or more files")
    sp.add_argument("files", nargs="+")
    sp.add_argument("--public", action="store_true", help="store under public/ (readable by anyone)")
    sp.add_argument("--prefix", help="sub-folder inside private/ or public/")
    sp.add_argument("--key", help="exact S3 key (single file only)")
    sp.add_argument("--tag", action="append", metavar="KEY=VALUE", help="extra object tag (repeatable)")
    sp.set_defaults(func=cmd_upload)

    sp = sub.add_parser("list", parents=[common], help="list objects")
    sp.add_argument("--prefix", default="", help="only keys starting with this, e.g. public/")
    sp.add_argument("--tags", action="store_true", help="also show each object's tags")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("info", parents=[common], help="show an object's metadata and tags")
    sp.add_argument("key")
    sp.set_defaults(func=cmd_info)

    sp = sub.add_parser("sync", parents=[common], help="back up a folder (only new/changed files)")
    sp.add_argument("local_dir")
    sp.add_argument("--public", action="store_true", help="sync into public/ instead of private/")
    sp.add_argument("--prefix", help="sub-folder inside private/ or public/ (default: the local folder's "
                                     "name; use --prefix \"\" for no sub-folder)")
    sp.add_argument("--dry-run", action="store_true", help="show what would change, upload nothing")
    sp.add_argument("--delete", action="store_true", help="delete bucket objects that no longer exist locally")
    sp.add_argument("--exclude", action="append", metavar="PATTERN", help="glob to skip, e.g. '*.log' (repeatable)")
    sp.add_argument("--tag", action="append", metavar="KEY=VALUE", help="extra object tag (repeatable)")
    sp.add_argument("--no-report", action="store_true", help="don't write a report file")
    sp.add_argument("-v", "--verbose", action="store_true", help="also list unchanged files")
    sp.set_defaults(func=cmd_sync)

    sp = sub.add_parser("download", parents=[common], help="download an object or a prefix")
    sp.add_argument("key", help="object key, or a prefix with --recursive")
    sp.add_argument("dest", nargs="?", help="file or folder to save to (default: current folder)")
    sp.add_argument("-r", "--recursive", action="store_true", help="download everything under the prefix")
    sp.set_defaults(func=cmd_download)

    sp = sub.add_parser("presign", parents=[common], help="create a time-limited download URL")
    sp.add_argument("key")
    sp.add_argument("--expires", type=int, default=300, help="seconds until the URL expires (default 300)")
    sp.add_argument("--download-name", help="file name the browser should save as")
    sp.set_defaults(func=cmd_presign)

    sp = sub.add_parser("verify", parents=[common], help="prove access rules and URL expiry work")
    sp.add_argument("--expires", type=int, default=15, help="pre-signed URL lifetime to test (default 15s)")
    sp.add_argument("--keep", action="store_true", help="keep the test objects afterwards")
    sp.set_defaults(func=cmd_verify)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = Settings(args)
        return args.func(args, cfg)
    except UserError as e:
        print(f"Error: {e}", file=sys.stderr)
    except NoCredentialsError:
        print("Error: no AWS credentials found. Run `aws configure --profile s3sync` and set "
              "AWS_PROFILE=s3sync in .env (see README).", file=sys.stderr)
    except ClientError as e:
        err = e.response.get("Error", {})
        code, msg = err.get("Code"), err.get("Message")
        hint = {
            "NoSuchBucket": "Run `python s3sync.py setup-bucket` first, or check S3_BUCKET in .env.",
            "AccessDenied": "Your IAM user is missing a permission - compare it with iam-policy.json.",
            "InvalidAccessKeyId": "The access key is wrong or deleted - re-run `aws configure`.",
            "SignatureDoesNotMatch": "The secret key is wrong - re-run `aws configure`.",
            "ExpiredToken": "Your temporary credentials expired - refresh them.",
        }.get(code, "")
        print(f"AWS error {code}: {msg}" + (f"\nHint: {hint}" if hint else ""), file=sys.stderr)
    except BotoCoreError as e:  # network problems, bad endpoint, invalid parameters
        print(f"Error: {e}", file=sys.stderr)
    except OSError as e:
        print(f"Error: {e}", file=sys.stderr)
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    return 2


if __name__ == "__main__":
    sys.exit(main())
