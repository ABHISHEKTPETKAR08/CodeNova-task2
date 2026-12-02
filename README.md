# S3 Backup & Sync Utility

A Python command-line tool that backs up local folders to Amazon S3 (or any S3-compatible
storage), uploading **only new or changed files**. It tags every object with metadata, keeps
private files private, serves a `public/` area to anyone, and generates **time-limited
pre-signed URLs** for secure sharing.

> CodeNova Batch 02 · Task 2 · *Automated Cloud Storage Backup & Sync Utility*
> Stack: Python 3.9+, boto3, AWS S3

---

## Features

| Requirement | How it's done | Command |
|---|---|---|
| Upload, list, synchronize, download | boto3 managed transfers (multipart for large files) | `upload`, `list`, `sync`, `download` |
| Metadata tagging | Every object gets user metadata (`sha256`, `mtime-ns`, `mtime-utc`, `source-host`) and object tags (`visibility`, `project`, `uploaded-by`, plus custom `--tag k=v`) | `upload --tag`, `info` |
| Timestamp comparison & selective sync | Compares size → stored timestamp → SHA-256; uploads only new/modified files; writes a Markdown + JSON report | `sync`, `sync --dry-run` |
| Private vs public access policies | Block Public Access keeps ACLs blocked; a bucket policy allows anonymous read on `public/*` only; HTTPS enforced | `setup-bucket` |
| Time-limited pre-signed URLs | SigV4 pre-signed GET, 1 s – 7 days | `presign --expires 300` |
| Acceptance proof | Real anonymous HTTP requests against private, public and pre-signed URLs | `verify` |

Extras: dry runs, `--delete` mirroring, exclude patterns, optional bucket versioning, SHA-256
integrity check on download, original modification times restored on download, friendly error
hints.

## Bucket layout

```
s3://<bucket>/
├── private/            # default – needs IAM credentials or a pre-signed URL
│   ├── notes.txt                 (single upload)
│   └── sample_data/...           (sync of the sample_data folder)
└── public/             # --public – readable by anyone via the bucket policy
    └── sample_assets/...
```

`sync <folder>` stores files under `private/<folder-name>/` (or `public/<folder-name>/` with
`--public`), so backups of different folders never overwrite or delete each other.

---

## Setup

### 1. AWS credentials (never commit these)

1. In IAM, create a policy from [`iam-policy.json`](iam-policy.json) (replace `YOUR-BUCKET-NAME`).
2. Create an IAM user (no console access) with that policy attached and create an access key for the CLI.
3. Store the key with the AWS CLI:

```bash
aws configure --profile s3sync        # access key, secret, region (e.g. ap-south-1), json
aws sts get-caller-identity --profile s3sync
```

The keys live in `~/.aws/credentials` (Windows: `%USERPROFILE%\.aws\credentials`), not in this repo.

### 2. Install

```bash
python -m venv .venv
# Windows: .\.venv\Scripts\Activate.ps1     macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                  # Windows: copy .env.example .env
```

### 3. Configure `.env`

```ini
S3_BUCKET=yourname-codenova-task2-backup
AWS_REGION=ap-south-1
AWS_PROFILE=s3sync
PROJECT_TAG=codenova-task2
# S3_ENDPOINT_URL=http://localhost:5055   # only for a local emulator
```

Every setting can be overridden per command with `--bucket`, `--region`, `--profile`, `--endpoint-url`.

### Local emulator (optional, no AWS needed)

```bash
pip install "moto[server]"
moto_server -p 5055                   # leave running in another terminal
```

Then set `S3_ENDPOINT_URL=http://localhost:5055` in `.env` and any dummy keys
(`AWS_ACCESS_KEY_ID=test`, `AWS_SECRET_ACCESS_KEY=test`). LocalStack (free account + auth token)
also works. Note: moto does not enforce pre-signed URL expiry, so run `verify` against real S3.

---

## Usage

```
python s3sync.py -h
python s3sync.py <command> -h
```

### Create and secure the bucket

```console
$ python s3sync.py setup-bucket --versioning
[+] Created bucket yourname-codenova-task2-backup in ap-south-1
[+] Block Public Access: ACLs blocked, bucket policy allowed to grant public/* read
[+] Default encryption: SSE-S3 (AES-256)
[+] Versioning enabled
[+] Bucket policy applied: anyone can read public/*, everything else is private

Done. Private area: s3://yourname-codenova-task2-backup/private/   Public area: s3://yourname-codenova-task2-backup/public/
```

### Upload files (with tags)

```console
$ python s3sync.py upload sample_data/docs/notes.txt --tag owner=alice --tag env=dev
LOCAL FILE                  S3 KEY             SIZE  ACCESS
--------------------------  -----------------  ----  -------
sample_data/docs/notes.txt  private/notes.txt  70 B  private

$ python s3sync.py upload sample_assets/banner.svg --public
LOCAL FILE                S3 KEY             SIZE   ACCESS
------------------------  -----------------  -----  ------
sample_assets/banner.svg  public/banner.svg  211 B  public
```

### List objects

```console
$ python s3sync.py list --tags
KEY                SIZE   LAST MODIFIED (UTC)  ACCESS   TAGS
-----------------  -----  -------------------  -------  ------------------------------------------------------------------------------------
private/notes.txt  70 B   2026-12-02 06:13:13  private  visibility=private, project=codenova-task2, uploaded-by=s3sync, owner=alice, env=dev
public/banner.svg  211 B  2026-12-02 06:13:13  public   visibility=public, project=codenova-task2, uploaded-by=s3sync

2 object(s), 281 B in s3://yourname-codenova-task2-backup/
```

### Inspect metadata and tags

```console
$ python s3sync.py info private/notes.txt
Key            : private/notes.txt
Size           : 70 B (70 bytes)
Content-Type   : text/plain
Encryption     : AES256
Access         : private
Metadata       :
  mtime-ns     : 1796191951699394187
  mtime-utc    : 2026-12-02 06:12:31 UTC
  sha256       : bc3284084851f92ffb4b98996bfb73fc272fca2b618d1f3f6981cecf2d89d348
  source-host  : my-laptop
Tags           :
  visibility   : private
  project      : codenova-task2
  uploaded-by  : s3sync
  owner        : alice
  env          : dev
```

### Selective sync

First run uploads everything:

```console
$ python s3sync.py sync sample_data --tag backup=nightly
Sync .../sample_data -> s3://yourname-codenova-task2-backup/private/sample_data/  [LIVE]

ACTION  FILE              SIZE     REASON
------  ----------------  -------  -----------------
NEW     config.json       45 B     not in bucket yet
NEW     docs/notes.txt    70 B     not in bucket yet
NEW     docs/report.csv   41 B     not in bucket yet
NEW     images/photo.bin  48.0 KB  not in bucket yet

new=4  modified=0  unchanged=0  deleted=0  remote-only=0  failed=0  uploaded=48.2 KB  time=0.04s
```

Second run with no changes uploads nothing:

```console
$ python s3sync.py sync sample_data
new=0  modified=0  unchanged=4  deleted=0  remote-only=0  failed=0  uploaded=0 B  time=0.03s
```

After editing `notes.txt` (same size), growing `report.csv`, adding `todo.txt`, touching
`config.json` and deleting `photo.bin`:

```console
$ python s3sync.py sync sample_data -v
ACTION       FILE                                  SIZE     REASON
-----------  ------------------------------------  -------  ------------------------------------------------------------------------------------
UNCHANGED    config.json                           45 B     timestamp differs but SHA-256 identical
MODIFIED     docs/notes.txt                        70 B     newer timestamp (2026-12-02 06:13:15 UTC > 2026-12-02 06:13:12 UTC), content changed
MODIFIED     docs/report.csv                       50 B     size changed (41 B -> 50 B)
NEW          docs/todo.txt                         14 B     not in bucket yet
REMOTE-ONLY  private/sample_data/images/photo.bin  48.0 KB  missing locally (kept; use --delete to remove)

new=1  modified=2  unchanged=1  deleted=0  remote-only=1  failed=0  uploaded=134 B  time=0.05s
Report: reports/sync-20261202-061316.json  |  reports/sync-20261202-061316.md

$ python s3sync.py sync sample_data --delete
DELETED  private/sample_data/images/photo.bin  48.0 KB  missing locally (--delete)
```

Options: `--dry-run`, `--delete`, `--public`, `--prefix NAME`, `--exclude "*.log"`, `--tag k=v`, `-v`.

#### How the sync decision works

```
for each local file:
    not in bucket?                       -> NEW        (upload)
    size differs from bucket copy?       -> MODIFIED   (upload)
    local mtime == stored mtime-ns?      -> UNCHANGED  (skip, no hashing)
    SHA-256 == stored sha256?            -> UNCHANGED  (only the timestamp moved)
    otherwise                            -> MODIFIED   (upload)
objects in the bucket with no local file -> REMOTE-ONLY, or DELETED with --delete
```

One `ListObjectsV2` call per 1,000 objects gets every size; `HeadObject` is only called when sizes
match; files are only hashed when their timestamp moved.

### Sync report

Each run writes `reports/sync-<timestamp>.md` and `.json`:

> **Sync report - 2026-12-02 06:13:16 UTC**
>
> | New | Modified | Unchanged | Deleted | Remote-only | Failed | Uploaded |
> |---:|---:|---:|---:|---:|---:|---:|
> | 1 | 2 | 1 | 0 | 1 | 0 | 134 B |
>
> | Action | File | S3 key | Size | Reason |
> |---|---|---|---:|---|
> | unchanged | config.json | `private/sample_data/config.json` | 45 B | timestamp differs but SHA-256 identical |
> | modified | docs/notes.txt | `private/sample_data/docs/notes.txt` | 70 B | newer timestamp (… 06:13:15 UTC > … 06:13:12 UTC), content changed |
> | modified | docs/report.csv | `private/sample_data/docs/report.csv` | 50 B | size changed (41 B -> 50 B) |
> | new | docs/todo.txt | `private/sample_data/docs/todo.txt` | 14 B | not in bucket yet |
> | remote-only | - | `private/sample_data/images/photo.bin` | 48.0 KB | missing locally (kept; use --delete to remove) |

### Download / restore

```console
$ python s3sync.py download private/sample_data/ restore/full -r
S3 KEY                               SAVED TO                      SIZE  INTEGRITY
-----------------------------------  ----------------------------  ----  ---------
private/sample_data/config.json      restore/full/config.json      45 B  OK
private/sample_data/docs/notes.txt   restore/full/docs/notes.txt   70 B  OK
private/sample_data/docs/report.csv  restore/full/docs/report.csv  50 B  OK
private/sample_data/docs/todo.txt    restore/full/docs/todo.txt    14 B  OK

Downloaded 4 file(s)
```

Each file's SHA-256 is checked against the stored hash and its original modification time is restored.

### Pre-signed URLs

```console
$ python s3sync.py presign private/sample_data/docs/notes.txt --expires 300
https://yourname-codenova-task2-backup.s3.ap-south-1.amazonaws.com/private/sample_data/docs/notes.txt?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=...&X-Amz-Date=...&X-Amz-Expires=300&X-Amz-SignedHeaders=host&X-Amz-Signature=...

Valid for 300 s - until 2026-12-02 06:18:18 UTC
```

- `--expires` accepts 1–604800 seconds (7 days, the SigV4 maximum for IAM user keys).
- Links made with temporary credentials stop working when those credentials expire.
- `--download-name report.csv` makes the browser save the file under that name.

---

## Verification (acceptance criteria)

```console
$ python s3sync.py verify
```

<!-- Replace this block with the output from YOUR AWS run (and add a screenshot). -->

| Check | Expected | Criterion |
|---|---|---|
| Private object, no credentials | 403 | Private objects inaccessible without authentication |
| Public object, no credentials | 200 | Public/private split works |
| Private object, with IAM credentials | readable | Authenticated access works |
| Pre-signed URL before expiry | 200 | Pre-signed tokens grant access |
| Pre-signed URL after expiry | 403 *Request has expired* | URLs expire after the designated interval |

`verify` uploads two test objects, makes real unauthenticated HTTP requests, writes
`reports/verify-<timestamp>.md`, cleans up, and exits non-zero if any check fails.

---

## Security notes

- Least-privilege IAM user scoped to one bucket (`iam-policy.json`); no root keys.
- Credentials stay in the AWS CLI profile; `.env` holds no secrets and is git-ignored.
- ACLs stay blocked; only the bucket policy can make `public/*` readable.
- Bucket policy denies any non-HTTPS request; default SSE-S3 encryption at rest.
- Pre-signed URLs are short-lived by default (300 s) and capped at 7 days.

## Cost

A few MB of storage and a few hundred requests cost well under $1. Delete the bucket when you're done:

```bash
aws s3 rm s3://yourname-codenova-task2-backup --recursive --profile s3sync
aws s3 rb s3://yourname-codenova-task2-backup --profile s3sync
```

(With versioning enabled, delete old versions first — easiest from the S3 console with **Empty bucket**.)

## Project structure

```
s3-sync-utility/
├── s3sync.py          # the utility (all commands)
├── requirements.txt   # boto3, python-dotenv
├── .env.example       # configuration template (no secrets)
├── iam-policy.json    # least-privilege IAM policy
├── .gitignore
├── sample_data/       # demo backup source
├── sample_assets/     # demo public assets
├── reports/           # sync / verify reports
└── README.md
```
