"""OpenAI Subscription OAuth token helpers."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from typing import Any

from core.providers.account_catalogs import credential_fingerprint

OPENAI_AUTH_CLAIM = "https://api.openai.com/auth"
CHATGPT_ACCOUNT_ID_CLAIM = "chatgpt_account_id"
CHATGPT_ACCOUNT_ID_EXTRA_KEY = "chatgpt_account_id"
OPENAI_USAGE_GRANT = "openai_usage_grant"


def extract_chatgpt_account_id(access_token: str) -> str | None:
    """Return the ChatGPT account id embedded in an OpenAI OAuth JWT."""

    payload = _decode_jwt_payload(access_token)
    auth_claim = payload.get(OPENAI_AUTH_CLAIM)
    if not isinstance(auth_claim, Mapping):
        return None
    account_id = auth_claim.get(CHATGPT_ACCOUNT_ID_CLAIM)
    if not isinstance(account_id, str):
        return None
    normalized_account_id = account_id.strip()
    return normalized_account_id or None


def openai_subscription_token_extra(access_token: str) -> dict[str, str]:
    """Build sanitized token-store metadata derived from an OpenAI OAuth token."""

    account_id = extract_chatgpt_account_id(access_token)
    if account_id is None:
        return {}
    return {CHATGPT_ACCOUNT_ID_EXTRA_KEY: account_id}


def openai_usage_fingerprint(
    access_token: str, extra: Mapping[str, str], used_chatgpt_account_id: str | None
) -> str | None:
    """Bind the login to the ChatGPT Account selected by the usage request."""
    account_id = extract_chatgpt_account_id(access_token) or extra.get(CHATGPT_ACCOUNT_ID_EXTRA_KEY)
    if not account_id or (
        used_chatgpt_account_id is not None and account_id != used_chatgpt_account_id
    ):
        return None
    grant = extra.get(OPENAI_USAGE_GRANT) or credential_fingerprint(access_token)
    return credential_fingerprint(json.dumps([grant, account_id]))


def refreshed_openai_token_extra(
    previous_token: str, previous_extra: Mapping[str, str], access_token: str
) -> dict[str, str]:
    """Keep the original login's identity only across a confirmed same-Account refresh."""
    extra = dict(previous_extra)
    previous_account = extract_chatgpt_account_id(previous_token) or extra.get(
        CHATGPT_ACCOUNT_ID_EXTRA_KEY
    )
    refreshed = openai_subscription_token_extra(access_token)
    if previous_account and previous_account == refreshed.get(CHATGPT_ACCOUNT_ID_EXTRA_KEY):
        extra.setdefault(OPENAI_USAGE_GRANT, credential_fingerprint(previous_token))
    else:
        extra.pop(OPENAI_USAGE_GRANT, None)
    extra.update(refreshed)
    return extra


def _decode_jwt_payload(access_token: str) -> Mapping[str, Any]:
    parts = access_token.split(".")
    if len(parts) < 2:
        return {}
    encoded_payload = parts[1]
    padding = "=" * (-len(encoded_payload) % 4)
    try:
        payload_bytes = base64.urlsafe_b64decode(f"{encoded_payload}{padding}")
        payload = json.loads(payload_bytes.decode("utf-8"))
    except ValueError, UnicodeDecodeError:
        return {}
    return payload if isinstance(payload, Mapping) else {}
