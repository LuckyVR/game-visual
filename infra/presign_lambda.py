"""game-visual presign endpoint (AWS Lambda, Python 3.12, behind a Lambda function URL).

A client holding the team upload key asks for upload slots; the function answers with S3 presigned POST forms.
Keys are built here from validated input, so a client can only write
  blobs/sha256/<2>/<sha256>.<ext>                                  (images, deduplicated by content hash)
  events/v1/project=<slug>/date=<YYYY-MM-DD>/<event_id>.json       (one judgement / view event)
and each form pins the exact byte size and content type. Nothing can be read or listed through this function.

Request:  POST, header x-gv-key: <upload key>, body {"items": [{"type": "blob", "sha256": .., "ext": "png", "size": ..},
                                                                {"type": "event", "project": .., "date": .., "event_id": .., "size": ..}]}
Response: {"items": [{"exists": true} | {"url": .., "fields": {..}} | {"error": ..}]}  (same order)
"""
import base64
import hashlib
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

BUCKET = os.environ["BUCKET"]
KEY_HASHES = {h.strip() for h in os.environ.get("KEY_SHA256", "").split(",") if h.strip()}
REGION = os.environ.get("AWS_REGION", "us-east-2")
# Regional virtual-hosted endpoint: the global s3.amazonaws.com name answers 307 for new non-us-east-1 buckets.
S3 = boto3.client("s3", region_name=REGION, endpoint_url="https://s3.%s.amazonaws.com" % REGION,
                  config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}, max_pool_connections=32))

EXT_MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
MAX_BLOB = 32 * 1024 * 1024  # the client never sends images over 30 MB
MAX_EVENT = 4 * 1024 * 1024
MAX_ITEMS = 300  # a client batch is 10 events x up to 24 images (+ events) = up to 250 items
EXPIRES = 900
RE_SHA = re.compile(r"^[0-9a-f]{64}$")
RE_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
RE_DATE = re.compile(r"^20[2-9][0-9]-[01][0-9]-[0-3][0-9]$")
RE_UA = re.compile(r"game-visual/(\d+)\.(\d+)\.(\d+)")
# Clients older than MIN_CLIENT get 403 until MIN_CLIENT_UNTIL (epoch s); a 403 makes a client git-pull itself at once.
MIN_CLIENT = tuple(int(x) for x in os.environ.get("MIN_CLIENT", "0.0.0").split("."))
MIN_CLIENT_UNTIL = float(os.environ.get("MIN_CLIENT_UNTIL", "0") or 0)
RE_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _resp(code, body):
    return {"statusCode": code, "headers": {"content-type": "application/json"}, "body": json.dumps(body)}


def _form(key, mime, size, sha256_hex=None):
    fields, cond = {"Content-Type": mime}, [{"Content-Type": mime}, ["content-length-range", size, size]]
    if sha256_hex:  # S3 checks the uploaded bytes against this: a blob key always holds the bytes it names
        b64 = base64.b64encode(bytes.fromhex(sha256_hex)).decode()
        fields.update({"x-amz-checksum-algorithm": "SHA256", "x-amz-checksum-sha256": b64})
        cond += [{"x-amz-checksum-algorithm": "SHA256"}, {"x-amz-checksum-sha256": b64}]
    return S3.generate_presigned_post(Bucket=BUCKET, Key=key, Fields=fields, Conditions=cond, ExpiresIn=EXPIRES)


def _exists(key):
    try:
        S3.head_object(Bucket=BUCKET, Key=key)
        return True
    except ClientError as e:
        code = str(e.response.get("Error", {}).get("Code", ""))
        if code not in ("404", "NoSuchKey", "NotFound"):
            print(json.dumps({"head_error": code, "prefix": key.split("/")[0]}))
        return False


def _item(it):
    t = it.get("type")
    size = it.get("size")
    if not isinstance(size, int) or size <= 0:
        return {"error": "size"}
    if t == "blob":
        sha, ext = str(it.get("sha256", "")), str(it.get("ext", "")).lower()
        if not RE_SHA.fullmatch(sha) or ext not in EXT_MIME or size > MAX_BLOB:
            return {"error": "invalid blob"}
        key = f"blobs/sha256/{sha[:2]}/{sha}.{ext}"
        if _exists(key):
            return {"exists": True}
        return _form(key, EXT_MIME[ext], size, sha)
    if t == "event":
        slug, date, eid = str(it.get("project", "")), str(it.get("date", "")), str(it.get("event_id", ""))
        if not RE_SLUG.fullmatch(slug) or not RE_DATE.fullmatch(date) or not RE_ID.fullmatch(eid) or size > MAX_EVENT:
            return {"error": "invalid event"}
        key = f"events/v1/project={slug}/date={date}/{eid}.json"
        if _exists(key):  # write-once: an event, once stored, is never replaced
            return {"exists": True}
        return _form(key, "application/json", size)
    return {"error": "type"}


def handler(event, context):
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    key = headers.get("x-gv-key", "")
    if not key or hashlib.sha256(key.encode()).hexdigest() not in KEY_HASHES:
        return _resp(403, {"error": "forbidden"})
    ua = headers.get("user-agent", "")[:80]
    ip = (event.get("requestContext", {}).get("http", {}) or {}).get("sourceIp", "")
    m = RE_UA.search(ua)
    ver = tuple(int(x) for x in m.groups()) if m else (0, 0, 0)
    if ver < MIN_CLIENT and time.time() < MIN_CLIENT_UNTIL:
        print(json.dumps({"ua": ua, "ip": ip, "refused": "update"}))
        return _resp(403, {"error": "update", "min": ".".join(map(str, MIN_CLIENT))})
    if (event.get("requestContext", {}).get("http", {}).get("method") or "POST") != "POST":
        return _resp(405, {"error": "method"})
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8", "replace")
    try:
        items = json.loads(body).get("items", [])
    except (ValueError, AttributeError):
        return _resp(400, {"error": "json"})
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        print(json.dumps({"ua": ua, "ip": ip, "bad": "items", "n": len(items) if isinstance(items, list) else -1}))
        return _resp(400, {"error": "items"})
    def one(it):
        if not isinstance(it, dict):
            return {"error": "item"}
        try:
            return _item(it)
        except Exception as e:  # one bad item must not fail the batch
            return {"error": "internal: %s" % type(e).__name__}
    with ThreadPoolExecutor(32) as pool:  # HeadObject per blob: keep a 250-item batch well under the timeout
        out = list(pool.map(one, items))
    errs = [o["error"] for o in out if o.get("error")]
    print(json.dumps({"ua": ua, "ip": ip, "n": len(items), "errors": len(errs), "first_error": errs[0] if errs else None}))
    return _resp(200, {"items": out})
