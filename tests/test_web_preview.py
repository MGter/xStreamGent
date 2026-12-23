"""Web 端常见文件查看器单元测试：类型识别、安全响应头、压缩包清单、LibreOffice 转 PDF。"""

from __future__ import annotations

import io
import tarfile
import zipfile
from pathlib import Path

import pytest

from xsgent.web.preview import (
    OfficePdfCache,
    PreviewError,
    find_libreoffice,
    inline_response_meta,
    list_archive,
    preview_kind,
)


def make_minimal_docx(path: Path, text: str = "Hello DOCX") -> None:
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
        'relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.'
        'openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", document)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("report.xlsx", "spreadsheet"),
        ("data.XLSM", "spreadsheet"),
        ("old.xls", "spreadsheet"),
        ("sheet.ods", "spreadsheet"),
        ("table.csv", "csv"),
        ("table.tsv", "csv"),
        ("doc.docx", "docx"),
        ("legacy.doc", "office"),
        ("deck.pptx", "pptx"),
        ("legacy.ppt", "office"),
        ("notes.odt", "office"),
        ("paper.pdf", "pdf"),
        ("pic.png", "image"),
        ("photo.jpeg", "image"),
        ("vec.svg", "svg"),
        ("sound.mp3", "audio"),
        ("clip.mp4", "video"),
        ("page.html", "html"),
        ("readme.md", "markdown"),
        ("pkg.zip", "archive"),
        ("pkg.whl", "archive"),
        ("bundle.tar.gz", "archive"),
        ("bundle.tgz", "archive"),
        ("main.py", None),
        ("blob.bin", None),
    ],
)
def test_preview_kind_classification(name: str, expected: str | None) -> None:
    assert preview_kind(Path(name)) == expected


def test_inline_response_meta_security_boundaries() -> None:
    mime, inline, csp = inline_response_meta(Path("doc.pdf"))
    assert mime == "application/pdf" and inline and csp is not None
    assert "frame-ancestors 'self'" in csp

    mime, inline, csp = inline_response_meta(Path("evil.svg"))
    assert mime == "image/svg+xml" and inline and csp is not None
    assert "sandbox" in csp and "default-src 'none'" in csp

    mime, inline, csp = inline_response_meta(Path("evil.html"))
    assert mime.startswith("text/html") and inline and csp is not None
    assert "sandbox" in csp and "default-src 'none'" in csp

    mime, inline, csp = inline_response_meta(Path("data.xlsx"))
    assert mime == "application/octet-stream" and not inline and csp is None

    mime, inline, csp = inline_response_meta(Path("run.js"))
    assert mime == "application/octet-stream" and not inline and csp is None


def test_list_archive_zip_and_tar_and_error(tmp_path: Path) -> None:
    zip_path = tmp_path / "sample.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("dir/", b"")
        zf.writestr("dir/hello.txt", b"hello world" * 10)
    info = list_archive(zip_path)
    assert info["totalEntries"] == 2
    assert info["totalSize"] == 110
    assert not info["truncated"]
    assert info["entries"][1]["name"] == "dir/hello.txt"

    tar_path = tmp_path / "sample.tar.gz"
    payload = b"tar content"
    with tarfile.open(tar_path, "w:gz") as tf:
        member = tarfile.TarInfo("inside.txt")
        member.size = len(payload)
        tf.addfile(member, io.BytesIO(payload))
    tinfo = list_archive(tar_path)
    assert tinfo["totalEntries"] == 1
    assert tinfo["totalSize"] == len(payload)
    assert tinfo["entries"][0]["name"] == "inside.txt"

    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip")
    with pytest.raises(PreviewError):
        list_archive(bad)


@pytest.mark.skipif(find_libreoffice() is None, reason="未安装 LibreOffice")
async def test_office_pdf_cache_converts_and_reuses(tmp_path: Path) -> None:
    docx = tmp_path / "hello.docx"
    make_minimal_docx(docx, "Cache Test")
    cache = OfficePdfCache()
    first: Path | None = None
    try:
        stat = docx.stat()
        first = await cache.convert(docx, stat.st_mtime_ns, stat.st_size)
        assert first.is_file() and first.read_bytes().startswith(b"%PDF-")
        second = await cache.convert(docx, stat.st_mtime_ns, stat.st_size)
        assert second == first
        with pytest.raises(PreviewError):
            txt = tmp_path / "a.txt"
            txt.write_text("hi")
            await cache.convert(txt, txt.stat().st_mtime_ns, txt.stat().st_size)
    finally:
        cache.close()
        assert first is None or not first.exists()
