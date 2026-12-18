import pytest

from school_compass.config import Config, ConfigError
from school_compass.notifications import CHANNELS, Notifications
from school_compass.store import Store

BASE = {"EMAIL_USER": "u", "EMAIL_APP_PASSWORD": "p", "TELEGRAM_BOT_TOKEN": "t",
        "TELEGRAM_CHAT_ID": "c"}


def _cfg(tmp_path, **extra):
    return Config.from_env(dict(BASE, DATA_DIR=str(tmp_path / "data"), **extra))


def test_default_is_emails_and_manual_only(tmp_path):
    cfg = _cfg(tmp_path)
    assert cfg.notifications == ("emails", "manual")


def test_config_rejects_unknown_channel(tmp_path):
    with pytest.raises(ConfigError, match="NOTIFICATIONS"):
        _cfg(tmp_path, NOTIFICATIONS="emails, telepathy")


def test_config_accepts_none_and_all(tmp_path):
    assert _cfg(tmp_path, NOTIFICATIONS="none").notifications == ()
    assert set(_cfg(tmp_path, NOTIFICATIONS="all").notifications) == set(CHANNELS)


def test_enabled_reads_config(tmp_path):
    with Store(tmp_path / "s.db") as store:
        n = Notifications(_cfg(tmp_path), store)
        assert n.enabled("emails") and n.enabled("manual")
        assert not n.enabled("digest")
        assert not n.enabled("reminders") and not n.enabled("system")


def test_manual_is_always_on_even_if_excluded(tmp_path):
    with Store(tmp_path / "s.db") as store:
        n = Notifications(_cfg(tmp_path, NOTIFICATIONS="none"), store)
        assert n.enabled("manual") is True
        assert n.enabled("emails") is False


def test_runtime_override_persists_and_beats_config(tmp_path):
    path = tmp_path / "s.db"
    with Store(path) as store:
        n = Notifications(_cfg(tmp_path), store)
        n.set("digest", True)
        n.set("emails", False)
        assert n.enabled("digest") and not n.enabled("emails")
    with Store(path) as store:
        n = Notifications(_cfg(tmp_path), store)
        assert n.enabled("digest") and not n.enabled("emails")


def test_set_rejects_unknown_channel(tmp_path):
    with Store(tmp_path / "s.db") as store:
        with pytest.raises(ValueError):
            Notifications(_cfg(tmp_path), store).set("telepathy", True)
        with pytest.raises(ValueError):
            Notifications(_cfg(tmp_path), store).set("facts", True)


def test_describe_lists_every_channel_with_state(tmp_path):
    with Store(tmp_path / "s.db") as store:
        text = Notifications(_cfg(tmp_path), store).describe()
        assert "emails: on" in text and "facts" not in text
        assert "digest: off" in text and "reminders: off" in text
        assert "system: off" in text
        assert "manual" not in text.split("emails")[0]


def test_facts_is_not_a_channel(tmp_path):
    assert "facts" not in CHANNELS
    assert "facts" not in _cfg(tmp_path, NOTIFICATIONS="all").notifications


def test_legacy_facts_token_in_config_is_ignored(tmp_path):
    assert _cfg(tmp_path, NOTIFICATIONS="emails,facts").notifications == ("emails",)
    assert _cfg(tmp_path, NOTIFICATIONS="Facts").notifications == ()


def test_persisted_override_with_legacy_facts_is_tolerated(tmp_path):
    with Store(tmp_path / "s.db") as store:
        store.set_kv("notifications", "emails,facts")
        n = Notifications(_cfg(tmp_path), store)
        assert n.enabled("emails") and not n.enabled("facts")
        assert "facts" not in n.describe()
        n.set("digest", True)
        assert store.get_kv("notifications") == "digest,emails"
