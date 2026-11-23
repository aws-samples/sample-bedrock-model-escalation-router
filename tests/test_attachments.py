"""Unit tests for agent/attachments.py (E9). No AWS calls; stdlib unittest only.

Run from router-service/:   .venv/bin/python -m unittest discover -s tests -v
"""

import base64
import io
import os
import sys
import unittest
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))

import attachments as att  # noqa: E402
from attachments import AttachmentError  # noqa: E402

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def item(name: str, data: bytes) -> dict:
    return {"name": name, "data_b64": b64(data)}


def make_pdf(pages: list) -> bytes:
    """Minimal valid PDF, one page per string (empty string = page with no text layer)."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None,
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for text in pages:
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode() if text else b""
        objs.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
        content_id = len(objs)
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                    f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"

    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for i, o in enumerate(objs, start=1):
        offsets.append(out.tell())
        body = o if isinstance(o, bytes) else o.encode()
        out.write(f"{i} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def make_docx(body_xml: str = None, raw_document_xml: bytes = None) -> bytes:
    if raw_document_xml is None:
        raw_document_xml = (f'<?xml version="1.0" encoding="UTF-8"?>'
                            f'<w:document xmlns:w="{W_NS}"><w:body>{body_xml}</w:body></w:document>').encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", raw_document_xml)
    return buf.getvalue()


def para(text: str) -> str:
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


class TextTests(unittest.TestCase):
    def test_plain_text(self):
        [d] = att.prepare([item("notes.md", b"# Title\r\n\r\n\r\n\r\nBody line   \n")])
        self.assertEqual(d.type, "text")
        self.assertEqual(d.text, "# Title\n\nBody line")
        self.assertIsNone(d.pages)
        self.assertEqual(d.tokens, att.estimate_tokens(d.text))

    def test_utf8_bom_and_csv(self):
        [d] = att.prepare([item("data.csv", "\ufeffregion,growth\nwest,12\n".encode("utf-8"))])
        self.assertEqual(d.text, "region,growth\nwest,12")

    def test_type_detected_from_bytes_not_name(self):
        [d] = att.prepare([item("report.pdf", b"actually just text")])
        self.assertEqual(d.type, "text")


class PdfTests(unittest.TestCase):
    def test_pdf_text_and_pages(self):
        [d] = att.prepare([item("contract.pdf", make_pdf(["Clause one", "Clause two"]))])
        self.assertEqual(d.type, "pdf")
        self.assertEqual(d.pages, 2)
        self.assertIn("Clause one", d.text)
        self.assertIn("Clause two", d.text)

    def test_pdf_without_text_layer(self):
        with self.assertRaisesRegex(AttachmentError, "no extractable text.*scanned"):
            att.prepare([item("scan.pdf", make_pdf(["", ""]))])

    def test_damaged_pdf(self):
        with self.assertRaisesRegex(AttachmentError, "could not be read"):
            att.prepare([item("bad.pdf", b"%PDF-1.4\ngarbage")])

    def test_pdf_stops_early_over_token_cap(self):
        pdf = make_pdf(["word " * 200] * 50)
        with self.assertRaisesRegex(AttachmentError, r"tokens \(estimated\); the limit is 100"):
            att.prepare([item("big.pdf", pdf)], max_tokens=100)


class DocxTests(unittest.TestCase):
    def test_paragraphs_and_tables(self):
        body = (para("Heading") + para("Second para")
                + "<w:tbl><w:tr><w:tc>" + para("A1") + "</w:tc><w:tc>" + para("B1") + "</w:tc></w:tr></w:tbl>")
        [d] = att.prepare([item("memo.docx", make_docx(body))])
        self.assertEqual(d.type, "docx")
        self.assertEqual(d.text, "Heading\nSecond para\nA1 | B1")

    def test_content_control_wrapped_paragraph(self):
        body = f"<w:sdt><w:sdtContent>{para('Inside control')}</w:sdtContent></w:sdt>"
        [d] = att.prepare([item("form.docx", make_docx(body))])
        self.assertEqual(d.text, "Inside control")

    def test_zip_that_is_not_docx(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("readme.txt", "hi")
        with self.assertRaisesRegex(AttachmentError, "not a .docx"):
            att.prepare([item("archive.zip", buf.getvalue())])

    def test_zip_bomb_rejected(self):
        bomb = make_docx(raw_document_xml=b"<a>" + b" " * (5 * 1024 * 1024) + b"</a>")
        with self.assertRaisesRegex(AttachmentError, "too large when expanded"):
            att.prepare([item("bomb.docx", bomb)])

    def test_empty_docx(self):
        with self.assertRaisesRegex(AttachmentError, "no extractable text"):
            att.prepare([item("empty.docx", make_docx(""))])

    # Hardening (defusedxml): DTDs / entities are rejected regardless of the runtime's expat.
    def test_xxe_docx_rejected(self):
        xxe = (f'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
               f'<w:document xmlns:w="{W_NS}"><w:body>{para("&x;")}</w:body></w:document>').encode()
        with self.assertRaisesRegex(AttachmentError, "disallowed XML"):
            att.prepare([item("xxe.docx", make_docx(raw_document_xml=xxe))])

    def test_billion_laughs_docx_rejected(self):
        ents = '<!ENTITY a0 "lol">' + "".join(f'<!ENTITY a{i} "{("&a" + str(i - 1) + ";") * 10}">' for i in range(1, 10))
        bomb = (f'<?xml version="1.0"?><!DOCTYPE d [{ents}]>'
                f'<w:document xmlns:w="{W_NS}"><w:body>{para("&a9;")}</w:body></w:document>').encode()
        with self.assertRaisesRegex(AttachmentError, "disallowed XML"):
            att.prepare([item("lol.docx", make_docx(raw_document_xml=bomb))])

    def test_dtd_only_docx_rejected(self):
        dtd = (f'<?xml version="1.0"?><!DOCTYPE d SYSTEM "http://example.com/x.dtd">'
               f'<w:document xmlns:w="{W_NS}"><w:body>{para("hi")}</w:body></w:document>').encode()
        with self.assertRaisesRegex(AttachmentError, "disallowed XML"):
            att.prepare([item("dtd.docx", make_docx(raw_document_xml=dtd))])

    def test_damaged_docx_xml_still_reported_as_damaged(self):
        with self.assertRaisesRegex(AttachmentError, "damaged file"):
            att.prepare([item("bad.docx", make_docx(raw_document_xml=b"<w:document><w:body>"))])


class LimitAndInputTests(unittest.TestCase):
    def test_byte_limit_is_total_across_files(self):
        files = [item(f"f{i}.txt", b"x" * 400) for i in range(3)]  # 1200 bytes total
        att.prepare(files[:2], max_total_bytes=1000)                # 800 → ok
        with self.assertRaisesRegex(AttachmentError, "the limit is"):
            att.prepare(files, max_total_bytes=1000)

    def test_token_limit_is_total_across_files(self):
        files = [item("a.txt", b"a" * 240), item("b.txt", b"b" * 240)]  # 80 + 80 tokens
        self.assertEqual(len(att.prepare(files, max_tokens=200)), 2)
        with self.assertRaisesRegex(AttachmentError, "tokens; the limit is 150"):
            att.prepare(files, max_tokens=150)

    def test_unsupported_binary(self):
        with self.assertRaisesRegex(AttachmentError, "unsupported file type"):
            att.prepare([item("photo.png", b"\x89PNG\r\n\x1a\n\x00\x00binary")])

    def test_bad_base64(self):
        with self.assertRaisesRegex(AttachmentError, "not valid base64"):
            att.prepare([{"name": "x.txt", "data_b64": "!!!not-base64!!!"}])

    def test_malformed_items(self):
        with self.assertRaisesRegex(AttachmentError, "must be a list"):
            att.prepare({"name": "x"})
        with self.assertRaisesRegex(AttachmentError, "must be an object"):
            att.prepare([{"name": "x.txt"}])
        with self.assertRaisesRegex(AttachmentError, "is empty"):
            att.prepare([{"name": "x.txt", "data_b64": ""}])

    def test_empty_list(self):
        self.assertEqual(att.prepare([]), [])

    def test_doc_id_stable_and_content_based(self):
        a = att.prepare([item("one.txt", b"same content")])[0]
        b = att.prepare([item("two.txt", b"same content")])[0]
        c = att.prepare([item("one.txt", b"other content")])[0]
        self.assertEqual(a.doc_id, b.doc_id)
        self.assertNotEqual(a.doc_id, c.doc_id)

    def test_loggable_reason_has_no_file_name(self):
        cases = [[item("secret-merger.pdf", b"%PDF-1.4\ngarbage")],
                 [item("secret-merger.pdf", make_pdf([""]))],
                 [item("secret-merger.png", b"\x89PNG\x00")]]
        for files in cases:
            with self.assertRaises(AttachmentError) as cm:
                att.prepare(files)
            self.assertIn("secret-merger", str(cm.exception))      # user sees which file
            self.assertNotIn("secret-merger", cm.exception.reason)  # logs never do

    def test_name_sanitized(self):
        self.assertEqual(att.sanitize_name("C:\\Users\\me\\<evil>\"doc\".pdf"), "evildoc.pdf")
        self.assertEqual(att.sanitize_name("../../etc/passwd"), "passwd")
        self.assertEqual(att.sanitize_name("a\x00b\nc.txt"), "abc.txt")
        self.assertEqual(att.sanitize_name(""), "document")
        self.assertEqual(len(att.sanitize_name("x" * 500)), att.NAME_MAX_LEN)


if __name__ == "__main__":
    unittest.main()
