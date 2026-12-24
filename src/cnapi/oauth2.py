"""OAuth 2.0 user-token client for the two Community Notes endpoints that
reject OAuth 1.0a.

Verified on real traffic 2026-12-23:

  * ``POST /2/notes/evaluate`` with an OAuth 1.0a header -> ``403 Forbidden``
    with no body detail. The same call with an OAuth 2.0 bearer returns
    ``{"data": {"claim_opinion_score": ...}}``.
  * ``GET /2/notes/quota`` with an OAuth 1.0a header -> empty body. The bearer
    returns ``daily_writing_limit`` / ``notes_written_in_past_24_hours`` /
    ``remaining_quota`` / ``can_write_notes``.
  * ``/2/evaluate_note`` (the path the gate uses today) still works on 1.0a,
    so evaluate is NOT a blocker; quota is.

The bearer is obtained once through the OAuth 2.0 PKCE Authorization Code flow
(authorize URL in a browser -> ``http://localhost:8080`` callback -> code for
token; see ``RUNBOOK.md`` §OAuth) and refreshed here with
``grant_type=refresh_token`` because ``offline.access`` was requested.

Everything here is fail-soft: any error returns ``None`` and records
``LAST_ERROR`` instead of raising, so a token outage degrades to the pre-2026-12-23
behaviour (local window cap only) rather than stopping the pipeline.
"""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.parse
import urllib.request

DEFAULT_TOKEN_PATH = os.path.join("data", "ops", "oauth2_token.json")
DEFAULT_API_BASE = "https://api.x.com"
REFRESH_MARGIN_SEC = 180
LAST_ERROR: str | None = None


def token_path() -> str:
    return os.getenv("X_OAUTH2_TOKEN") or DEFAULT_TOKEN_PATH


def api_base() -> str:
    return os.getenv("X_API_BASE") or DEFAULT_API_BASE


def _timeout() -> float:
    try:
        return float(os.getenv("X_OAUTH2_TIMEOUT_SEC") or 25)
    except ValueError:
        return 25.0


def load_token(path: str | None = None) -> dict | None:
    try:
        with open(path or token_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save_token(token: dict, path: str | None = None) -> bool:
    target = path or token_path()
    try:
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(token, fh, indent=2)
        os.replace(tmp, target)
        return True
    except OSError:
        return False


def is_expired(token: dict, now: float | None = None) -> bool:
    """True when the access token is past (or within margin of) its lifetime.

    ``expires_in`` starts counting at ``_obtained_at``; a token file written by
    hand without ``_obtained_at`` is treated as expired so it gets refreshed
    instead of being used blind.
    """
    now = time.time() if now is None else now
    try:
        obtained = float(token.get("_obtained_at") or 0)
        expires_in = float(token.get("expires_in") or 0)
    except (TypeError, ValueError):
        return True
    if obtained <= 0 or expires_in <= 0:
        return True
    return now >= obtained + expires_in - REFRESH_MARGIN_SEC


def _post_form(url: str, fields: dict, basic: str | None = None) -> dict:
    body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=body)
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    if basic:
        req.add_header("Authorization", "Basic " + basic)
    with urllib.request.urlopen(req, timeout=_timeout()) as resp:
        return json.loads(resp.read().decode() or "{}")


def refresh(token: dict, now: float | None = None) -> dict | None:
    """Exchange the refresh token for a new access token (mutates ``token``)."""
    global LAST_ERROR
    refresh_token = (token.get("refresh_token") or "").strip()
    client_id = (token.get("client_id") or os.getenv("X_OAUTH2_CLIENT_ID") or "").strip()
    client_secret = (token.get("client_secret") or os.getenv("X_OAUTH2_CLIENT_SECRET") or "").strip()
    if not refresh_token:
        LAST_ERROR = "refresh: token file has no refresh_token"
        return None
    if not client_id:
        LAST_ERROR = "refresh: no client_id (set client_id in the token file or X_OAUTH2_CLIENT_ID)"
        return None
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode() if client_secret else None
    try:
        data = _post_form(f"{api_base()}/2/oauth2/token", {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        }, basic=basic)
    except Exception as exc:  # noqa: BLE001 - token refresh must never break a run
        LAST_ERROR = f"refresh: {type(exc).__name__}: {str(exc)[:180]}"
        return None
    access = (data.get("access_token") or "").strip()
    if not access:
        LAST_ERROR = "refresh: response had no access_token"
        return None
    token["access_token"] = access
    if data.get("refresh_token"):
        token["refresh_token"] = data["refresh_token"]
    token["expires_in"] = int(data.get("expires_in") or token.get("expires_in") or 7200)
    token["scope"] = data.get("scope") or token.get("scope") or ""
    token["_obtained_at"] = int(time.time() if now is None else now)
    if client_id and not token.get("client_id"):
        token["client_id"] = client_id
    LAST_ERROR = None
    return token


def access_token(now: float | None = None, path: str | None = None) -> str | None:
    """Return a usable bearer, refreshing and persisting when needed."""
    global LAST_ERROR
    token = load_token(path)
    if token is None:
        LAST_ERROR = f"no token file at {path or token_path()}"
        return None
    if is_expired(token, now):
        token = refresh(token, now)
        if token is None:
            return None
        save_token(token, path)
    return (token.get("access_token") or "").strip() or None


def _request(method: str, path: str, payload: dict | None = None,
             token: str | None = None) -> dict | None:
    global LAST_ERROR
    bearer = token or access_token()
    if not bearer:
        return None
    url = f"{api_base()}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + bearer)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=_timeout()) as resp:
            body = resp.read().decode() or "{}"
        out = json.loads(body)
    except Exception as exc:  # noqa: BLE001 - endpoint failures are logged, not raised
        detail = ""
        try:
            detail = exc.read().decode()[:200]  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            detail = ""
        LAST_ERROR = f"{method} {path}: {type(exc).__name__}: {str(exc)[:120]} {detail}".strip()
        return None
    LAST_ERROR = None
    return out if isinstance(out, dict) else None


def get_quota(token: str | None = None) -> dict | None:
    """Official writing quota. Returns the ``data`` object or None."""
    global LAST_ERROR
    payload = _request("GET", "/2/notes/quota", token=token)
    if not payload:
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        LAST_ERROR = "quota: response had no data object"
        return None
    return data


def remaining_quota(token: str | None = None) -> int | None:
    """How many notes may still be written today, per the API (None = unknown)."""
    quota = get_quota(token)
    if quota is None:
        return None
    try:
        remaining = int(quota.get("remaining_quota"))
    except (TypeError, ValueError):
        return None
    if quota.get("can_write_notes") is False:
        return 0
    return max(0, remaining)


def evaluate_note(post_id: str, note_text: str, token: str | None = None) -> float | None:
    """Official ``claim_opinion_score`` for a candidate note (None = unavailable).

    Schema verified 2026-12-23: ``{"post_id": ..., "note_text": ...}``. The
    ``info`` wrapper used by note submission is rejected with 400 here.
    """
    global LAST_ERROR
    payload = _request("POST", "/2/notes/evaluate",
                       {"post_id": str(post_id), "note_text": note_text}, token=token)
    if not payload:
        return None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    score = data.get("claim_opinion_score") if isinstance(data, dict) else None
    if score is None:
        LAST_ERROR = "evaluate: response had no claim_opinion_score"
        return None
    try:
        return float(score)
    except (TypeError, ValueError):
        return None
