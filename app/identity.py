"""Who is calling, for per-caller rate limits."""
from __future__ import annotations

import base64
import json

from fastapi import Request


def caller_id(request: Request) -> str:
    """The caller's email from the Google ID token, else 'anonymous'.

    The token's signature is not checked here: the service is deployed with
    --no-allow-unauthenticated, so Cloud Run has already verified the token before the
    request reaches the container. If the service were ever made public, this header
    could be forged, and the limiter would need to verify the token itself.
    """
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return "anonymous"
    parts = auth[7:].strip().split(".")
    if len(parts) != 3:
        return "anonymous"
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, json.JSONDecodeError):
        return "anonymous"
    return str(claims.get("email") or claims.get("sub") or "anonymous")
