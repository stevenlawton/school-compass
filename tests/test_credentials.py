import json
from datetime import datetime, timezone

import pytest

from school_compass.credentials import ClaudeToken, TokenExpired, TokenUnavailable, read_token

NOW = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)


def _write(tmp_path, payload):
    p = tmp_path / "credentials.json"
    p.write_text(json.dumps(payload))
    return p


def test_reads_valid_token(tmp_path):
    p = _write(tmp_path, {"claudeAiOauth": {"accessToken": "sk-x", "expiresAt": 1789042430403}})
    token = read_token(p, now=NOW)
    assert token == ClaudeToken("sk-x", datetime(2026, 9, 10, 12, 13, 50, 403000, tzinfo=timezone.utc))


def test_expired_token_raises(tmp_path):
    p = _write(tmp_path, {"claudeAiOauth": {"accessToken": "sk-x", "expiresAt": 1000}})
    with pytest.raises(TokenExpired):
        read_token(p, now=NOW)


def test_missing_file_raises_unavailable(tmp_path):
    with pytest.raises(TokenUnavailable, match="credentials.json"):
        read_token(tmp_path / "credentials.json", now=NOW)


def test_malformed_json_raises_unavailable(tmp_path):
    p = tmp_path / "credentials.json"
    p.write_text("{not json")
    with pytest.raises(TokenUnavailable):
        read_token(p, now=NOW)


def test_missing_oauth_section_raises_unavailable(tmp_path):
    p = _write(tmp_path, {"mcpOAuth": {}})
    with pytest.raises(TokenUnavailable, match="claudeAiOauth"):
        read_token(p, now=NOW)
