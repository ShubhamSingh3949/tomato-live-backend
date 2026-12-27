import hashlib
import hmac
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import bcrypt
import jwt

from app.core.config import get_settings


def hash_password(password: str) -> str:
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(password.encode("utf-8"), salt).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except Exception:
        return False


def create_access_token(
    subject: str,
    role: str,
    extra_claims: dict[str, Any] | None = None,
    expires_minutes: int | None = None,
) -> str:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    ttl = expires_minutes if expires_minutes is not None else settings.jwt_expire_minutes
    payload: dict[str, Any] = {
        "sub": subject,
        "role": role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=ttl)).timestamp()),
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> dict[str, Any]:
    settings = get_settings()
    return jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])


def parse_webhook_signature(header_value: str) -> tuple[int, str]:
    """Parse X-Signature header in format: t=<unix_seconds>,v1=<hex_hmac>."""
    if not header_value:
        raise ValueError("Missing X-Signature header")
    parts: dict[str, str] = {}
    for item in header_value.split(","):
        item = item.strip()
        if "=" not in item:
            continue
        k, v = item.split("=", 1)
        parts[k.strip()] = v.strip()
    if "t" not in parts or "v1" not in parts:
        raise ValueError("Invalid X-Signature format; expected t=<unix>,v1=<hmac>")
    try:
        timestamp = int(parts["t"])
    except ValueError as exc:
        raise ValueError("Invalid signature timestamp") from exc
    sig = parts["v1"].lower()
    if not sig:
        raise ValueError("Empty v1 signature")
    return timestamp, sig


def compute_webhook_signature(secret: str, timestamp: int, raw_body: bytes) -> str:
    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    return hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()


def verify_webhook_signature(
    raw_body: bytes,
    header_value: str,
    secret: str | None = None,
    tolerance_seconds: int | None = None,
    now_ts: int | None = None,
) -> tuple[bool, int, str]:
    """Verify HMAC-SHA256 webhook signature and timestamp freshness.

    Returns (is_valid, timestamp, reason).
    """
    settings = get_settings()
    used_secret = secret if secret is not None else settings.webhook_secret
    max_age = tolerance_seconds if tolerance_seconds is not None else settings.webhook_tolerance_seconds
    current = now_ts if now_ts is not None else int(time.time())

    try:
        timestamp, provided_sig = parse_webhook_signature(header_value)
    except ValueError as exc:
        return False, 0, str(exc)

    if abs(current - timestamp) > max_age:
        return False, timestamp, "Signature timestamp outside allowed tolerance"

    expected_sig = compute_webhook_signature(used_secret, timestamp, raw_body)
    if not hmac.compare_digest(expected_sig, provided_sig):
        return False, timestamp, "Signature mismatch"

    return True, timestamp, "ok"
