import logging

from django.conf import settings
from google.cloud import vision

logger = logging.getLogger(__name__)

_client = None
_warned_not_configured = False


def _get_client():
    global _client
    if _client is None:
        _client = vision.ImageAnnotatorClient()
    return _client


# What Vision says follows a symbol, as text. EOL_SURE_SPACE and LINE_BREAK
# both end a line; HYPHEN is a word split across lines.
_BREAKS = vision.TextAnnotation.DetectedBreak.BreakType
_BREAK_TEXT = {
    _BREAKS.SPACE: " ",
    _BREAKS.SURE_SPACE: " ",
    _BREAKS.EOL_SURE_SPACE: "\n",
    _BREAKS.HYPHEN: "-\n",
    _BREAKS.LINE_BREAK: "\n",
}


def _read_words(annotation) -> tuple[str, list[list]]:
    """The page's text, plus where each word of it sits: [page, x0, y0, x1,
    y1, start, end], the box as fractions of the image and start/end as
    offsets into the text. The text is assembled here rather than taken from
    annotation.text so those offsets are right by construction."""
    text = ""
    words = []
    for number, page in enumerate(annotation.pages):
        for block in page.blocks:
            for paragraph in block.paragraphs:
                for word in paragraph.words:
                    start = len(text)
                    text += "".join(symbol.text for symbol in word.symbols)
                    xs = [v.x / page.width for v in word.bounding_box.vertices]
                    ys = [v.y / page.height for v in word.bounding_box.vertices]
                    if len(text) > start:
                        words.append([number, min(xs), min(ys), max(xs), max(ys), start, len(text)])
                    if word.symbols:
                        text += _BREAK_TEXT.get(word.symbols[-1].property.detected_break.type_, "")
    return text, words


def extract_text(image_bytes: bytes) -> tuple[str, list[list]]:
    """OCR pass for an image upload (JPG/PNG/HEIC) — the image-upload
    equivalent of pdfplumber's role for a PDF in services.py: turns the
    upload into plain text, before anything else in the pipeline runs.
    Its output flows through the exact same deidentify()/Gemini path as
    PDF-extracted text, so this must never hand back anything the model
    itself has interpreted — just the literal text on the page, the same
    contract pdfplumber already has. Returns the text along with each word's
    position (see _read_words), which the review screen draws redactions with.

    Raises if VISION_PROJECT_ID isn't configured, rather than the
    skip-with-a-warning pattern documents/dlp.py uses — DLP is one
    defense-in-depth layer among several, but OCR is the only way to get any
    text out of an image at all, so there's no reasonable text to fall back
    to. The caller (services.extract_text) already treats any exception here
    as extraction failure, same as a corrupt/unreadable PDF.
    """
    if not settings.VISION_PROJECT_ID:
        global _warned_not_configured
        if not _warned_not_configured:
            logger.warning(
                "VISION_PROJECT_ID is not set — image uploads can't be OCR'd "
                "locally. This is fine for local dev (PDF uploads are "
                "unaffected) but must be configured before processing any "
                "real image upload."
            )
            _warned_not_configured = True
        raise RuntimeError("Image OCR is not configured in this environment.")

    image = vision.Image(content=image_bytes)
    # document_text_detection (not the plain text_detection) is tuned for
    # dense blocks of text on a page rather than sparse text in a photo —
    # the right mode for a photographed or scanned report.
    response = _get_client().document_text_detection(image=image)
    if response.error.message:
        raise RuntimeError(f"Cloud Vision OCR failed: {response.error.message}")
    return _read_words(response.full_text_annotation)
