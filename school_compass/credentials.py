from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


class TokenUnavailable(Exception):
    pass


class TokenExpired(Exception):
    pass


@dataclass(frozen=True)
class ClaudeToken:
    access_token: str
    expires_at: datetime


def read_token(path: Path, now: datetime | None = None) -> ClaudeToken:
    now = now or datetime.now(timezone.utc)
    try:
        payload = json.loads(path.read_text())
    except FileNotFoundError as exc:
        raise TokenUnavailable(f"{path} not found") from exc
    except (OSError, ValueError) as exc:
        raise TokenUnavailable(f"{path} unreadable: {exc}") from exc

    oauth = payload.get("claudeAiOauth") if isinstance(payload, dict) else None
    if not isinstance(oauth, dict) or not oauth.get("accessToken") or "expiresAt" not in oauth:
        raise TokenUnavailable(f"{path} has no usable claudeAiOauth section")

    expires_at = datetime.fromtimestamp(int(oauth["expiresAt"]) / 1000, tz=timezone.utc)
    if expires_at <= now:
        raise TokenExpired(f"Claude token expired at {expires_at.isoformat()}")
    return ClaudeToken(access_token=str(oauth["accessToken"]), expires_at=expires_at)
