import io
import zipfile
from datetime import date, datetime, timezone
from email.message import EmailMessage
from pathlib import Path

import pytest

from school_compass.mailbox import Email, Mailbox, parse_email

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_plain_text(tmp_path):
    email = parse_email((FIXTURES / "plain.eml").read_bytes(), "uid-1", tmp_path)
    assert email.message_id == "<plain-1@school.org>"
    assert email.subject == "Sports day next week"
    assert email.sender == "School Office <office@school.org>"
    assert email.date.astimezone(timezone.utc) == datetime(2026, 9, 3, 12, 39, 34, tzinfo=timezone.utc)
    assert "Saturday 20 September" in email.body
    assert email.attachments == ()
    assert email.attachment_dir == tmp_path


def test_parse_html_only_strips_tags_scripts_and_styles(tmp_path):
    email = parse_email((FIXTURES / "html_only.eml").read_bytes(), "uid-2", tmp_path)
    assert "Friday 30 October" in email.body
    assert "<b>" not in email.body
    assert "alert" not in email.body
    assert "color:red" not in email.body


def test_parse_saves_pdf_and_drops_other_attachments(tmp_path):
    email = parse_email((FIXTURES / "with_pdf.eml").read_bytes(), "uid-3", tmp_path)
    assert len(email.attachments) == 1
    att = email.attachments[0]
    assert att.filename == "Trip Letter.pdf"
    assert att.path == tmp_path / "Trip Letter.pdf"
    assert att.path.read_bytes().startswith(b"%PDF")
    assert not (tmp_path.parent / "evil.exe").exists()
    assert list(tmp_path.iterdir()) == [att.path]


def test_missing_message_id_uses_fallback(tmp_path):
    raw = b"From: a@b\nSubject: x\nDate: Wed, 3 Sep 2026 13:39:34 +0100\n\nbody"
    email = parse_email(raw, "School-Compass:77", tmp_path)
    assert email.message_id == "School-Compass:77"


class FakeImap:
    """Minimal stand-in for imaplib.IMAP4_SSL covering what Mailbox uses."""

    def __init__(self, host, port):
        self.host, self.port = host, port
        self.calls = []
        self.messages = {}

    def login(self, user, password):
        self.calls.append(("login", user, password))
        return "OK", [b"ok"]

    def select(self, mailbox, readonly=False):
        self.calls.append(("select", mailbox, readonly))
        return "OK", [b"3"]

    def uid(self, command, *args):
        self.calls.append(("uid", command) + args)
        if command == "SEARCH":
            return "OK", [b" ".join(str(u).encode() for u in sorted(self.messages))]
        if command == "FETCH":
            uid = int(args[0])
            raw = self.messages[uid]
            if "HEADER.FIELDS" in args[1]:
                header = raw.split(b"\n\n")[0]
                mid = [l for l in header.split(b"\n") if l.lower().startswith(b"message-id")]
                return "OK", [(b"x", b"\n".join(mid) + b"\r\n\r\n"), b")"]
            return "OK", [(b"x", raw), b")"]
        raise AssertionError(command)

    def logout(self):
        self.calls.append(("logout",))
        return "BYE", [b""]


def test_fetch_new_returns_unprocessed_oldest_first_without_marking_read(tmp_path):
    fake_holder = {}

    def factory(host, port):
        fake = FakeImap(host, port)
        fake.messages = {
            10: (FIXTURES / "plain.eml").read_bytes(),
            11: (FIXTURES / "html_only.eml").read_bytes(),
            12: (FIXTURES / "with_pdf.eml").read_bytes(),
        }
        fake_holder["fake"] = fake
        return fake

    mailbox = Mailbox("imap.gmail.com", "me@gmail.com", "pw", ("School-Compass",),
                      client_factory=factory)
    emails = mailbox.fetch_new(date(2026, 9, 3), lambda mid: mid == "<html-1@nursery.org>",
                               tmp_path / "att")
    fake = fake_holder["fake"]

    assert [e.message_id for e in emails] == ["<plain-1@school.org>", "<pdf-1@school.org>"]
    assert [e.label for e in emails] == ["School-Compass", "School-Compass"]
    assert ("login", "me@gmail.com", "pw") in fake.calls
    assert ("select", '"School-Compass"', True) in fake.calls
    assert ("uid", "SEARCH", None, "SINCE", "03-Sep-2026") in fake.calls
    fetches = [c for c in fake.calls if len(c) > 1 and c[1] == "FETCH"]
    assert all("PEEK" in c[3] for c in fetches)
    assert not any(c[2] == "11" and "PEEK[]" in c[3] for c in fetches)
    assert emails[1].attachments[0].path.exists()
    assert emails[1].attachment_dir.parent == tmp_path / "att"
    assert fake.calls[-1] == ("logout",)


def test_fetch_new_logs_out_on_error(tmp_path):
    class Broken(FakeImap):
        def select(self, mailbox, readonly=False):
            raise RuntimeError("no such folder")

    holder = {}

    def factory(host, port):
        holder["fake"] = Broken(host, port)
        return holder["fake"]

    mailbox = Mailbox("h", "u", "p", ("L",), client_factory=factory)
    try:
        mailbox.fetch_new(date(2026, 9, 3), lambda mid: False, tmp_path)
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected RuntimeError")
    assert holder["fake"].calls[-1] == ("logout",)


def test_octet_stream_pdf_is_kept_by_extension(tmp_path):
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = "office@school.org"
    msg["Subject"] = "Letter"
    msg["Date"] = "Thu, 3 Sep 2026 13:39:34 +0100"
    msg["Message-ID"] = "<octet-1@school.org>"
    msg.set_content("See attached.")
    msg.add_attachment(b"%PDF-1.4 fake", maintype="application", subtype="octet-stream",
                       filename="Welcome Back Letter - September 2026.pdf")
    msg.add_attachment(b"MZ", maintype="application", subtype="octet-stream",
                       filename="setup.exe")
    email = parse_email(msg.as_bytes(), "uid-9", tmp_path)
    assert [a.filename for a in email.attachments] == ["Welcome Back Letter - September 2026.pdf"]


def test_fetch_new_walks_every_label_and_dedupes_across_them(tmp_path):
    class MultiLabel(FakeImap):
        def __init__(self, host, port):
            super().__init__(host, port)
            self.folders = {
                '"School-Compass"': {10: (FIXTURES / "plain.eml").read_bytes()},
                '"Beavers"': {20: (FIXTURES / "plain.eml").read_bytes(),
                              21: (FIXTURES / "html_only.eml").read_bytes()},
            }

        def select(self, mailbox, readonly=False):
            self.messages = self.folders[mailbox]
            return super().select(mailbox, readonly)

    holder = {}

    def factory(host, port):
        holder["fake"] = MultiLabel(host, port)
        return holder["fake"]

    mailbox = Mailbox("h", "u", "p", ("School-Compass", "Beavers"), client_factory=factory)
    emails = mailbox.fetch_new(date(2026, 9, 3), lambda mid: False, tmp_path)
    assert [e.message_id for e in emails] == ["<plain-1@school.org>", "<html-1@nursery.org>"]
    assert [e.label for e in emails] == ["School-Compass", "Beavers"]
    selects = [c[1] for c in holder["fake"].calls if c[0] == "select"]
    assert selects == ['"School-Compass"', '"Beavers"']
    assert holder["fake"].calls.count(("logout",)) == 1

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _docx(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", f'<w:document xmlns:w="{W_NS}"><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>')
    return buf.getvalue()


def _msg(body="hello", html=None, attachments=(), headers=()):
    m = EmailMessage()
    m["From"] = "a@b"
    m["Subject"] = "s"
    m["Message-ID"] = "<m@x>"
    for k, v in headers:
        m[k] = v
    m.set_content(body)
    if html is not None:
        m.add_alternative(html, subtype="html")
    for name, data, ctype in attachments:
        maintype, subtype = ctype.split("/")
        m.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return m.as_bytes()


def test_docx_attachment_saved_and_text_sidecar_created(tmp_path):
    raw = _msg(attachments=[("Trip.DOCX", _docx("Bring a hat"), "application/octet-stream")])
    e = parse_email(raw, "u", tmp_path)
    by_name = {a.filename: a for a in e.attachments}
    assert set(by_name) == {"Trip.DOCX", "Trip.DOCX.txt"}
    assert by_name["Trip.DOCX"].forward is True
    assert by_name["Trip.DOCX"].path.read_bytes() == _docx("Bring a hat")
    assert by_name["Trip.DOCX.txt"].forward is False
    assert by_name["Trip.DOCX.txt"].path.read_text() == "Bring a hat"


def test_sidecar_does_not_overwrite_colliding_attachment(tmp_path):
    raw = _msg(attachments=[
        ("a.docx.txt", b"keep me", "application/pdf"),
        ("a.docx", _docx("x"), "application/octet-stream"),
    ])
    e = parse_email(raw, "u", tmp_path)
    paths = [a.path for a in e.attachments]
    assert len(set(paths)) == len(paths) == 3
    assert (tmp_path / "a.docx.txt").read_bytes() == b"keep me"


def test_macro_docm_skipped(tmp_path):
    raw = _msg(attachments=[("m.docm", _docx("x"), "application/octet-stream"), ("old.doc", b"x", "application/msword")])
    e = parse_email(raw, "u", tmp_path)
    assert e.attachments == ()
    assert not tmp_path.exists() or list(tmp_path.iterdir()) == []


def test_corrupt_docx_skipped_email_still_parsed(tmp_path):
    raw = _msg(body="still here", attachments=[("bad.docx", b"not a zip", "application/octet-stream")])
    e = parse_email(raw, "u", tmp_path)
    assert e.attachments == ()
    assert e.body == "still here"
    assert not (tmp_path / "bad.docx").exists()


def test_html_links_extracted_from_html_part(tmp_path):
    raw = _msg(html='<p><a href="https://a.example/x">x</a> <a href="mailto:z@z">m</a> <a href="https://b.example/">b</a></p>')
    e = parse_email(raw, "u", tmp_path)
    assert e.html_links == ("https://a.example/x", "https://b.example/")


def test_plain_text_urls_in_body_are_also_candidates(tmp_path):
    raw = _msg(body="See https://p.example/doc, and (https://q.example/a).", html='<a href="https://h.example/">h</a> <a href="https://p.example/doc">d</a>')
    e = parse_email(raw, "u", tmp_path)
    assert e.html_links == ("https://h.example/", "https://p.example/doc", "https://q.example/a")


def test_plain_only_urls(tmp_path):
    e = parse_email(_msg(body="go https://p.example/x!"), "u", tmp_path)
    assert e.html_links == ("https://p.example/x",)


def test_auth_results_ignores_sender_injected_header(tmp_path):
    raw = _msg(headers=[
        ("Authentication-Results", "evil.example; dmarc=pass"),
        ("Authentication-Results", "mx.google.com.evil.example; dmarc=pass"),
    ])
    assert parse_email(raw, "u", tmp_path).auth_results == ""
    assert parse_email(_msg(), "u", tmp_path).auth_results == ""


@pytest.mark.parametrize("ext", [".docm", ".xlsm", ".pptm", ".doc", ".xls", ".ppt", ".DOCM"])
@pytest.mark.parametrize("ctype", ["application/pdf", "image/png"])
def test_denied_extension_skipped_despite_lying_ctype(tmp_path, ext, ctype):
    raw = _msg(attachments=[(f"evil{ext}", b"%PDF-1.4 x", ctype)])
    e = parse_email(raw, "u", tmp_path)
    assert e.attachments == ()
    assert not tmp_path.exists() or list(tmp_path.iterdir()) == []


def test_trailing_space_docx_name_resolves_to_docx(tmp_path):
    e = parse_email(_msg(attachments=[("x.docx ", _docx("hi"), "application/octet-stream")]), "u", tmp_path)
    assert [a.filename for a in e.attachments] == ["x.docx", "x.docx.txt"]


def test_trailing_space_docm_denied(tmp_path):
    e = parse_email(_msg(attachments=[("x.docm ", b"x", "application/pdf")]), "u", tmp_path)
    assert e.attachments == ()


def test_html_links_capped_and_hostless_dropped(tmp_path):
    anchors = "".join(f'<a href="https://h.example/{i}">x</a>' for i in range(500))
    raw = _msg(body="http:// " + " ".join(f"https://p.example/{i}" for i in range(500)), html="<a href=\"http://\">n</a>" + anchors)
    e = parse_email(raw, "u", tmp_path)
    assert len(e.html_links) == 100
    assert all("h.example" in u for u in e.html_links)
    assert not any(u == "http://" for u in e.html_links)


def test_hostless_urls_filtered_in_plain(tmp_path):
    e = parse_email(_msg(body="x http:// y https://ok.example/"), "u", tmp_path)
    assert e.html_links == ("https://ok.example/",)


def test_overlong_docx_name_truncated_and_saved(tmp_path):
    name = "a" * 300 + ".docx"
    e = parse_email(_msg(attachments=[(name, _docx("hi"), "application/octet-stream")]), "u", tmp_path)
    assert len(e.attachments) == 2
    for a in e.attachments:
        assert len(a.filename.encode()) <= 200
        assert a.path.exists()
    assert e.attachments[0].filename.endswith(".docx")
    assert e.attachments[1].filename == e.attachments[0].filename + ".txt"


def test_unexpected_office_converter_error_skips_attachment(tmp_path, monkeypatch):
    def boom(data, ext):
        raise RuntimeError("hostile")
    monkeypatch.setattr("school_compass.mailbox.office_to_text", boom)
    e = parse_email(_msg(body="ok", attachments=[("a.docx", _docx("x"), "application/octet-stream")]), "u", tmp_path)
    assert e.attachments == ()
    assert e.body == "ok"


def _bad_charset_html_msg() -> bytes:
    return (
        b"From: a@b\r\nSubject: s\r\nMessage-ID: <bad-cs@x>\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: multipart/alternative; boundary=BB\r\n\r\n"
        b"--BB\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nplain wins\r\n"
        b"--BB\r\nContent-Type: text/html; charset=x-nope\r\n\r\n"
        b"<a href=\"https://h.example/\">h</a>\r\n"
        b"--BB--\r\n"
    )


def test_html_part_with_unknown_charset_still_parses(tmp_path):
    e = parse_email(_bad_charset_html_msg(), "u", tmp_path)
    assert e.body == "plain wins"
    assert e.html_links == ()


def test_html_only_part_with_unknown_charset_does_not_raise(tmp_path):
    raw = (b"From: a@b\r\nSubject: s\r\nMIME-Version: 1.0\r\n"
           b"Content-Type: text/html; charset=x-nope\r\n\r\n<p>hello there</p>\r\n")
    e = parse_email(raw, "u", tmp_path)
    assert "hello there" in e.body


def test_fetch_new_skips_unparseable_message_and_removes_its_dir(tmp_path, monkeypatch):
    import school_compass.mailbox as mailbox_mod

    real = mailbox_mod.parse_email

    def flaky(raw, fallback_id, attachment_dir, label=""):
        parsed = real(raw, fallback_id, attachment_dir, label)
        if parsed.message_id == "<pdf-1@school.org>":
            assert attachment_dir.exists()
            raise LookupError("unknown encoding: x-nope")
        return parsed

    monkeypatch.setattr(mailbox_mod, "parse_email", flaky)

    def factory(host, port):
        fake = FakeImap(host, port)
        fake.messages = {
            10: (FIXTURES / "plain.eml").read_bytes(),
            12: (FIXTURES / "with_pdf.eml").read_bytes(),
            13: (FIXTURES / "html_only.eml").read_bytes(),
        }
        return fake

    root = tmp_path / "att"
    emails = Mailbox("h", "u", "p", ("L",), client_factory=factory).fetch_new(
        date(2026, 9, 3), lambda mid: False, root)
    assert [e.message_id for e in emails] == ["<plain-1@school.org>", "<html-1@nursery.org>"]
    assert not any("pdf-1" in p.name for p in root.iterdir())


def test_auth_results_only_topmost_header_counts(tmp_path):
    raw = _msg(headers=[
        ("Authentication-Results", "evil.example; dmarc=pass"),
        ("Authentication-Results", "mx.google.com; dkim=pass header.i=@school.org"),
    ])
    assert parse_email(raw, "u", tmp_path).auth_results == ""


def test_auth_results_topmost_google_header_used(tmp_path):
    raw = _msg(headers=[
        ("Authentication-Results", "mx.google.com; dkim=pass header.i=@school.org"),
        ("Authentication-Results", "mx.google.com; dmarc=pass header.from=evil.example"),
    ])
    e = parse_email(raw, "u", tmp_path)
    assert e.auth_results == "mx.google.com; dkim=pass header.i=@school.org"


def test_office_sidecar_text_is_cleaned(tmp_path):
    raw = _msg(attachments=[("t.docx", _docx("Bring​ a hat -​-​- end"),
                             "application/octet-stream")])
    e = parse_email(raw, "u", tmp_path)
    sidecar = {a.filename: a for a in e.attachments}["t.docx.txt"]
    text = sidecar.path.read_text()
    assert "​" not in text
    assert "---" not in text
    assert text.startswith("Bring a hat")
