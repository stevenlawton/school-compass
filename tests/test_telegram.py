import pytest

from school_compass.telegram import Telegram, TelegramError, escape, truncate


class FakePost:
    def __init__(self, response=None):
        self.calls = []
        self.response = response or {"ok": True}

    def __call__(self, url, payload):
        self.calls.append((url, payload))
        return self.response


def test_escape_html_specials():
    assert escape("a < b & c > d") == "a &lt; b &amp; c &gt; d"


def test_truncate_adds_ellipsis_only_when_needed():
    assert truncate("short", 10) == "short"
    assert truncate("x" * 20, 10) == "x" * 9 + "…"
    assert len(truncate("x" * 5000)) == 4096


def test_send_note_posts_html_to_chat():
    post = FakePost()
    Telegram("TOK", "42", post=post).send_note("hi <there>")
    url, payload = post.calls[0]
    assert url == "https://api.telegram.org/botTOK/sendMessage"
    assert payload["chat_id"] == "42"
    assert payload["parse_mode"] == "HTML"
    assert payload["text"] == "hi &lt;there&gt;"
    assert payload["disable_web_page_preview"] is True


def test_send_summary_formats_headline_and_bullets():
    post = FakePost()
    Telegram("TOK", "42", post=post).send_summary(
        "PE kit needed Monday", ["Bring kit", "Trip & fun"], "office@school.org", "Week 3 news",
        kids=("Alex", "Sam"), source="School")
    text = post.calls[0][1]["text"]
    assert text.startswith("<b>PE kit needed Monday</b>\n👥 Alex, Sam · School\n\n• Bring kit\n• Trip &amp; fun")
    assert text.endswith("\n\n<i>Week 3 news — office@school.org</i>")


def test_send_event_has_inline_url_button():
    post = FakePost()
    Telegram("TOK", "42", post=post).send_event(
        "Sports day", "Sat 20 Sep, 09:30–11:00", "School field",
        "Bring a hat", "Return slip by Friday", "https://calendar.google.com/x?a=1&b=2",
        source="Week 3 news — School Office <office@school.org>", kids=("Alex", "Sam"),
        organisation="School")
    payload = post.calls[0][1]
    assert payload["text"] == (
        "📅 <b>Sports day</b>\nSat 20 Sep, 09:30–11:00\n📍 School field\n👥 Alex, Sam · School\n\n"
        "Bring a hat\n\n⚠️ Return slip by Friday\n\n"
        "<i>Week 3 news — School Office &lt;office@school.org&gt;</i>")
    assert payload["reply_markup"] == {
        "inline_keyboard": [[{"text": "Add to calendar",
                              "url": "https://calendar.google.com/x?a=1&b=2"}]]}


def test_send_event_omits_missing_optional_lines():
    post = FakePost()
    Telegram("TOK", "42", post=post).send_event("X", "Mon 1 Sep", None, "d", None, "https://u",
                                                source="Subj — a@b")
    assert post.calls[0][1]["text"] == "📅 <b>X</b>\nMon 1 Sep\n\nd\n\n<i>Subj — a@b</i>"


def test_long_text_is_truncated():
    post = FakePost()
    Telegram("TOK", "42", post=post).send_note("y" * 6000)
    assert len(post.calls[0][1]["text"]) == 4096


def test_not_ok_response_raises():
    post = FakePost({"ok": False, "description": "chat not found"})
    with pytest.raises(TelegramError, match="chat not found"):
        Telegram("TOK", "42", post=post).send_note("x")


def test_send_document_uploads_file_with_caption(tmp_path):
    f = tmp_path / "Trip Letter.pdf"
    f.write_bytes(b"%PDF-1.4 fake")
    uploads = []

    def upload(url, fields, filename, data):
        uploads.append((url, fields, filename, data))
        return {"ok": True}

    Telegram("TOK", "42", post=FakePost(), upload=upload).send_document(f, "Trip & letter")
    url, fields, filename, data = uploads[0]
    assert url == "https://api.telegram.org/botTOK/sendDocument"
    assert fields == {"chat_id": "42", "caption": "Trip &amp; letter", "parse_mode": "HTML"}
    assert filename == "Trip Letter.pdf"
    assert data == b"%PDF-1.4 fake"


def test_send_document_not_ok_raises(tmp_path):
    f = tmp_path / "x.pdf"
    f.write_bytes(b"x")

    def upload(url, fields, filename, data):
        return {"ok": False, "description": "file too big"}

    with pytest.raises(TelegramError, match="file too big"):
        Telegram("TOK", "42", post=FakePost(), upload=upload).send_document(f, "c")


def test_encode_multipart_roundtrip():
    from school_compass.telegram import encode_multipart

    body, content_type = encode_multipart({"chat_id": "42"}, "document", "a b.pdf", b"\x00\x01")
    boundary = content_type.split("boundary=")[1]
    assert content_type.startswith("multipart/form-data; boundary=")
    assert f"--{boundary}\r\n".encode() in body
    assert b'name="chat_id"\r\n\r\n42\r\n' in body
    assert b'name="document"; filename="a b.pdf"\r\nContent-Type: application/octet-stream\r\n\r\n\x00\x01\r\n' in body
    assert body.endswith(f"--{boundary}--\r\n".encode())


def test_send_returns_message_id():
    post = FakePost({"ok": True, "result": {"message_id": 99}})
    assert Telegram("TOK", "42", post=post).send_note("x") == 99


def test_send_fact_has_thumbs_buttons():
    post = FakePost({"ok": True, "result": {"message_id": 5}})
    mid = Telegram("TOK", "42", post=post).send_fact("Alex", "Class: 4B", 17)
    payload = post.calls[0][1]
    assert mid == 5
    assert payload["text"] == "🧠 Learned about <b>Alex</b>: Class: 4B"
    assert payload["reply_markup"] == {"inline_keyboard": [[
        {"text": "👍 Keep", "callback_data": "fact:ok:17"},
        {"text": "👎 Wrong", "callback_data": "fact:no:17"},
    ]]}


def test_send_fact_names_the_replaced_fact_escaped_and_capped():
    post = FakePost({"ok": True, "result": {"message_id": 5}})
    Telegram("TOK", "42", post=post).send_fact("Alex", "Class name: Oak", 17, replaces="Class name: <b>Cedar</b>")
    assert post.calls[0][1]["text"] == ("🧠 Learned about <b>Alex</b>: Class name: Oak\n"
                                        "Replaces: Class name: &lt;b&gt;Cedar&lt;/b&gt;")
    Telegram("TOK", "42", post=post).send_fact("Alex", "x", 18, replaces="a" * 500)
    last = post.calls[1][1]["text"].split("\n")[-1]
    assert last == "Replaces: " + "a" * 299 + "…"
    Telegram("TOK", "42", post=post).send_fact("Alex", "x", 19, replaces=None)
    assert "Replaces" not in post.calls[2][1]["text"]


def test_get_updates_uses_offset_and_long_poll():
    seen = {}

    def get(url, params):
        seen["url"], seen["params"] = url, params
        return {"ok": True, "result": [{"update_id": 7}]}

    updates = Telegram("TOK", "42", get=get).get_updates(offset=6, timeout=30)
    assert seen["url"] == "https://api.telegram.org/botTOK/getUpdates"
    assert seen["params"] == {"offset": 6, "timeout": 30, "allowed_updates": ["message", "callback_query"]}
    assert updates == [{"update_id": 7}]


def test_answer_callback_and_clear_buttons():
    post = FakePost()
    t = Telegram("TOK", "42", post=post)
    t.answer_callback("cb1", "Kept")
    t.clear_buttons(123)
    assert post.calls[0] == ("https://api.telegram.org/botTOK/answerCallbackQuery",
                             {"callback_query_id": "cb1", "text": "Kept"})
    assert post.calls[1] == ("https://api.telegram.org/botTOK/editMessageReplyMarkup",
                             {"chat_id": "42", "message_id": 123, "reply_markup": {"inline_keyboard": []}})


def test_set_commands_posts_menu():
    post = FakePost()
    Telegram("TOK", "42", post=post).set_commands([("help", "Show commands"), ("run", "Check now")])
    assert post.calls[0] == ("https://api.telegram.org/botTOK/setMyCommands",
                             {"commands": [{"command": "help", "description": "Show commands"},
                                           {"command": "run", "description": "Check now"}]})


def _balanced(text):
    import re
    stack = []
    for m in re.finditer(r"<(/?)([a-z]+)[^>]*>", text):
        if m.group(1):
            assert stack and stack[-1] == m.group(2), text[-200:]
            stack.pop()
        else:
            stack.append(m.group(2))
    assert stack == [], stack
    stripped = re.sub(r"<[^>]*>", "", text)
    assert "<" not in stripped and ">" not in stripped
    for m in re.finditer(r"&", stripped):
        assert re.match(r"&(?:amp|lt|gt|quot|#\d+);", stripped[m.start():]), stripped[m.start():m.start() + 10]


def test_truncate_never_cuts_inside_a_tag_or_entity_and_recloses():
    text = "<b>" + "x" * 4085 + "&amp;&lt;" + "</b>" + "<i>tail</i>"
    for limit in range(4080, 4100):
        out = truncate(text, limit)
        assert len(out) <= limit
        _balanced(out)
    out = truncate("<i>" + "&amp;" * 2000 + "</i>", 4096)
    assert len(out) <= 4096
    _balanced(out)


def test_send_event_with_huge_details_is_valid_and_capped():
    post = FakePost()
    Telegram("TOK", "42", post=post).send_event(
        "T" * 500, "Mon 1 Sep", "L&" * 400, "<d>&" * 5000, "A&" * 500, "https://u",
        source=("S&" * 500) + " — " + ("x<" * 500), kids=("Alex",), organisation="School")
    text = post.calls[0][1]["text"]
    assert len(text) <= 4096
    _balanced(text)
    assert "&lt;d&gt;&amp;" * 149 in text
    assert "&lt;d&gt;&amp;" * 151 not in text


def test_send_summary_caps_bullets_subject_and_sender():
    post = FakePost()
    Telegram("TOK", "42", post=post).send_summary(
        "H", [f"b{i}" for i in range(9)], "s<" * 500, "j&" * 500)
    text = post.calls[0][1]["text"]
    assert "• b4" in text and "• b5" not in text
    assert len(text) < 1200
    _balanced(text)


def test_send_document_caption_capped_before_escaping(tmp_path):
    f = tmp_path / "x.pdf"
    f.write_bytes(b"x")
    uploads = []

    def upload(url, fields, filename, data):
        uploads.append(fields)
        return {"ok": True}

    Telegram("TOK", "42", post=FakePost(), upload=upload).send_document(f, "&" * 2000)
    caption = uploads[0]["caption"]
    assert caption.count("&amp;") <= 200
    _balanced(caption)
