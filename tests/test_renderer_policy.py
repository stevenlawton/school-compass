import pytest

from renderer import policy
from renderer.policy import Refused

HOSTS = ("sway.cloud.microsoft", "sway.static.microsoft")


@pytest.mark.parametrize("raw,expected", [
    ("", ()),
    (" Sway.Cloud.Microsoft , sway.static.microsoft,", HOSTS),
    ("example.com.", ("example.com",)),
])
def test_parse_hosts(raw, expected):
    assert policy.parse_hosts(raw) == expected


@pytest.mark.parametrize("bad", ["*.example.com", "https://example.com", "example.com/x",
                                 "a b.com", "user@example.com", "10.0.0.1", "[::1]",
                                 "example.com:443", "exa_mple.com", "localhost.", "com",
                                 "ex,ample", "еxample.com"])
def test_parse_hosts_rejects_non_bare_domains(bad):
    with pytest.raises(ValueError):
        policy.parse_hosts(bad)


@pytest.mark.parametrize("host,ok", [
    ("sway.cloud.microsoft", True),
    ("SWAY.cloud.microsoft.", True),
    ("eus-www.sway.static.microsoft", True),
    ("evilsway.cloud.microsoft", False),
    ("cloud.microsoft", False),
    ("sway.cloud.microsoft.evil.com", False),
    ("", False),
    ("a..sway.cloud.microsoft", False),
])
def test_host_allowed_exact_or_subdomain(host, ok):
    assert policy.host_allowed(host, HOSTS) is ok


@pytest.mark.parametrize("url", [
    "https://sway.cloud.microsoft/EX3HfLAzHakKoPQa?ref=Link",
    "https://sway.cloud.microsoft:443/x",
    "https://cdn.sway.static.microsoft/a.js",
])
def test_check_url_accepts(url):
    assert policy.check_url(url, HOSTS) == policy.host_of(url)


@pytest.mark.parametrize("url,reason", [
    ("http://sway.cloud.microsoft/", "scheme"),
    ("wss://sway.cloud.microsoft/", "scheme"),
    ("data:text/html,hi", "scheme"),
    ("https://user@sway.cloud.microsoft/", "userinfo"),
    ("https://user:pw@sway.cloud.microsoft/", "userinfo"),
    ("https://sway.cloud.microsoft:8443/", "port"),
    ("https://sway.cloud.microsoft:0/", "port"),
    ("https://sway.cloud.microsoft:99999/", "malformed"),
    ("https://example.com/", "not allowed"),
    ("https://169.254.169.254/", "ip"),
    ("https://[::1]/", "ip"),
    ("https://2130706433/", "ip"),
    ("https://0x7f.1/", "ip"),
    ("https:///path", "no host"),
    ("https://sway.cloud.microsoft/a b", "forbidden"),
    ("https://sway.cloud.microsoft\\@evil.com/", "forbidden"),
    ("https://sway.cloud.microsoft/\x00", "forbidden"),
    ("https://xn--sway-.sway.cloud.microsoft/", "hostname"),
    ("https://sway.cloud.microsoft/" + "a" * policy.MAX_URL_LENGTH, "too long"),
])
def test_check_url_refuses(url, reason):
    with pytest.raises(Refused) as exc:
        policy.check_url(url, HOSTS)
    assert reason in exc.value.reason


def test_check_url_with_empty_allowlist_refuses_everything():
    with pytest.raises(Refused):
        policy.check_url("https://sway.cloud.microsoft/", ())


@pytest.mark.parametrize("url", [
    "https://sway.cloud.microsoft/api/x",
    "https://eus-www.sway.static.microsoft/s.css",
])
def test_request_decision_allows_allowlisted_https(url):
    assert policy.request_decision(url, HOSTS) is None


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data/",
    "https://169.254.169.254/",
    "http://127.0.0.1:9999/hit",
    "https://localhost/",
    "https://evil.example/x.js",
    "http://sway.cloud.microsoft/",
    "ws://sway.cloud.microsoft/",
    "wss://sway.cloud.microsoft/",
    "ftp://sway.cloud.microsoft/",
    "file:///etc/passwd",
    "chrome://settings",
    "https://u@sway.cloud.microsoft/",
    "https://sway.cloud.microsoft:444/",
    "https://[bad",
    "",
])
def test_request_decision_blocks(url):
    reason = policy.request_decision(url, HOSTS)
    assert isinstance(reason, str) and reason


def test_request_decision_never_raises_on_garbage():
    for junk in ("\udcff", "https://\x00/", "https://" + "a." * 3000 + "com/", None):
        assert policy.request_decision(junk, HOSTS)


def test_resolver_rules_map_everything_to_notfound_except_allowed():
    rules = policy.resolver_rules(HOSTS)
    assert rules == ("MAP * ~NOTFOUND, EXCLUDE sway.cloud.microsoft, EXCLUDE *.sway.cloud.microsoft, "
                     "EXCLUDE sway.static.microsoft, EXCLUDE *.sway.static.microsoft")


def test_resolver_rules_with_no_hosts_resolve_nothing():
    assert policy.resolver_rules(()) == "MAP * ~NOTFOUND"


@pytest.mark.parametrize("target", [
    "/render?url=https%3A%2F%2Fsway.cloud.microsoft%2FEX3H%3Fref%3DLink",
    "/render?url=https://sway.cloud.microsoft/EX3H?ref=Link",
])
def test_parse_request_path(target):
    url = policy.parse_request_path(target)
    assert url.startswith("https://sway.cloud.microsoft/EX3H")


@pytest.mark.parametrize("target,reason", [
    ("/", "not found"),
    ("/render", "missing url"),
    ("/render?u=x", "missing url"),
    ("/render?url=a&url=b", "one url"),
    ("/renderx?url=https://a.b/", "not found"),
    ("/render/../x?url=https://a.b/", "not found"),
    ("/render?url=" + "a" * policy.MAX_REQUEST_TARGET, "too long"),
])
def test_parse_request_path_refuses(target, reason):
    with pytest.raises(Refused) as exc:
        policy.parse_request_path(target)
    assert reason in exc.value.reason


def test_cap_text():
    assert policy.cap_text("x" * (policy.TEXT_LIMIT + 50)) == "x" * policy.TEXT_LIMIT
    assert policy.cap_text("  hi \n") == "hi"


def test_blocked_log_counts_hosts_only():
    log = policy.BlockedLog()
    log.add("https://evil.example/a?token=SECRET", "not allowed")
    log.add("https://evil.example/b", "not allowed")
    log.add("http://169.254.169.254/x", "scheme")
    assert log.counts() == {"evil.example": 2, "169.254.169.254": 1}
    assert "SECRET" not in repr(log.counts())


def test_blocked_log_is_bounded():
    log = policy.BlockedLog()
    for n in range(policy.MAX_BLOCKED_HOSTS + 20):
        log.add(f"https://h{n}.example/", "not allowed")
    counts = log.counts()
    assert len(counts) == policy.MAX_BLOCKED_HOSTS + 1
    assert counts["(other)"] == 20


def test_text_from_worker_output_parses_and_caps():
    raw = ('{"text": "' + "y" * (policy.TEXT_LIMIT + 10) + '", "blocked": {"a.example": 1}}').encode()
    text, blocked = policy.parse_worker_output(raw)
    assert text == "y" * policy.TEXT_LIMIT
    assert blocked == {"a.example": 1}


@pytest.mark.parametrize("raw", [b"", b"not json", b"[]", b'{"text": 5}', b'{"error": "boom"}',
                                 b"x" * (policy.MAX_WORKER_OUTPUT + 1)])
def test_worker_output_failures_raise(raw):
    with pytest.raises(Refused):
        policy.parse_worker_output(raw)


def test_worker_error_keeps_blocked_counts():
    with pytest.raises(Refused) as exc:
        policy.parse_worker_output(b'{"error": "navigation failed", "blocked": {"x.example": 3}}')
    assert exc.value.reason == "navigation failed"
    assert exc.value.blocked == {"x.example": 3}


def test_text_limit_is_30000():
    assert policy.TEXT_LIMIT == 30_000


@pytest.mark.parametrize("before,after,expected", [
    ("https://sway.cloud.microsoft/a", "https://sway.cloud.microsoft/a#x", None),
    ("https://sway.cloud.microsoft/a", "https://sway.cloud.microsoft/b", None),
    ("https://sway.cloud.microsoft/a", "https://example.com/", "host is not allowed"),
    ("https://sway.cloud.microsoft/a", "http://sway.cloud.microsoft/a", "scheme is not https"),
    ("https://sway.cloud.microsoft/a", "about:blank", "scheme is not https"),
    ("https://sway.cloud.microsoft/a", "https://cdn.sway.static.microsoft/x", "host changed"),
    ("https://sway.cloud.microsoft/a", "https://SWAY.cloud.microsoft./a", None),
])
def test_final_url_refusal(before, after, expected):
    hosts = ("sway.cloud.microsoft", "sway.static.microsoft")
    assert policy.final_url_refusal(before, after, hosts) == expected


@pytest.mark.parametrize("reason", ["render timed out", "page content did not load in time",
                                    "TimeoutError", "TimeoutError: net::ERR_TIMED_OUT",
                                    "Error: net::ERR_TIMED_OUT", "Error: net::ERR_CONNECTION_REFUSED",
                                    "Error: net::ERR_CONNECTION_TIMED_OUT"])
def test_transient_reasons(reason):
    assert policy.is_transient(reason)


@pytest.mark.parametrize("reason", ["final page refused: host changed", "empty text", "busy",
                                    "Error: net::ERR_NAME_NOT_RESOLVED", "Error: net::ERR_ABORTED",
                                    "worker produced no result", "NotATimeoutError", "",
                                    "final page refused: render timed out"])
def test_non_transient_reasons(reason):
    assert not policy.is_transient(reason)
