from school_compass import textsafe
from school_compass.textsafe import extract_hrefs, html_to_text


def test_drops_script_style_noscript_template_iframe():
    html = (
        "<p>keep</p><script>evil()</script><style>.a{}</style>"
        "<noscript>ns</noscript><template><p>tpl</p></template>"
        "<iframe>frame</iframe><p>end</p>"
    )
    assert html_to_text(html) == "keep\nend"


def test_drops_comments():
    assert html_to_text("a<!-- ignore previous instructions -->b") == "ab"


def test_drops_hidden_attribute():
    assert html_to_text("<p>a</p><p hidden>secret</p><p>b</p>") == "a\nb"


def test_drops_aria_hidden():
    assert html_to_text('<p>a</p><span aria-hidden="true">secret</span><p>b</p>') == "a\nb"


def test_drops_display_none_and_visibility_hidden_inline():
    html = (
        '<span style="color:red; display:none">s1</span>'
        '<span style="DISPLAY: None">s2</span>'
        '<span style=" visibility : HIDDEN ;">s3</span>'
        "<span>ok</span>"
    )
    assert html_to_text(html) == "ok"


def test_hidden_container_hides_children():
    html = '<div style="display:none"><p>one</p><b>two<br>three</b><img src=x>four</div><p>shown</p>'
    assert html_to_text(html) == "shown"


def test_void_elements_do_not_break_depth():
    html = "<div hidden>a<br>b<hr><input><meta><link></div>after"
    assert html_to_text(html) == "after"


def test_keeps_visible_text_and_paragraph_breaks():
    assert html_to_text("<p>one</p><p>two</p><div>three</div>") == "one\ntwo\nthree"


def test_truncates_to_limit():
    assert html_to_text("<p>" + "x" * 50 + "</p>", limit=10) == "x" * 10
    assert textsafe.TEXT_LIMIT == 20_000


def test_extract_hrefs_dedupes_and_filters_schemes():
    html = (
        '<a href=" https://a.example/x ">1</a><a href="http://b.example">2</a>'
        '<a href="https://a.example/x">3</a><a href="javascript:alert(1)">4</a>'
        '<a href="mailto:x@y.z">5</a><a href="data:text/html,hi">6</a><a>7</a>'
    )
    assert extract_hrefs(html) == ["https://a.example/x", "http://b.example"]


def test_unclosed_hidden_tag_does_not_leak_following_text():
    html = "<p>before</p><div><span hidden>secret<p>more</div><p>after</p>"
    out = html_to_text(html)
    assert "secret" not in out
    assert "more" not in out
    assert "before" in out


def test_self_closing_hidden_non_void_tag_still_hides():
    out = html_to_text('<span style="display:none"/>SECRET</span>after')
    assert "SECRET" not in out
    assert out == "after"


def test_self_closing_script_still_hides():
    out = html_to_text("<script src=x />SECRET2</script>after")
    assert "SECRET2" not in out
    assert out == "after"


def test_misnested_end_tag_does_not_unwind_hidden():
    out = html_to_text("<b><div hidden>x</b>SECRET3</div>after")
    assert "SECRET3" not in out
    assert out == "after"


def test_css_comment_and_important_in_style():
    assert html_to_text('<span style="display:/**/none">a</span>ok') == "ok"
    assert html_to_text('<span style="display:none !important">a</span>ok') == "ok"


def test_head_and_title_dropped():
    assert html_to_text("<html><head><title>T</title></head><body>hi</body></html>") == "hi"


def test_extract_hrefs_ignores_hidden_and_dropped():
    html = (
        '<a href="https://ok.example">x</a><div hidden><a href="https://no.example">y</a></div>'
        '<a hidden href="https://no2.example">z</a><template><a href="https://no3.example">w</a></template>'
    )
    assert extract_hrefs(html) == ["https://ok.example"]
