from pathlib import Path

import pytest

from school_compass.config import Config, ConfigError, Kid

REQUIRED = {
    "EMAIL_USER": "me@gmail.com",
    "EMAIL_APP_PASSWORD": "abcd efgh ijkl mnop",
    "TELEGRAM_BOT_TOKEN": "123:abc",
    "TELEGRAM_CHAT_ID": "42",
}


def test_from_env_reads_required_and_defaults():
    cfg = Config.from_env(REQUIRED)
    assert cfg.email_user == "me@gmail.com"
    assert cfg.email_app_password == "abcd efgh ijkl mnop"
    assert cfg.email_labels == ("School-Compass",)
    assert cfg.audiences == ()
    assert cfg.kids == ()
    assert cfg.sources == ()
    assert cfg.telegram_bot_token == "123:abc"
    assert cfg.telegram_chat_id == "42"
    assert cfg.claude_model == "sonnet"
    assert cfg.poll_interval_minutes == 60
    assert cfg.lookback_days == 7
    assert cfg.usage_threshold_percent == 90
    assert cfg.data_dir == Path("/data")
    assert cfg.credentials_path == Path("/creds/credentials.json")
    assert cfg.timezone == "Europe/London"


def test_from_env_overrides():
    env = dict(REQUIRED, EMAIL_LABEL="Kids", CLAUDE_MODEL="opus",
               POLL_INTERVAL_MINUTES="5", LOOKBACK_DAYS="2",
               USAGE_THRESHOLD_PERCENT="80", DATA_DIR="/tmp/d",
               CREDENTIALS_PATH="/tmp/c.json", TZ="UTC")
    cfg = Config.from_env(env)
    assert cfg.email_labels == ("Kids",)
    assert cfg.claude_model == "opus"
    assert cfg.poll_interval_minutes == 5
    assert cfg.lookback_days == 2
    assert cfg.usage_threshold_percent == 80
    assert cfg.data_dir == Path("/tmp/d")
    assert cfg.credentials_path == Path("/tmp/c.json")
    assert cfg.timezone == "UTC"


def test_missing_required_raises_naming_the_var():
    env = dict(REQUIRED)
    del env["TELEGRAM_CHAT_ID"]
    with pytest.raises(ConfigError, match="TELEGRAM_CHAT_ID"):
        Config.from_env(env)


def test_blank_required_raises():
    with pytest.raises(ConfigError, match="EMAIL_APP_PASSWORD"):
        Config.from_env(dict(REQUIRED, EMAIL_APP_PASSWORD=""))


def test_non_integer_raises():
    with pytest.raises(ConfigError, match="POLL_INTERVAL_MINUTES"):
        Config.from_env(dict(REQUIRED, POLL_INTERVAL_MINUTES="soon"))


def test_email_labels_list_and_audiences():
    env = dict(REQUIRED, EMAIL_LABELS="School-Compass, Beavers ,", AUDIENCES="Year 2, Year 4, Beavers")
    cfg = Config.from_env(env)
    assert cfg.email_labels == ("School-Compass", "Beavers")
    assert cfg.audiences == ("Year 2", "Year 4", "Beavers")


def test_email_labels_wins_over_legacy_email_label():
    cfg = Config.from_env(dict(REQUIRED, EMAIL_LABEL="Old", EMAIL_LABELS="New1,New2"))
    assert cfg.email_labels == ("New1", "New2")


def test_kids_parsed_and_audiences_derived():
    cfg = Config.from_env(dict(REQUIRED, KIDS="Alex: Year 4, Beavers; Sam: Year 2 ;Jo:Nursery"))
    assert cfg.kids == (Kid("Alex", ("Year 4", "Beavers")), Kid("Sam", ("Year 2",)),
                        Kid("Jo", ("Nursery",)))
    assert cfg.audiences == ("Year 4", "Beavers", "Year 2", "Nursery")


def test_kids_override_audiences():
    cfg = Config.from_env(dict(REQUIRED, KIDS="Alex: Year 4", AUDIENCES="Year 9"))
    assert cfg.audiences == ("Year 4",)


def test_kid_without_groups_raises():
    with pytest.raises(ConfigError, match="KIDS"):
        Config.from_env(dict(REQUIRED, KIDS="Alex"))


def test_sources_parsed():
    cfg = Config.from_env(dict(REQUIRED, SOURCES="School; Beavers ;Little Acorns;"))
    assert cfg.sources == ("School", "Beavers", "Little Acorns")


@pytest.mark.parametrize("var,attr", [("LINK_DOMAINS", "link_domains"),
                                      ("FACT_SENDER_DOMAINS", "fact_sender_domains"),
                                      ("RENDER_DOMAINS", "render_domains")])
def test_domain_lists_default_empty(var, attr):
    assert getattr(Config.from_env(REQUIRED), attr) == ()


@pytest.mark.parametrize("var,attr", [("LINK_DOMAINS", "link_domains"),
                                      ("FACT_SENDER_DOMAINS", "fact_sender_domains"),
                                      ("RENDER_DOMAINS", "render_domains")])
def test_domain_lists_parsed_and_lowercased(var, attr):
    cfg = Config.from_env({**REQUIRED, var: " Smore.com, mailchi.mp "})
    assert getattr(cfg, attr) == ("smore.com", "mailchi.mp")


@pytest.mark.parametrize("var", ["LINK_DOMAINS", "FACT_SENDER_DOMAINS", "RENDER_DOMAINS"])
@pytest.mark.parametrize("bad", ["https://smore.com", "*.smore.com", "smore.com/path",
                                 "a b.com", "me@smore.com"])
def test_domain_lists_reject_url_wildcard_and_junk(var, bad):
    with pytest.raises(ConfigError, match=var):
        Config.from_env({**REQUIRED, var: bad})


def test_render_url_defaults_off():
    assert Config.from_env(REQUIRED).render_url == ""


@pytest.mark.parametrize("raw,expected", [("http://renderer:8080", "http://renderer:8080"),
                                          (" http://renderer:8080/ ", "http://renderer:8080"),
                                          ("https://render.lan", "https://render.lan")])
def test_render_url_parsed(raw, expected):
    assert Config.from_env({**REQUIRED, "RENDER_URL": raw}).render_url == expected


@pytest.mark.parametrize("bad", ["renderer:8080", "ftp://renderer", "http://u:p@renderer:8080",
                                 "http://renderer:8080/render", "http://renderer:8080?x=1",
                                 "http://", "http://renderer:99999", "http://render er"])
def test_render_url_rejects_junk(bad):
    with pytest.raises(ConfigError, match="RENDER_URL"):
        Config.from_env({**REQUIRED, "RENDER_URL": bad})
