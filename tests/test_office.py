import io
import zipfile

import pytest

from school_compass.office import OfficeError, office_to_text
from school_compass.textsafe import TEXT_LIMIT

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"


def make_zip(files: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def docx(*paragraphs: str) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    return make_zip({"word/document.xml": f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'})


def test_docx_paragraph_text():
    text = office_to_text(docx("Sports day", "Bring a hat"), ".docx")
    assert text.splitlines() == ["Sports day", "Bring a hat"]


def test_xlsx_shared_strings_and_cells_by_row():
    shared = f'<sst xmlns="{S}"><si><t>Name</t></si><si><t>Date</t></si><si><t>Trip</t></si></sst>'
    sheet = (
        f'<worksheet xmlns="{S}"><sheetData>'
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2"><v>45000</v></c></row>'
        "</sheetData></worksheet>"
    )
    data = make_zip({"xl/sharedStrings.xml": shared, "xl/worksheets/sheet1.xml": sheet})
    lines = office_to_text(data, ".xlsx").splitlines()
    assert lines == ["Name\tDate", "Trip\t45000"]


def test_pptx_slide_text_in_slide_order():
    def slide(t):
        return f'<p:sld xmlns:p="p" xmlns:a="{A}"><a:p><a:r><a:t>{t}</a:t></a:r></a:p></p:sld>'

    data = make_zip({"ppt/slides/slide10.xml": slide("ten"), "ppt/slides/slide2.xml": slide("two"), "ppt/slides/slide1.xml": slide("one")})
    assert office_to_text(data, ".pptx").splitlines() == ["one", "two", "ten"]


@pytest.mark.parametrize("ext", [".docm", ".xlsm", ".pptm", ".doc", ".xls", ".ppt", ".txt", ""])
def test_rejects_macro_and_legacy_extensions(ext):
    with pytest.raises(OfficeError):
        office_to_text(docx("x"), ext)


def test_extension_is_case_insensitive():
    assert office_to_text(docx("hi"), ".DOCX") == "hi"


def test_rejects_zip_over_uncompressed_cap():
    data = make_zip({"word/document.xml": b"\0" * (25 * 1024 * 1024)})
    assert len(data) < 1024 * 1024
    with pytest.raises(OfficeError):
        office_to_text(data, ".docx")


def test_rejects_too_many_entries():
    data = make_zip({f"f{i}.txt": "x" for i in range(1001)} | {"word/document.xml": "<a/>"})
    with pytest.raises(OfficeError):
        office_to_text(data, ".docx")


def test_rejects_lying_declared_size(monkeypatch):
    data = make_zip({"word/document.xml": b"<a>" + b"x" * (21 * 1024 * 1024) + b"</a>"})
    real = zipfile.ZipFile.infolist

    def liar(self):
        infos = real(self)
        for i in infos:
            i.file_size = 10
        return infos

    monkeypatch.setattr(zipfile.ZipFile, "infolist", liar)
    with pytest.raises(OfficeError):
        office_to_text(data, ".docx")


def test_rejects_doctype_entity_expansion():
    xml = (
        '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
        '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
        f'<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>&lol2;</w:t></w:r></w:p></w:body></w:document>'
    )
    with pytest.raises(OfficeError):
        office_to_text(make_zip({"word/document.xml": xml}), ".docx")


def test_rejects_lowercase_doctype_and_utf16():
    for xml in (b"<!doctype x><a/>", "<!DOCTYPE x><a/>".encode("utf-16")):
        with pytest.raises(OfficeError):
            office_to_text(make_zip({"word/document.xml": xml}), ".docx")


def test_rejects_not_a_zip():
    with pytest.raises(OfficeError):
        office_to_text(b"definitely not a zip", ".docx")


def test_rejects_missing_main_part():
    with pytest.raises(OfficeError):
        office_to_text(make_zip({"other.xml": "<a/>"}), ".docx")


def test_output_truncated():
    text = office_to_text(docx("a" * (TEXT_LIMIT + 5000)), ".docx")
    assert len(text) == TEXT_LIMIT


def test_shared_string_amplification_is_bounded():
    import time

    big = "A" * 100_000
    shared = f'<sst xmlns="{S}"><si><t>{big}</t></si></sst>'
    cells = "".join('<c t="s"><v>0</v></c>' for _ in range(1000))
    sheet = f'<worksheet xmlns="{S}"><sheetData><row>{cells}</row></sheetData></worksheet>'
    data = make_zip({"xl/sharedStrings.xml": shared, "xl/worksheets/sheet1.xml": sheet})
    start = time.monotonic()
    text = office_to_text(data, ".xlsx")
    assert time.monotonic() - start < 2
    assert len(text) == TEXT_LIMIT


def test_nested_paragraphs_are_linear():
    import time

    n = 20_000
    xml = f'<w:document xmlns:w="{W}">' + "<w:p>" * n + "<w:r><w:t>deep</w:t></w:r>" + "</w:p>" * n + "</w:document>"
    start = time.monotonic()
    text = office_to_text(make_zip({"word/document.xml": xml}), ".docx")
    assert time.monotonic() - start < 2
    assert len(text) <= TEXT_LIMIT


def test_rejects_oversized_xml_entry():
    xml = f'<w:document xmlns:w="{W}"><w:p><w:t>' + "a" * (6 * 1024 * 1024) + "</w:t></w:p></w:document>"
    with pytest.raises(OfficeError):
        office_to_text(make_zip({"word/document.xml": xml}), ".docx")
