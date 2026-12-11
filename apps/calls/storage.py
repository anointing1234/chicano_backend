"""
The private bucket call recordings go into: Cloudflare R2 (recommended, 10 GB free) or any S3-compatible store.
LiveKit writes the files there directly; this server only signs short-lived links to play or delete them
(AWS Signature V4, no SDK needed).

Settings: RECORDING_S3_ENDPOINT (e.g. https://<account>.r2.cloudflarestorage.com), RECORDING_S3_BUCKET,
RECORDING_S3_ACCESS_KEY, RECORDING_S3_SECRET_KEY, RECORDING_S3_REGION (R2: "auto").
"""
import datetime as dt
import hashlib
import hmac
from urllib.parse import quote, urlparse

import requests
from django.conf import settings


def enabled() -> bool:
    return bool(settings.RECORDING_S3_ENDPOINT and settings.RECORDING_S3_BUCKET and settings.RECORDING_S3_ACCESS_KEY
                and settings.RECORDING_S3_SECRET_KEY)


def recording_key(call) -> str:
    """calls/2026/12/<call id>.ogg: by month, so retention clean-ups and manual browsing stay easy."""
    return f"calls/{call.created_at:%Y/%m}/{call.pk}.ogg"


def egress_target() -> dict:
    """The S3 block LiveKit's egress needs to upload the file itself."""
    return {"access_key": settings.RECORDING_S3_ACCESS_KEY, "secret": settings.RECORDING_S3_SECRET_KEY,
            "region": settings.RECORDING_S3_REGION, "endpoint": settings.RECORDING_S3_ENDPOINT,
            "bucket": settings.RECORDING_S3_BUCKET, "force_path_style": True}


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def presigned_url(key: str, method: str = "GET", expires: int = 300, now: dt.datetime | None = None) -> str:
    """A link that works for `expires` seconds (path-style: <endpoint>/<bucket>/<key>)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    endpoint = settings.RECORDING_S3_ENDPOINT.rstrip("/")
    host = urlparse(endpoint).netloc
    region = settings.RECORDING_S3_REGION or "auto"
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    scope = f"{day}/{region}/s3/aws4_request"
    path = "/" + quote(f"{settings.RECORDING_S3_BUCKET}/{key}", safe="/-_.~")
    params = {
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": f"{settings.RECORDING_S3_ACCESS_KEY}/{scope}",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(expires),
        "X-Amz-SignedHeaders": "host",
    }
    query = "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in sorted(params.items()))
    canonical = "\n".join([method, path, query, f"host:{host}\n", "host", "UNSIGNED-PAYLOAD"])
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = _sign(_sign(_sign(_sign(("AWS4" + settings.RECORDING_S3_SECRET_KEY).encode(), day), region), "s3"), "aws4_request")
    signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"{endpoint}{path}?{query}&X-Amz-Signature={signature}"


def delete(key: str) -> bool:
    try:
        r = requests.delete(presigned_url(key, "DELETE", 120), timeout=15)
    except requests.RequestException:
        return False
    return r.status_code in (200, 204, 404)
