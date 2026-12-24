"""Getting readable text out of whatever was uploaded.

Handles the four things people actually have to hand: a screenshot, a PDF
attachment, a saved email, and a block of pasted text. PDFs are tried as text
first and only rasterised for OCR when they turn out to be scans, because an
embedded text layer is always better than reading pixels.
"""

from __future__ import annotations

import email
import email.policy
import mimetypes
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .config import get_config
from .ocr import OCRTimeout, run_ocr

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic"}
TEXT_SUFFIXES = {".txt", ".md", ".text", ".json", ".ics"}
EMAIL_SUFFIXES = {".eml", ".mbox"}

#: Below this, an extracted PDF text layer is treated as absent (a scan).
MIN_PDF_TEXT_CHARS = 120

#: Limits on one document. A booking is a few pages; past these it is either
#: not one, or made to exhaust the server. Whatever is left out is reported.
MAX_PAGES = 20
MAX_TEXT_CHARS = 500_000
MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
#: Longest side of a rendered page. A3 at 300 dpi is just under 5000.
MAX_PAGE_PIXELS = 6000
PDF_SECONDS = 90

#: Pictures an email shows as part of its text: logos, icons, tracking pixels.
MAX_DECORATION_BYTES = 20 * 1024


@dataclass
class Ingested:
    """Everything one uploaded file yielded."""

    text: str
    source_file: str
    #: Mean OCR confidence 0..1, or None when the text came from a real text layer.
    ocr_confidence: float | None = None
    #: Paths to page images, kept for barcode scanning.
    image_paths: list[Path] = field(default_factory=list)
    #: Human-readable account of how the text was obtained.
    method: str = "text"
    doubtful_words: list[str] = field(default_factory=list)
    #: The HTML behind the text, where the text had it taken out. Bookings can
    #: be stated in its markup.
    markup: str = ""
    #: What was left out, in words for the user.
    notes: list[str] = field(default_factory=list)
    #: Temporary directories to clean up, when any were created.
    tempdirs: list[tempfile.TemporaryDirectory] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.bound()

    def bound(self) -> None:
        if len(self.text) > MAX_TEXT_CHARS:
            self.notes.append(
                f"'{self.source_file}' is very long. Only the beginning of it was read."
            )
        self.text, self.markup = _bounded(self.text), _bounded(self.markup)

    def cleanup(self) -> None:
        while self.tempdirs:
            self.tempdirs.pop().cleanup()


def _bounded(text: str) -> str:
    """Text the later pattern matching can get through in reasonable time.

    Column layouts are read by their gaps, so a very wide gap is shortened
    rather than removed.
    """
    text = re.sub(r"[ \t]{200,}", " " * 200, text[:MAX_TEXT_CHARS])
    return "\n".join(line.rstrip(" \t\r") for line in text.split("\n"))


#: How image files begin, for the ones whose name does not say.
_IMAGE_STARTS = (b"\xff\xd8\xff", b"\x89PNG", b"GIF8", b"II*\x00", b"MM\x00*")
_IMAGE_BRANDS = {b"avif", b"heic", b"heix", b"mif1", b"msf1"}


def _suffix_from_contents(path: Path) -> str:
    """What an unnamed or oddly named file really is, by its first bytes."""
    with path.open("rb") as handle:
        start = handle.read(16)
    if start.startswith(b"%PDF"):
        return ".pdf"
    if (
        start.startswith(_IMAGE_STARTS)
        or (start[:4] == b"RIFF" and start[8:12] == b"WEBP")
        or (start[4:8] == b"ftyp" and start[8:12] in _IMAGE_BRANDS)
    ):
        return ".png"  # Any image suffix: the readers go by contents.
    return ""


def ingest(path: Path, original_name: str | None = None) -> Ingested:
    """Extract text (and page images) from an uploaded file."""
    name = original_name or path.name
    suffix = Path(name).suffix.lower()
    if suffix not in {".pdf", *IMAGE_SUFFIXES, *EMAIL_SUFFIXES, *TEXT_SUFFIXES}:
        suffix = _suffix_from_contents(path)

    if suffix == ".pdf":
        return _ingest_pdf(path, name)
    if suffix in IMAGE_SUFFIXES:
        return _ingest_image(path, name)
    if suffix in EMAIL_SUFFIXES:
        return _ingest_email(path, name)
    return _ingest_text(path, name)


def ingest_text(text: str, source_file: str = "-") -> Ingested:
    """Wrap a pasted snippet in the same envelope as an uploaded file."""
    return Ingested(text=text, source_file=source_file, method="pasted text")


def _ingest_text(path: Path, name: str) -> Ingested:
    return Ingested(
        text=path.read_text(encoding="utf-8", errors="replace"),
        source_file=name,
        method="text file",
    )


def _ingest_email(path: Path, name: str) -> Ingested:
    message = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
    parts: list[str] = []
    subject = message.get("Subject")
    if subject:
        parts.append(f"Subject: {subject}")

    body = message.get_body(preferencelist=("plain", "html"))
    if body is not None:
        content = _text_of(body)
        if body.get_content_type() == "text/html":
            content = _strip_html(content)
        parts.append(content)

    result = Ingested(text="", source_file=name, method="email")
    markup: list[str] = []
    confidences: list[float] = []
    attached = 0
    for part in _leaves(message):
        kind = part.get_content_type()
        title = part.get_filename()
        if part is body and kind != "text/html":
            continue
        if kind == "text/html":
            # Even when the plain text was used: this is where the operator
            # publishes the booking as data.
            markup.append(_text_of(part))
            if title:
                parts.append(f"--- attachment: {title} ---\n{_strip_html(markup[-1])}")
            continue
        if kind == "text/plain" and not title:
            parts.append(_text_of(part))  # Mail split around its attachments.
            continue
        if kind == "message/rfc822":
            result.notes.append(f"'{name}' has another email attached, which was not opened.")
            continue

        payload = part.get_payload(decode=True) or b""
        inline = part.get("Content-ID") or part.get_content_disposition() == "inline"
        if kind.startswith("image/") and inline and len(payload) <= MAX_DECORATION_BYTES:
            continue

        suffix = Path(title or "").suffix.lower() or mimetypes.guess_extension(kind) or ""
        title = title or f"attachment{suffix}"
        if suffix not in {".pdf", *IMAGE_SUFFIXES, *TEXT_SUFFIXES}:
            result.notes.append(f"The attachment '{title}' is not a kind that can be read.")
            continue
        if attached >= MAX_ATTACHMENTS:
            result.notes.append(
                f"The attachment '{title}' was not read. The limit is {MAX_ATTACHMENTS} per email."
            )
            continue
        if len(payload) > MAX_ATTACHMENT_BYTES:
            result.notes.append(f"The attachment '{title}' is too large and was not read.")
            continue

        attached += 1
        tempdir = tempfile.TemporaryDirectory(prefix="wayfare-mail-")
        result.tempdirs.append(tempdir)
        saved = Path(tempdir.name) / f"attachment{suffix}"
        saved.write_bytes(payload)
        try:
            opened = ingest(saved, f"attachment{suffix}")
        except Exception as exc:  # noqa: BLE001 - the email itself is still worth reading
            result.notes.append(
                f"The attachment '{title}' could not be read ({type(exc).__name__})."
            )
            continue
        parts.append(f"--- attachment: {title} ---\n{opened.text}")
        result.image_paths.extend(opened.image_paths)
        result.doubtful_words.extend(opened.doubtful_words)
        result.notes.extend(opened.notes)
        result.tempdirs.extend(opened.tempdirs)
        if opened.ocr_confidence is not None:
            confidences.append(opened.ocr_confidence)

    result.text = "\n\n".join(parts)
    result.markup = "\n".join(markup)
    # The worst of them, because one figure has to answer for the whole email.
    result.ocr_confidence = min(confidences) if confidences else None
    if attached:
        result.method = f"email with {attached} attachment{'s' if attached > 1 else ''}"
    result.bound()
    return result


def _leaves(part):
    """The parts of a message that hold something, without opening other emails."""
    if part.is_multipart() and part.get_content_type() != "message/rfc822":
        for child in part.iter_parts():
            yield from _leaves(child)
    else:
        yield part


def _text_of(part) -> str:
    try:
        return part.get_content()
    except (LookupError, UnicodeError):  # A character set nobody has heard of.
        return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")


def _without(html: str, tag: str) -> str:
    """The page with every such element taken out, in one pass over it."""
    opening = re.compile(rf"<{tag}\b", re.I)
    closing = re.compile(rf"</{tag}\s*>", re.I)
    kept, position = [], 0
    while (start := opening.search(html, position)) is not None:
        end = closing.search(html, start.end())
        if end is None:
            break
        kept += [html[position : start.start()], " "]
        position = end.end()
    return "".join([*kept, html[position:]])


def _strip_html(html: str) -> str:
    text = _without(_without(html[:MAX_TEXT_CHARS], "script"), "style")
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h[1-6])>", "\n", text)
    text = re.sub(r"(?i)</t[dh]>", "\t", text)
    text = re.sub(r"(?s)<[^<>]+>", " ", text)
    text = (
        text.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&#39;", "'")
        .replace("&quot;", '"')
    )
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _ingest_pdf(path: Path, name: str) -> Ingested:
    cfg = get_config()
    text = ""
    notes: list[str] = []
    count, resolution = _pdf_shape(path)
    if count > MAX_PAGES:
        notes.append(
            f"'{name}' has {count} pages. Only the first {MAX_PAGES} were read, "
            "so anything booked after them is missing here."
        )
    if resolution < 200:
        notes.append(f"'{name}' has very large pages, so small print may not have been read.")

    if shutil.which(cfg.pdftotext_bin):
        try:
            proc = subprocess.run(
                [cfg.pdftotext_bin, "-layout", "-l", str(MAX_PAGES), str(path), "-"],
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
                timeout=PDF_SECONDS,
            )
        except subprocess.TimeoutExpired:
            notes.append(f"The text in '{name}' took too long to get out and was not used.")
        else:
            if proc.returncode == 0:
                text = proc.stdout

    pages, tempdir = _rasterise_pdf(path, resolution, notes, name)
    result = dict(
        source_file=name,
        image_paths=pages,
        notes=notes,
        tempdirs=[tempdir] if tempdir else [],
    )

    if len(text.strip()) >= MIN_PDF_TEXT_CHARS:
        return Ingested(text=text, method="PDF text layer", **result)

    # A scan: fall back to OCR over the rendered pages.
    if not pages:
        return Ingested(text=text, method="PDF (no text, no rasteriser)", **result)

    ocr_text, confidence, doubtful = _ocr_pages(pages, notes)
    return Ingested(
        text=ocr_text or text,
        ocr_confidence=confidence,
        method="PDF scan (OCR)",
        doubtful_words=doubtful,
        **result,
    )


def _pdf_shape(path: Path) -> tuple[int, int]:
    """How many pages, and the resolution that keeps the largest within bounds."""
    cfg = get_config()
    if not shutil.which(cfg.pdfinfo_bin):
        return 0, 300
    try:
        proc = subprocess.run(
            [cfg.pdfinfo_bin, "-f", "1", "-l", str(MAX_PAGES), str(path)],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return 0, 300
    count = re.search(r"^Pages:\s+(\d+)", proc.stdout, re.M)
    sides = [
        float(side)
        for size in re.findall(r"^Page\s+\d+ size:\s+([\d.]+) x ([\d.]+)", proc.stdout, re.M)
        for side in size
    ]
    longest = max(sides, default=0)  # In points, 72 to the inch.
    resolution = min(300, int(MAX_PAGE_PIXELS * 72 / longest)) if longest else 300
    return int(count[1]) if count else 0, max(1, resolution)


def _rasterise_pdf(
    path: Path, resolution: int, notes: list[str], name: str
) -> tuple[list[Path], tempfile.TemporaryDirectory | None]:
    """Render PDF pages to images at a resolution that OCRs and scans well.

    Gray and uncompressed: compressing the pages took most of the time spent on
    a PDF, for files that are deleted a moment later.
    """
    cfg = get_config()
    if not shutil.which(cfg.pdftoppm_bin):
        return [], None
    tempdir = tempfile.TemporaryDirectory(prefix="wayfare-pdf-")
    prefix = Path(tempdir.name) / "page"
    command = [cfg.pdftoppm_bin, "-r", str(resolution), "-gray", "-l", str(MAX_PAGES)]
    try:
        proc = subprocess.run(
            [*command, str(path), str(prefix)],
            capture_output=True,
            check=False,
            timeout=PDF_SECONDS,
        )
        failed = proc.returncode != 0
    except subprocess.TimeoutExpired:
        notes.append(f"The pages of '{name}' took too long to draw, so barcodes were not read.")
        failed = True
    if failed:
        tempdir.cleanup()
        return [], None
    return sorted(Path(tempdir.name).glob("page*.pgm")), tempdir


def _ingest_image(path: Path, name: str) -> Ingested:
    text, confidence, doubtful = _ocr_pages([path], [])
    return Ingested(
        text=text,
        source_file=name,
        ocr_confidence=confidence,
        image_paths=[path],
        method="image (OCR)",
        doubtful_words=doubtful,
    )


def _ocr_pages(paths: list[Path], notes: list[str]) -> tuple[str, float | None, list[str]]:
    chunks: list[str] = []
    confidences: list[float] = []
    doubtful: list[str] = []
    for number, page in enumerate(paths, start=1):
        try:
            result = run_ocr(page)
        except OCRTimeout:
            if len(paths) == 1:
                raise
            notes.append(f"Page {number} took too long to read and was left out.")
            continue
        chunks.append(result.text)
        if result.confidence is not None:
            confidences.append(result.confidence)
        doubtful.extend(result.doubtful_words)
    mean = sum(confidences) / len(confidences) if confidences else None
    return "\n\n".join(chunks), mean, doubtful[:40]
