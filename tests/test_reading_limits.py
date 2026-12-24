"""What a document may cost to read, and what is said about the rest of it."""

import shutil
import subprocess
import time
from email.message import EmailMessage

import pytest

from wayfare import batch, ingest, ocr, pipeline
from wayfare.extractors import consensus, llm, railtable, structured
from wayfare.schema import Itinerary

MARKUP = (
    '<script type="application/ld+json">{"@type":"FlightReservation","reservationFor":'
    '{"@type":"Flight","flightNumber":"100","airline":{"iataCode":"LH"},'
    '"departureAirport":{"iataCode":"FRA"},"arrivalAirport":{"iataCode":"BRU"},'
    '"departureTime":"2026-07-04T10:35:00+02:00","arrivalTime":"2026-07-04T11:35:00+02:00"}}'
    "</script>"
)
needs_poppler = pytest.mark.skipif(
    not (shutil.which("pdftoppm") and shutil.which("pdfinfo")), reason="poppler is not installed"
)


def pdf(path, pages=1, width=595, height=842):
    """A PDF of blank pages, small enough to write by hand."""
    kids = " ".join(f"{n + 3} 0 R" for n in range(pages))
    objects = ["<</Type/Catalog/Pages 2 0 R>>", f"<</Type/Pages/Count {pages}/Kids[{kids}]>>"]
    objects += [f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 {width} {height}]>>"] * pages
    body, offsets = "%PDF-1.4\n", []
    for number, item in enumerate(objects, start=1):
        offsets.append(len(body))
        body += f"{number} 0 obj{item}endobj\n"
    table = "".join(f"{offset:010d} 00000 n \n" for offset in offsets)
    path.write_text(
        f"{body}xref\n0 {len(objects) + 1}\n0000000000 65535 f \n{table}"
        f"trailer<</Size {len(objects) + 1}/Root 1 0 R>>\nstartxref\n{len(body)}\n%%EOF"
    )
    return path


def message(*attachments, html=None):
    mail = EmailMessage()
    mail["Subject"] = "Your booking"
    mail.set_content("Details attached.")
    if html:
        mail.add_alternative(html, subtype="html")
    for payload, kind, name in attachments:
        main, sub = kind.split("/")
        mail.add_attachment(payload, maintype=main, subtype=sub, filename=name)
    return mail


def opened(tmp_path, mail):
    path = tmp_path / "mail.eml"
    path.write_bytes(bytes(mail))
    return ingest.ingest(path)


# --- PDFs and OCR --------------------------------------------------------


@needs_poppler
def test_a_long_pdf_is_cut_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "MAX_PAGES", 3)
    monkeypatch.setattr(ingest, "run_ocr", lambda page: ocr.OCRResult("x", 0.9, []))
    result = ingest.ingest(pdf(tmp_path / "long.pdf", pages=8))
    assert len(result.image_paths) == 3
    assert "8 pages" in result.notes[0] and "first 3" in result.notes[0]

    itinerary = pipeline._process(result, source_path=None)
    result.cleanup()
    notes = [i for i in itinerary.issues if i.code == "ingest.not_all_read"]
    assert notes and notes[0].level.value == "warn"
    assert not result.image_paths[0].exists()


@needs_poppler
def test_a_poster_sized_page_is_drawn_smaller(tmp_path):
    from PIL import Image

    notes = []
    path = pdf(tmp_path / "poster.pdf", width=7200, height=3600)
    count, resolution = ingest._pdf_shape(path)
    (page,), tempdir = ingest._rasterise_pdf(path, resolution, notes, "poster.pdf")
    with Image.open(page) as image:
        assert max(image.size) <= ingest.MAX_PAGE_PIXELS + 1
    tempdir.cleanup()
    assert count == 1


@needs_poppler
def test_an_ordinary_page_keeps_its_resolution(tmp_path):
    assert ingest._pdf_shape(pdf(tmp_path / "a4.pdf", pages=2)) == (2, 300)


def test_one_slow_page_does_not_lose_the_others(tmp_path, monkeypatch):
    def read(page):
        if page == "slow":
            raise ocr.OCRTimeout("too long")
        return ocr.OCRResult("text", 0.9, [])

    monkeypatch.setattr(ingest, "run_ocr", read)
    notes = []
    text, _, _ = ingest._ocr_pages(["a", "slow", "b"], notes)
    assert text == "text\n\ntext"
    assert "Page 2" in notes[0]


def test_tesseract_gets_one_thread_and_a_time_limit(tmp_path, monkeypatch):
    seen = {}

    def run(command, **options):
        seen.update(options)
        raise subprocess.TimeoutExpired(command, options["timeout"])

    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr.subprocess, "run", run)
    with pytest.raises(ocr.OCRTimeout):
        ocr.run_ocr(tmp_path / "x.png")
    assert seen["env"]["OMP_THREAD_LIMIT"] == "1"


# --- email ---------------------------------------------------------------


def test_booking_markup_is_read_beside_a_plain_text_body(tmp_path):
    result = opened(tmp_path, message(html=f"<html>{MARKUP}<p>Hi</p></html>"))
    assert "Details attached." in result.text
    assert "ld+json" not in result.text
    itinerary = pipeline._process(result, source_path=None)
    assert [r.flight_designator() for r in itinerary.records] == ["LH100"]


def test_attachments_are_read(tmp_path):
    calendar = b"BEGIN:VCALENDAR\r\nEND:VCALENDAR"
    result = opened(tmp_path, message((calendar, "text/calendar", "trip.ics")))
    assert "BEGIN:VCALENDAR" in result.text
    assert result.notes == []


def test_attachments_left_out_are_named(tmp_path):
    files = [(b"note", "text/plain", f"{n}.txt") for n in range(12)]
    inner = message()
    mail = message(*files, (b"PK", "application/zip", "tickets.zip"))
    mail.add_attachment(inner)
    result = opened(tmp_path, mail)
    assert result.text.count("--- attachment:") == ingest.MAX_ATTACHMENTS
    said = " ".join(result.notes)
    assert "10.txt" in said and "11.txt" in said
    assert "tickets.zip" in said
    assert "another email" in said


def test_a_broken_attachment_does_not_lose_the_email(tmp_path):
    result = opened(tmp_path, message((b"not a picture", "image/png", "scan.png")))
    assert "Details attached." in result.text
    assert "scan.png" in " ".join(result.notes)


# --- contents and names --------------------------------------------------


@pytest.mark.parametrize(
    "start, suffix",
    [
        (b"\xff\xd8\xff\xe0", ".png"),
        (b"\x89PNG\r\n", ".png"),
        (b"\x00\x00\x00\x1cftypavif", ".png"),
        (b"%PDF-1.7", ".pdf"),
        (b"Dear customer", ""),
    ],
)
def test_an_unknown_ending_is_judged_by_contents(tmp_path, start, suffix):
    path = tmp_path / "image.jfif"
    path.write_bytes(start + bytes(20))
    assert ingest._suffix_from_contents(path) == suffix


def test_a_jfif_goes_to_the_image_reader(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "run_ocr", lambda page: ocr.OCRResult("read", 0.9, []))
    path = tmp_path / "photo.jfif"
    path.write_bytes(b"\xff\xd8\xff\xe0" + bytes(50))
    assert ingest.ingest(path).method == "image (OCR)"


def test_a_repeated_name_is_numbered():
    assert batch.unique_name("image.jpg", []) == "image.jpg"
    assert batch.unique_name("image.jpg", ["image.jpg"]) == "image (2).jpg"
    assert batch.unique_name("image.jpg", ["image.jpg", "image (2).jpg"]) == "image (3).jpg"


# --- slow patterns -------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "a" + " " * 100_000 + "\n",
        ("a" + " " * 150) * 600 + "\n",
        "<script " * 20_000,
        '<script type="application/ld+json">' * 5_000,
        "<script>" * 20_000 + "</style>",
        "<" * 100_000,
    ],
    ids=["trailing gap", "many gaps", "open tags", "open blocks", "wrong end tag", "brackets"],
)
def test_no_text_takes_long_to_look_through(text):
    started = time.monotonic()
    text = ingest.ingest_text(text).text
    railtable.looks_like_rail_table(text)
    structured.looks_like_structured(text)
    structured.extract(text, "a")
    ingest._strip_html(text)
    assert time.monotonic() - started < 3


def test_scripts_and_styles_are_still_taken_out():
    page = "<STYLE>p{}</style><p>Flight</p><script>x()</script ><p>BA117</p>"
    assert ingest._strip_html(page).split() == ["Flight", "BA117"]


# --- the caller's time limit ---------------------------------------------


def test_models_are_not_asked_once_the_time_is_up(monkeypatch):
    asked = []
    monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: asked.append(k["timeout"]))
    from wayfare.config import get_config

    with llm.time_limit(0.5):
        with pytest.raises(llm.LLMUnavailable):
            llm._attempt("m", "text", get_config())
    assert asked == []


def test_a_model_gets_only_the_time_that_is_left(monkeypatch):
    asked = []

    def post(*args, **options):
        asked.append(options["timeout"])
        raise RuntimeError("down")

    monkeypatch.setattr(llm.httpx, "post", post)
    from wayfare.config import get_config

    cfg = get_config()
    with llm.time_limit(20):
        llm._attempt("m", "text", cfg)
        # And in the threads that ask several at once.
        consensus.read(
            "text", "a", None, ["m"], lambda model, *a, **k: llm._attempt(model, "t", cfg)
        )
    llm._attempt("m", "text", cfg)
    assert 15 < asked[0] <= 20 and 15 < asked[1] <= 20
    assert asked[2] == cfg.llm_timeout


def test_nothing_noted_means_no_warning():
    itinerary = pipeline._process(ingest.ingest_text("Hello"), source_path=None)
    assert isinstance(itinerary, Itinerary)
    assert "ingest.not_all_read" not in [i.code for i in itinerary.issues]
