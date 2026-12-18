import pytest

from school_compass.authcheck import fact_sender_trusted, sender_domain

DOMAINS = ("school.example.org", "onlinescoutmanager.co.uk")
GOOD = (
    "mx.google.com; dkim=pass header.i=@school.example.org header.s=selector1 header.b=abc; "
    "spf=pass (google.com: domain of x@school.example.org designates 1.2.3.4 as permitted sender) "
    "smtp.mailfrom=x@school.example.org; dmarc=pass (p=NONE sp=NONE dis=NONE) header.from=school.example.org"
)
FROM = "School <x@school.example.org>"


def test_trusted_when_dmarc_pass_and_domain_listed():
    assert fact_sender_trusted(FROM, GOOD, DOMAINS)


def test_second_live_sender_trusted():
    ar = "mx.google.com; dkim=pass header.d=onlinescoutmanager.co.uk; dmarc=pass header.from=onlinescoutmanager.co.uk"
    assert fact_sender_trusted("a@onlinescoutmanager.co.uk", ar, DOMAINS)


def test_dkim_pass_for_other_domain_not_enough():
    ar = "mx.google.com; dkim=pass header.d=gmail.com header.i=@gmail.com; dmarc=fail header.from=school.example.org"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_dkim_only_for_sender_domain_is_enough():
    ar = "mx.google.com; dkim=pass header.d=school.example.org; spf=fail; dmarc=none"
    assert fact_sender_trusted(FROM, ar, DOMAINS)


def test_spf_pass_alone_not_enough():
    ar = "mx.google.com; spf=pass smtp.mailfrom=x@school.example.org"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_missing_header_false():
    assert not fact_sender_trusted(FROM, "", DOMAINS)


def test_unlisted_domain_false():
    ar = "mx.google.com; dmarc=pass header.from=example.com"
    assert not fact_sender_trusted("x@example.com", ar, DOMAINS)


def test_display_name_spoof_gmail_with_cubs_name_false():
    ar = "mx.google.com; dkim=pass header.d=gmail.com; dmarc=pass header.from=gmail.com"
    assert not fact_sender_trusted('"Cubs" <x@gmail.com>', ar, DOMAINS)
    assert not fact_sender_trusted('"x@school.example.org" <x@gmail.com>', ar, DOMAINS)


def test_empty_fact_domains_false():
    assert not fact_sender_trusted(FROM, GOOD, ())


def test_lookalike_domains_false():
    for sender in ("x@school.example.org.evil.example", "x@evilschool.example.org"):
        host = sender.split("@")[1]
        ar = f"mx.google.com; dmarc=pass header.from={host}; dkim=pass header.d={host}"
        assert not fact_sender_trusted(sender, ar, DOMAINS)


def test_dmarc_pass_for_other_header_from_false():
    ar = "mx.google.com; dmarc=pass header.from=other.com"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_uppercase_headers_and_domains():
    ar = "mx.google.com; DMARC=PASS header.from=SCHOOL.EXAMPLE.ORG"
    assert fact_sender_trusted("X@SCHOOL.EXAMPLE.ORG", ar, ("SCHOOL.example.org",))


def test_dmarc_fail_with_unrelated_dkim_pass_false():
    ar = "mx.google.com; dmarc=fail header.from=school.example.org; dkim=pass header.d=other.com"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_first_address_only():
    ar = "mx.google.com; dmarc=pass header.from=school.example.org"
    assert not fact_sender_trusted("x@gmail.com, y@school.example.org", ar, DOMAINS)
    assert fact_sender_trusted("y@school.example.org, x@gmail.com", ar, DOMAINS)


def test_from_header_with_comment():
    assert fact_sender_trusted("x@school.example.org (Office)", GOOD, DOMAINS)


def test_comment_cannot_forge_clause():
    ar = "mx.google.com; spf=pass (dmarc=pass header.from=school.example.org; dkim=pass header.d=school.example.org)"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_failed_clause_value_cannot_forge():
    ar = "mx.google.com; dmarc=fail reason=dmarc=pass header.from=school.example.org"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_subdomain_sender_with_parent_alignment():
    ar = "mx.google.com; dmarc=pass header.from=school.example.org"
    assert fact_sender_trusted("x@mail.school.example.org", ar, DOMAINS)


def test_parent_not_in_fact_domains_false():
    ar = "mx.google.com; dmarc=pass header.from=education"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)
    ar = "mx.google.com; dmarc=pass header.from=school.example.org"
    assert not fact_sender_trusted("x@school.example.org", ar, ("mail.school.example.org",))


def test_sender_domain():
    assert sender_domain("A <X@Example.COM.>") == "example.com"
    assert sender_domain("") == ""
    assert sender_domain("nobody") == ""
    assert sender_domain("a@b@c.com") == ""
    assert sender_domain("a@bad_domain.com") == ""
    assert sender_domain("a@x.com, b@y.com") == "x.com"


def _dkim(props):
    return fact_sender_trusted(FROM, f"mx.google.com; dkim=pass {props}", DOMAINS)


def test_dkim_d_and_i_must_both_align():
    assert not _dkim("header.d=evil.example header.i=@school.example.org")
    assert _dkim("header.d=school.example.org header.i=@school.example.org")
    assert _dkim("header.i=@school.example.org")
    assert not _dkim("header.d=school.example.org header.i=@evil.example")
    assert _dkim("header.d=school.example.org header.i=@sub.school.example.org")
    assert not _dkim("header.d=evil.example header.i=@school.example.org")
    assert not _dkim("header.d=school.example.org header.i=@school.example.org.evil.example")
    assert not _dkim("header.i=@sub.school.example.org")


def test_quoted_semicolon_cannot_forge_clause():
    ar = 'mx.google.com; dmarc=fail reason="a;dmarc=pass header.from=school.example.org"'
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_quoted_paren_does_not_hide_following_clause():
    ar = 'mx.google.com; spf=pass reason=")"; dmarc=pass header.from=school.example.org'
    assert fact_sender_trusted(FROM, ar, DOMAINS)


def test_unclosed_paren_fails_closed():
    ar = "mx.google.com; spf=pass (oops; dmarc=pass header.from=school.example.org"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_nested_comments_fail_closed():
    ar = "mx.google.com; spf=pass (a (b; dmarc=pass header.from=evil.example) c); dmarc=pass header.from=school.example.org"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)
    ar = "mx.google.com; dmarc=fail (x (y) z; dmarc=pass header.from=school.example.org)"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_none_inputs_false():
    assert not fact_sender_trusted(FROM, None, DOMAINS)
    assert not fact_sender_trusted(None, GOOD, DOMAINS)
    assert sender_domain(None) == ""


def test_escaped_quote_cannot_forge_clause():
    ar = 'mx.google.com; dmarc=fail reason="a\\";dmarc=pass header.from=school.example.org"'
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_unterminated_quote_with_trailing_backslash_false():
    ar = 'mx.google.com; dmarc=fail reason="a; dmarc=pass header.from=school.example.org\\'
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_escaped_paren_in_comment_cannot_forge_clause():
    ar = "mx.google.com; dmarc=fail (a\\) ; dmarc=pass header.from=school.example.org)"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_escaped_backslash_in_comment_fails_closed():
    ar = "mx.google.com; spf=pass (a\\\\); dmarc=pass header.from=school.example.org"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_backslash_in_comment_fails_closed():
    ar = "mx.google.com; spf=pass (a\\) ; dmarc=pass header.from=school.example.org"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)
    ar = "mx.google.com; spf=pass (a\\( b); dmarc=pass header.from=school.example.org"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_trailing_backslash_in_comment_fails_closed():
    ar = "mx.google.com; dmarc=pass header.from=school.example.org; spf=pass (x\\"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_backslash_outside_quote_or_comment_fails_closed():
    ar = "mx.google.com; dmarc=fail x\\(a; dmarc=pass header.from=school.example.org)"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)
    ar = 'mx.google.com; dmarc=fail x\\"a; dmarc=pass header.from=school.example.org"'
    assert not fact_sender_trusted(FROM, ar, DOMAINS)
    ar = "mx.google.com; dmarc=pass header.from=school.example.org\\"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)
    ar = "mx.google.com; dmarc=pass header.from=school.example.org; x=a\\b"
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_unclosed_context_at_end_fails_closed():
    base = "mx.google.com; dmarc=pass header.from=school.example.org"
    assert fact_sender_trusted(FROM, base, DOMAINS)
    assert not fact_sender_trusted(FROM, base + " (unclosed", DOMAINS)
    assert not fact_sender_trusted(FROM, base + '; x="unclosed', DOMAINS)
    assert not fact_sender_trusted(FROM, base + '; x="a\\', DOMAINS)


def test_quote_or_backslash_in_comment_fails_closed():
    ar = (
        'mx.google.com; spf=pass (google.com: domain of "x);dmarc=pass header.from=school.example.org;("'
        "@evil.com designates 1.2.3.4 as permitted sender) smtp.mailfrom=x@evil.com"
    )
    assert not fact_sender_trusted(FROM, ar, DOMAINS)
    ar = 'mx.google.com; spf=pass (a " b); dmarc=pass header.from=school.example.org'
    assert not fact_sender_trusted(FROM, ar, DOMAINS)


def test_real_gmail_comment_shapes_still_trusted():
    assert fact_sender_trusted(FROM, GOOD, DOMAINS)
    ar = "mx.google.com; dmarc=pass (p=NONE sp=NONE dis=NONE) header.from=school.example.org"
    assert fact_sender_trusted(FROM, ar, DOMAINS)
    ar = (
        "mx.google.com; spf=pass (google.com: domain of x@school.example.org designates 1.2.3.4 "
        "as permitted sender) smtp.mailfrom=x@school.example.org; dkim=pass header.i=@school.example.org"
    )
    assert fact_sender_trusted(FROM, ar, DOMAINS)


def test_quoted_string_with_escapes_and_parens_still_parses():
    ar = 'mx.google.com; spf=pass reason="a \\" ( ; b"; dmarc=pass header.from=school.example.org'
    assert fact_sender_trusted(FROM, ar, DOMAINS)


def test_long_inputs_are_fast():
    import time

    cases = [
        "mx; dmarc=pass header.from=school.example.org; " + "x" * 1_000_000,
        "mx; spf=pass (" + "a" * 1_000_000 + "); dmarc=pass header.from=school.example.org",
        'mx; r="' + "\\a" * 500_000 + '"; dmarc=pass header.from=school.example.org',
        "mx; " + "(" * 1_000_000,
        "mx; " + ";" * 1_000_000,
    ]
    start = time.perf_counter()
    for ar in cases:
        fact_sender_trusted(FROM, ar, DOMAINS)
    assert time.perf_counter() - start < 2.0


def test_randomized_forgery_inside_quote_or_comment_never_trusted():
    import random

    rng = random.Random(1234)
    forged = "dmarc=pass header.from=school.example.org"
    noise = ['\\', '\\"', "\\)", "\\(", ";", " ", "x", "(", ")", '"', ')\\(', '"\\"', ')x\\"']
    for _ in range(5000):
        pre = "".join(rng.choice(noise) for _ in range(rng.randint(0, 6)))
        opener = rng.choice(['reason="', "reason=(", "("])
        post = "".join(rng.choice(noise) for _ in range(rng.randint(0, 4)))
        ar = f"mx.google.com; dmarc=fail {opener}{pre}{forged}{post}"
        if _opens_context(opener, pre, forged):
            assert not fact_sender_trusted(FROM, ar, DOMAINS), ar


def _opens_context(opener, pre, forged):
    in_quote = opener.endswith('"')
    depth = 0 if in_quote else 1
    escaped = False
    for ch in pre:
        if escaped:
            escaped = False
        elif in_quote:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = False
        elif depth:
            if ch == "\\":
                escaped = True
            else:
                depth += ch == "("
                depth -= ch == ")"
        elif ch == '"':
            in_quote = True
        elif ch == "(":
            depth = 1
    return in_quote or depth > 0


@pytest.mark.parametrize("space", [" ", "\x1c", "　", "\x1f", "\u0085", " "])
def test_quoted_unicode_whitespace_cannot_forge_a_clause(space):
    forged = (f'mx.google.com; dkim=pass header.i="@school.example.org{space}x"@evil.com '
              "header.s=s header.b=x")
    assert fact_sender_trusted("Head <head@school.example.org>", forged, ("school.example.org",)) is False

