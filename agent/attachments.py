"""Attachment intake — turn uploaded files into bounded, model-agnostic text (E9).

Extraction happens here, in the agent, so every client (UI, API, SDK) gets identical
handling and the limits are enforced server-side in one place. Documents are reduced
to plain text so any tier / model family can answer them.

Single entry point:
    prepare(attachments) -> list[Document]      raises AttachmentError (user-facing message)

Input items are {"name": str, "data_b64": str}. The file type is detected from the
bytes, never trusted from the name. Supported: PDF (text layer), DOCX, and UTF-8 text
(.txt / .md / .csv / .json).

Limits (config.py): ATTACHMENT_MAX_TOTAL_BYTES across all files (checked before
decoding), and ATTACHMENT_MAX_TOKENS of extracted text across all files — the cap
that keeps attachments from ever overflowing a model's context window. Over a limit
is an error, never a silent truncation. Nothing here logs file content or names.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import logging
import math
import os
import re
import unicodedata
import zipfile
from dataclasses import dataclass

from defusedxml import DefusedXmlException
from defusedxml import ElementTree as SafeElementTree

from config import ATTACHMENT_MAX_TOKENS, ATTACHMENT_MAX_TOTAL_BYTES

# Internal safety guards (not product limits).
CHARS_PER_TOKEN = 3                      # deliberately conservative (English is ~4)
PDF_MAX_PAGES = 2000                     # refuse absurd page counts before parsing
DOCX_MAX_XML_BYTES = 64 * 1024 * 1024    # cap on decompressed word/document.xml
DOCX_MAX_RATIO = 100                     # compression-ratio cap (zip-bomb guard)
NAME_MAX_LEN = 120

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

# pypdf warns on recoverable quirks in malformed PDFs; keep only its errors in the logs.
# Rejections are reported by our own error/log line (agent.run_turn), not by pypdf.
logging.getLogger("pypdf").setLevel(logging.ERROR)


class AttachmentError(Exception):
    """A user-facing reason an attachment was rejected.

    `str(e)` is for the user (may include the file name); `e.reason` is the same
    reason without the file name, safe to log.
    """

    def __init__(self, message: str, reason: str = None):
        super().__init__(message)
        self.reason = reason or message


@dataclass
class Document:
    doc_id: str          # content hash — the same file yields the same id
    name: str            # sanitized display name
    type: str            # "pdf" | "docx" | "text"
    text: str
    pages: int | None    # PDF only
    tokens: int          # estimate (conservative)


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def _k(tokens: int) -> str:
    return f"{tokens / 1000:.0f}K" if tokens >= 1000 else str(tokens)


def sanitize_name(name) -> str:
    """Base name only, no control or delimiter characters, bounded length."""
    name = str(name or "").replace("\\", "/")
    name = os.path.basename(name)
    name = "".join(ch for ch in name if not unicodedata.category(ch).startswith("C") and ch not in '<>"')
    name = name.strip()[:NAME_MAX_LEN]
    return name or "document"


def _tidy(text: str) -> str:
    """Normalize newlines, drop trailing spaces, collapse runs of blank lines."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def detect_type(data: bytes) -> str:
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"PK\x03\x04"):
        return "docx"  # confirmed (or rejected) by _extract_docx
    if b"\x00" not in data:
        try:
            data.decode("utf-8-sig")
            return "text"
        except UnicodeDecodeError:
            pass
    raise AttachmentError("unsupported file type (supported: PDF, DOCX, and UTF-8 text such as .txt/.md/.csv/.json)")


def _extract_text(data: bytes) -> tuple[str, int | None]:
    return _tidy(data.decode("utf-8-sig")), None


def _extract_pdf(data: bytes, budget_tokens: int, limit_tokens: int) -> tuple[str, int | None]:
    from pypdf import PdfReader  # imported lazily: only needed when a PDF arrives

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise AttachmentError("PDF is password-protected")
        total = len(reader.pages)
    except AttachmentError:
        raise
    except Exception:
        raise AttachmentError("PDF could not be read (damaged or password-protected)")
    if total > PDF_MAX_PAGES:
        raise AttachmentError(f"PDF has {total} pages; the maximum is {PDF_MAX_PAGES}")

    parts, chars, budget_chars = [], 0, budget_tokens * CHARS_PER_TOKEN
    for i, page in enumerate(reader.pages, start=1):
        try:
            t = page.extract_text() or ""
        except Exception:
            t = ""
        parts.append(t)
        chars += len(t)
        if chars > budget_chars:
            # Stop early: no point extracting a document that will be rejected.
            est = math.ceil(chars / CHARS_PER_TOKEN / i * total)
            raise AttachmentError(f"attachments are ~{_k(est)} tokens (estimated); the limit is {_k(limit_tokens)}")
    return _tidy("\n\n".join(parts)), total


def _docx_blocks(el, out: list) -> None:
    """Walk body content in document order: paragraphs, tables, and wrappers (e.g. content controls)."""
    for child in el:
        if child.tag == _W + "p":
            out.append(_docx_para(child))
        elif child.tag == _W + "tbl":
            for row in child.iter(_W + "tr"):
                cells = [" ".join(_docx_para(p) for p in tc.iter(_W + "p")).strip() for tc in row.iter(_W + "tc")]
                out.append(" | ".join(cells))
        else:
            _docx_blocks(child, out)


def _docx_para(p) -> str:
    buf = []
    for node in p.iter():
        if node.tag == _W + "t":
            buf.append(node.text or "")
        elif node.tag == _W + "tab":
            buf.append("\t")
        elif node.tag in (_W + "br", _W + "cr"):
            buf.append("\n")
    return "".join(buf)


def _extract_docx(data: bytes) -> tuple[str, int | None]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        info = zf.getinfo("word/document.xml")
    except (zipfile.BadZipFile, KeyError):
        raise AttachmentError("unsupported file type (zip archive that is not a .docx)")
    if info.file_size > DOCX_MAX_XML_BYTES or info.file_size > max(info.compress_size, 1) * DOCX_MAX_RATIO:
        raise AttachmentError("DOCX is too large when expanded")
    # Read with a hard cap: the sizes declared in the zip header can lie.
    with zf.open(info) as f:
        xml = f.read(DOCX_MAX_XML_BYTES + 1)
    if len(xml) > DOCX_MAX_XML_BYTES:
        raise AttachmentError("DOCX is too large when expanded")
    try:
        # defusedxml rejects DTDs, entity declarations and external references outright
        # (XXE, "billion laughs"), independent of the runtime's expat version. A genuine
        # DOCX document.xml contains none of these, so real files parse unchanged.
        root = SafeElementTree.fromstring(xml, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException:
        raise AttachmentError("DOCX contains disallowed XML (DTD or entity declarations)")
    except SafeElementTree.ParseError:  # same exception class as the standard library's
        raise AttachmentError("DOCX could not be read (damaged file)")
    body = root.find(_W + "body")
    out: list = []
    _docx_blocks(body if body is not None else root, out)
    return _tidy("\n".join(out)), None


def _decode(item, index: int) -> tuple[str, bytes]:
    if not isinstance(item, dict) or not isinstance(item.get("data_b64"), str):
        raise AttachmentError(f"attachment {index} must be an object with 'name' and 'data_b64'")
    try:
        data = base64.b64decode("".join(item["data_b64"].split()), validate=True)
    except (binascii.Error, ValueError):
        raise AttachmentError(f"attachment {index} is not valid base64")
    if not data:
        raise AttachmentError(f"attachment {index} is empty")
    return sanitize_name(item.get("name")), data


def prepare(attachments, max_tokens: int = None, max_total_bytes: int = None) -> list:
    """Validate, decode, and extract a turn's attachments into Documents.

    Raises AttachmentError with a user-facing message on any violation. Limits apply
    to the turn's total across all files, not per file.
    """
    max_tokens = max_tokens or ATTACHMENT_MAX_TOKENS
    max_total_bytes = max_total_bytes or ATTACHMENT_MAX_TOTAL_BYTES
    if not isinstance(attachments, list):
        raise AttachmentError("'attachments' must be a list")
    if not attachments:
        return []

    # Byte limit first, from the base64 length — reject before decoding anything.
    approx = sum(len(a.get("data_b64", "")) * 3 // 4 for a in attachments if isinstance(a, dict)
                 and isinstance(a.get("data_b64"), str))
    if approx > max_total_bytes:
        raise AttachmentError(f"attachments total ~{approx / 1048576:.1f} MB; the limit is {max_total_bytes / 1048576:.0f} MB")

    docs, used = [], 0
    for i, item in enumerate(attachments, start=1):
        name, data = _decode(item, i)
        try:
            kind = detect_type(data)
            if kind == "pdf":
                text, pages = _extract_pdf(data, max_tokens - used, max_tokens)
            elif kind == "docx":
                text, pages = _extract_docx(data)
            else:
                text, pages = _extract_text(data)
        except AttachmentError as e:
            raise AttachmentError(f"{name}: {e}", reason=e.reason)
        if not text:
            hint = " (scanned PDF without a text layer?)" if kind == "pdf" else ""
            raise AttachmentError(f"{name}: no extractable text{hint}", reason=f"{kind}: no extractable text")
        tokens = estimate_tokens(text)
        used += tokens
        if used > max_tokens:
            raise AttachmentError(f"attachments are ~{_k(used)} tokens; the limit is {_k(max_tokens)}")
        docs.append(Document(doc_id=hashlib.sha256(data).hexdigest()[:16], name=name,
                             type=kind, text=text, pages=pages, tokens=tokens))
    return docs
