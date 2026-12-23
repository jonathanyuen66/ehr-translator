import io
import logging
import re

import pdfplumber
import pillow_heif
from PIL import Image, ImageOps

from . import gemini, pubmed, redaction, translate, vision
from .deidentify import deidentify
from .models import Annotation, Document

logger = logging.getLogger(__name__)

# Lets Pillow open HEIC/HEIF (the default format for iPhone photos) the same
# way it already opens JPEG/PNG — registered once at import time.
pillow_heif.register_heif_opener()

_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".heic", ".heif")


class PersonalInfoSelected(Exception):
    """Raised by explain_ad_hoc_term when the selected text itself looks
    like personal information, or was hidden by the reader during review."""


_NON_ALNUM = re.compile(r"[^0-9a-z]+")
# A quote shorter than this proves nothing — a few common words appear in any
# abstract. Measured on the normalized text.
MIN_QUOTE_CHARS = 25
_ELLIPSIS = re.compile(r"\.\.\.|…")
# Only ever this many citations shown per term, however many pass.
MAX_CITATIONS = 3


def _normalize(text: str) -> str:
    """Casefold and collapse everything but letters/digits, so a quote that
    differs from the abstract only in punctuation, hyphenation, or spacing
    still counts as verbatim — but a reworded one doesn't."""
    return _NON_ALNUM.sub(" ", (text or "").casefold()).strip()


def _quote_supported(quote: str, abstract: str) -> bool:
    """True only if every fragment of the quote appears in the abstract. The
    model may join two excerpts with an ellipsis, so each side is checked on
    its own; the quote as a whole must still be long enough to mean
    something."""
    normalized_abstract = _normalize(abstract)
    fragments = [_normalize(f) for f in _ELLIPSIS.split(quote or "")]
    fragments = [f for f in fragments if f]
    if not fragments or sum(len(f) for f in fragments) < MIN_QUOTE_CHARS:
        return False
    return all(f in normalized_abstract for f in fragments)


def _verify_citations(citations: list[dict], candidates: list[dict], term: str) -> list[dict]:
    """The last gate before a citation reaches a reader. The model is never
    trusted on its own — for each citation it returns, the PMID must be one
    of the real candidates it was handed *and* the "evidence_quote" it
    claims to have taken from that paper must actually appear in that
    paper's abstract. Being real isn't enough; being demonstrably relevant is
    the point. Title/URL/study metadata always come from PubMed's record,
    never from the model.
    """
    by_pmid = {c["pmid"]: c for c in candidates}
    verified, seen = [], set()
    for citation in citations:
        pmid = str(citation.get("pmid", ""))
        match = by_pmid.get(pmid)
        if match is None:
            logger.warning("Dropping citation for term %r: PMID %r was not a retrieved candidate", term, pmid)
            continue
        if pmid in seen:
            continue
        quote = str(citation.get("evidence_quote") or "").strip()
        if not _quote_supported(quote, match.get("abstract", "")):
            logger.warning("Dropping citation %s for term %r: quote not found in its abstract", pmid, term)
            continue
        seen.add(pmid)
        verified.append(
            {
                "pmid": match["pmid"],
                "title": match["title"],
                "url": match["url"],
                "study_type": match.get("study_type"),
                "year": match.get("year"),
                "evidence_quote": quote,
            }
        )
    return verified[:MAX_CITATIONS]


def _candidates_for_item(item_term: str, position: int, count: int, findings: list[dict]) -> list[dict]:
    """Finds the retrieved candidates for a model-returned item. Matches on
    the normalized term first (so a changed capitalization or stray
    punctuation doesn't silently cost an item its citations); if that fails
    and the model returned the same number of items as findings, falls back
    to position, since it was given them in order."""
    wanted = _normalize(item_term)
    for f in findings:
        if _normalize(f["term"]) == wanted:
            return f["candidates"]
    if count == len(findings) and 0 <= position < len(findings):
        return findings[position]["candidates"]
    return []


def _exam_context_text(context: dict) -> str:
    parts = [context.get("modality", ""), context.get("body_region", "")]
    return ", ".join(p for p in parts if p)


def _select_candidates(specs: list[dict], pools: list[list[dict]]) -> list[list[dict]]:
    """Relevance gate: of the reranked PubMed candidates for each term, keep
    only those a grader judges genuinely about the concept, in human
    subjects — capped at MAX_CITATIONS. A term whose candidates all fail ends
    up with none, and is then explained in general language, uncited.

    If the grading call itself fails, degrade to the top of the deterministic
    rerank rather than failing the whole upload — every citation still has to
    pass _verify_citations' quote check afterward."""
    if not specs:
        return []
    graded_input = [
        {
            "term": s["term"],
            "concept": s["concept"],
            "context": _exam_context_text(s.get("context") or {}) if s.get("needs_context") else "",
            "candidates": pool,
        }
        for s, pool in zip(specs, pools)
    ]
    try:
        grades = gemini.grade_candidates(graded_input)
    except Exception:
        logger.exception("Candidate relevance grading failed; falling back to rerank order")
        return [pool[:MAX_CITATIONS] for pool in pools]

    selected = []
    for pool, grade_list in zip(pools, grades):
        verdicts = {str(g.get("pmid")): g for g in grade_list}
        kept = [
            c
            for c in pool
            if verdicts.get(c["pmid"], {}).get("relevance") == "yes"
            and verdicts.get(c["pmid"], {}).get("human_subjects") is True
        ]
        selected.append(kept[:MAX_CITATIONS])
    return selected


def extract_text(file_field) -> tuple[str, dict]:
    """Extract text from a Django FileField, routing to whichever extractor
    matches the upload — a PDF's own text layer via pdfplumber, or Cloud
    Vision OCR for a photographed/scanned image. The extension has already
    been validated by DocumentSerializer.validate_file by the time this
    runs, so it's a safe dispatch key here.

    Returns the text and its layout: where each word sits on the page (see
    redaction.py), so redactions can be shown on the document itself.
    """
    if is_image(file_field):
        return _extract_text_from_image(file_field)
    return _extract_text_from_pdf(file_field)


def is_image(file_field) -> bool:
    return (file_field.name or "").lower().endswith(_IMAGE_EXTENSIONS)


def _visible_box(page) -> tuple[float, float, float, float]:
    """The part of a page that viewers show, in the coordinates pdfplumber
    gives characters in. That's the crop box, which can be smaller than the
    full page. Worked out from the PDF's own (unrotated, bottom-up) boxes
    because pdfplumber's page.cropbox is wrong on rotated pages."""
    full, crop = page.page_obj.mediabox, page.page_obj.cropbox or page.page_obj.mediabox
    # Clockwise from the left, so rotating the page just shifts the list.
    margins = [
        max(crop[0] - full[0], 0),
        max(full[3] - crop[3], 0),
        max(full[2] - crop[2], 0),
        max(crop[1] - full[1], 0),
    ]
    turns = page.rotation // 90
    left, top, right, bottom = margins[-turns:] + margins[:-turns] if turns else margins
    x0, y0, x1, y1 = page.bbox
    return x0 + left, y0 + top, x1 - right, y1 - bottom


def _extract_text_from_pdf(file_field) -> tuple[str, dict]:
    file_field.open("rb")
    text, pages, words = "", [], []
    try:
        with pdfplumber.open(file_field) as pdf:
            for number, page in enumerate(pdf.pages):
                left, top, right, bottom = _visible_box(page)
                width, height = right - left, bottom - top
                pages.append({"width": float(width), "height": float(height)})
                # Blank lines between pages, but never leading ones.
                text += "\n\n" if text else ""
                # The same text page.extract_text() gives, but still paired
                # with the character object each piece of it came from.
                run = []
                for chunk, char in page.get_textmap().tuples + [("\n", None)]:
                    if chunk.isspace():
                        if run:
                            box = [
                                (min(c["x0"] for c in run) - left) / width,
                                (min(c["top"] for c in run) - top) / height,
                                (max(c["x1"] for c in run) - left) / width,
                                (max(c["bottom"] for c in run) - top) / height,
                            ]
                            words.append([number, *(round(float(v), 5) for v in box), start, len(text)])
                            run = []
                        text += chunk
                        continue
                    if not run:
                        start = len(text)
                    text += chunk
                    if char is not None:
                        run.append(char)
                text = text.rstrip()
    finally:
        file_field.close()
    return text, {"pages": pages, "words": words}


def image_as_jpeg(file_field) -> tuple[bytes, int, int]:
    """The upload as plain JPEG bytes, regardless of source format — neither
    Cloud Vision nor most browsers accept HEIC/HEIF directly. The photo's own
    rotation tag is applied to the pixels, so OCR, the word positions it
    returns, and the picture on the review screen all agree which way is up."""
    file_field.open("rb")
    try:
        image = ImageOps.exif_transpose(Image.open(file_field)).convert("RGB")
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=92)
    finally:
        file_field.close()
    return buffer.getvalue(), image.width, image.height


def _extract_text_from_image(file_field) -> tuple[str, dict]:
    jpeg, width, height = image_as_jpeg(file_field)
    text, words = vision.extract_text(jpeg)
    return text.rstrip(), {"pages": [{"width": width, "height": height}], "words": words}


def prepare_for_review(document) -> None:
    """Everything that happens before the reader's own check: read the text
    and propose redactions. Nothing here reaches the AI."""
    document.extracted_text, document.layout = extract_text(document.file)
    document.redactions = redaction.propose(document.extracted_text, document.layout)


def text_for_ai(document) -> str:
    """The only version of a document's text any AI prompt may be built from:
    the one its owner approved. Documents from before the review step have no
    approved text, so those are redacted automatically, as they always were."""
    if document.redaction_confirmed_at is not None:
        return document.redacted_text
    if document.status != Document.Status.READY:
        raise RuntimeError("This document's redactions haven't been confirmed.")
    return deidentify(document.extracted_text)


def build_findings_with_candidates(deidentified: str) -> tuple[list[dict], dict]:
    """Language-independent pass: identify findings in the report, retrieve
    PubMed candidates for each, and keep only the ones a relevance grader
    judges genuinely about the concept. Returns (findings, context) — the
    findings are cached on Document.findings and the context (scan type /
    body region, as the document states them) on Document.search_context, so
    switching the annotation language later needs no re-run of any of this,
    and the on-demand explain path can search in the same context.
    """
    identified = gemini.identify_findings(deidentified)
    context = identified["context"]

    specs, seen = [], set()
    for finding in identified["findings"]:
        term = str(finding.get("term") or "").strip()
        if not term or term.lower() in seen:
            continue
        seen.add(term.lower())
        synonyms = finding.get("synonyms") or []
        specs.append(
            {
                "term": term,
                "concept": str(finding.get("concept") or "").strip(),
                "synonyms": [str(s) for s in synonyms if isinstance(s, str)][:3],
                "needs_context": bool(finding.get("needs_context")),
                "context": context,
            }
        )

    # A term with no searchable concept (a generic adjective like
    # "physiologic") gets no retrieval at all — searching the raw word would
    # only find noise — and is simply explained uncited.
    searchable = [s for s in specs if s["concept"]]
    selected_by_term = dict(
        zip([s["term"] for s in searchable], _select_candidates(searchable, pubmed.search_many(searchable)))
    )
    findings_with_candidates = [
        {"term": s["term"], "concept": s["concept"], "candidates": selected_by_term.get(s["term"], [])}
        for s in specs
    ]
    return findings_with_candidates, context


def _generate_english_annotations(deidentified: str, findings_with_candidates: list[dict]) -> dict:
    """The one Gemini generation pass per document: a grounded,
    plain-language summary + per-finding explanations, always in English.
    Every other language's Annotation is *derived* from this one via
    translation (_translate_annotations / get_or_create_annotation below),
    never generated independently — see the note on _translate_annotations
    for why. Every citation is verified after the model responds
    (_verify_citations): a real retrieved paper *and* a quote that really
    appears in its abstract — it's never trusted on its own.
    """
    if not findings_with_candidates:
        return {"summary": "", "items": []}

    gemini_input = [
        {
            "term": f["term"],
            "candidates": [
                {"pmid": c["pmid"], "title": c["title"], "abstract": c["abstract"]}
                for c in f["candidates"]
            ],
        }
        for f in findings_with_candidates
    ]

    result = gemini.generate_annotations(gemini_input, deidentified, language="en")

    items = result.get("items", [])
    validated_items = []
    for position, item in enumerate(items):
        term = item.get("term", "")
        candidates = _candidates_for_item(term, position, len(items), findings_with_candidates)
        citations = _verify_citations(item.get("citations", []), candidates, term)
        validated_items.append(
            {
                "term": term,
                "explanation": item.get("explanation", ""),
                "source_found": bool(citations),
                "citations": citations,
            }
        )

    return {"summary": result.get("summary", ""), "items": validated_items}


def _translate_annotations(english: dict, language: str) -> dict:
    """Derives a non-English Annotation's content from the canonical English
    one via Cloud Translation (documents/translate.py) instead of a second,
    independent Gemini generation — cheaper, near-instant, and (the actual
    point) guaranteed to describe the same findings the same way in every
    language, rather than risking a second LLM pass that subtly diverges in
    what it chooses to emphasize.

    `term` is passed through completely unchanged: it has to stay the exact
    string extracted from the source document, or highlighting in the
    document viewer breaks (gemini.py's own prompt already enforces this for
    the English pass — translating it here would undo that). Citation titles
    are already the real PubMed paper's own title regardless of annotation
    language, so those pass through unchanged too. Only `summary` and each
    item's `explanation` are actual prose that needs translating — sent as
    one batch request rather than one call per string.
    """
    if not english["items"] and not english["summary"]:
        return {"summary": "", "items": []}

    texts = [english["summary"]] + [item["explanation"] for item in english["items"]]
    translated_summary, *translated_explanations = translate.translate_texts(texts, language)

    items = [
        {**item, "explanation": explanation}
        for item, explanation in zip(english["items"], translated_explanations)
    ]
    return {"summary": translated_summary, "items": items}


def get_or_create_annotation(document, language: str) -> Annotation:
    """Returns the cached Annotation for `language`, generating (and
    caching) it first if this is the first time it's been asked for — via
    Gemini for English, or via translation of the (also generated-if-missing)
    English Annotation for anything else. Requires document.findings to
    already be populated (build_findings_with_candidates, run once per
    document regardless of language).

    This is what makes switching languages instant after the first request:
    translation is the only extra work involved, and it's cheap and fast
    enough that DocumentViewSet.confirm also does it eagerly for every
    supported language as soon as the reader confirms, rather than waiting for a
    reader to actually ask for Spanish or Traditional Chinese.
    """
    annotation = Annotation.objects.filter(document=document, language=language).first()
    if annotation is not None:
        return annotation

    english = Annotation.objects.filter(document=document, language="en").first()
    if english is None:
        result = _generate_english_annotations(text_for_ai(document), document.findings)
        english, _ = Annotation.objects.update_or_create(
            document=document,
            language="en",
            defaults={"summary": result["summary"], "items": result["items"]},
        )

    if language == "en":
        return english

    result = _translate_annotations({"summary": english.summary, "items": english.items}, language)
    annotation, _ = Annotation.objects.update_or_create(
        document=document,
        language=language,
        defaults={"summary": result["summary"], "items": result["items"]},
    )
    return annotation


def _find_cached_explanation(annotation: Annotation, term: str) -> dict | None:
    return next(
        (i for i in annotation.items if i.get("term", "").strip().lower() == term.strip().lower()), None
    )


def _append_explanation(document, language: str, item: dict) -> None:
    annotation, _ = Annotation.objects.get_or_create(document=document, language=language)
    annotation.items = annotation.items + [item]
    annotation.save(update_fields=["items"])


def _purge_stale_explanation(document, term: str) -> None:
    """Scrubs a term from every cached language, not just whichever one it
    was first noticed in — a stale/corrupted entry that predates the
    personal-info safety check wouldn't have been caught for *any* language
    at the time, since every language's copy ultimately traces back to the
    same English generation (see explain_ad_hoc_term below).
    """
    term_lower = term.strip().lower()
    for annotation in Annotation.objects.filter(document=document):
        before = len(annotation.items)
        annotation.items = [i for i in annotation.items if i.get("term", "").strip().lower() != term_lower]
        if len(annotation.items) != before:
            annotation.save(update_fields=["items"])
    document.findings = [f for f in document.findings if f.get("term", "").strip().lower() != term_lower]
    document.save(update_fields=["findings"])


def explain_ad_hoc_term(document, term: str, language: str) -> dict:
    """The on-demand counterpart to the two functions above: explains one
    term the reader selected in the document themselves (DocumentViewSet.explain),
    rather than one identify_findings picked automatically at upload time.

    Unified with the same English-canonical, translate-everything-else
    approach as get_or_create_annotation: the explanation is generated by
    Gemini exactly once, always in English, then propagated via Cloud
    Translation to every language this document already has a cached
    Annotation for — not independently regenerated per language. That's
    what keeps an ad-hoc explanation consistent (and immediately available)
    across a language switch, the same guarantee the automatic findings
    already have, rather than only existing in whichever language the
    reader happened to be viewing when they asked.

    Persists the result so it behaves exactly like any other finding from
    then on — it gets added to document.findings (so a not-yet-generated
    language's annotations include it as context too) and to every touched
    language's cached Annotation.items (so the document viewer's existing
    term-highlighting picks it up without any special-casing on the frontend).
    A language nobody has generated annotations for yet is left alone rather
    than forced into existence here.
    """
    term = term.strip()
    requested_annotation, _ = Annotation.objects.get_or_create(document=document, language=language)

    # Already explained (e.g. asked before, or it happened to be one of
    # identify_findings's own picks) — reuse it rather than paying for
    # another Gemini + PubMed + Translate round trip for the same term.
    # Re-checked against the safety net below rather than trusted outright:
    # a cached entry could in principle predate this check (a bug, a manual
    # DB edit, whatever) — a cache is not itself a safety net, so it doesn't
    # get to keep re-serving something that check would refuse today.
    cached = _find_cached_explanation(requested_annotation, term)
    if cached is not None and not redaction.is_private(document, cached["term"]):
        return cached
    if cached is not None:
        logger.warning("Purging stale/corrupted cached explanation for term %r", term)
        _purge_stale_explanation(document, term)

    # Unlike the automatic pipeline (identify_findings only ever sees
    # deidentify()'d text, so it can never propose a raw identifier as a
    # "finding" in the first place), the reader can select literally
    # anything in the original, un-redacted document — including their own
    # name or DOB, or something they hid by hand while reviewing. Refuse any
    # of that before term ever reaches PubMed or Gemini.
    if redaction.is_private(document, term):
        raise PersonalInfoSelected(term)

    deidentified = text_for_ai(document)

    # Same retrieval as the automatic pass — searched in this document's scan
    # context (saved at upload), reranked, relevance-graded — so an ad-hoc
    # "SUV" isn't searched as a bare word. A reader's own selection has no
    # model-refined concept yet, so a small call produces one; if it fails,
    # the selected text itself is searched, as it always was.
    context = document.search_context or {}
    try:
        described = gemini.describe_term(term, context)
    except Exception:
        logger.exception("describe_term failed for a selection; searching the selected text as-is")
        described = {"concept": term, "synonyms": [], "needs_context": False}
    spec = {"term": term, **described, "context": context}
    pool = pubmed.search_many([spec])[0]
    candidates = _select_candidates([spec], [pool])[0]

    # Always generated in English, then translated — same rule as
    # get_or_create_annotation, and for the same reason: one Gemini call
    # total instead of one per language, and every language ends up
    # describing the term identically instead of risking a second,
    # independent generation that phrases it differently.
    prompt_candidates = [{"pmid": c["pmid"], "title": c["title"], "abstract": c["abstract"]} for c in candidates]
    result = gemini.explain_term({"term": term, "candidates": prompt_candidates}, deidentified, language="en")
    citations = _verify_citations(result.get("citations", []), candidates, term)
    english_item = {
        "term": term,
        "explanation": result.get("explanation", ""),
        "source_found": bool(citations),
        "citations": citations,
    }
    _append_explanation(document, "en", english_item)

    if not any(f.get("term", "").strip().lower() == term.lower() for f in document.findings):
        document.findings = document.findings + [
            {"term": term, "concept": spec["concept"], "candidates": candidates}
        ]
        document.save(update_fields=["findings"])

    requested_item = english_item
    # Every language this document already has an Annotation for (including
    # `language` itself, just get_or_create'd above) gets the translated
    # explanation right away — not just whichever one the reader happened to
    # be viewing when they asked.
    other_languages = Annotation.objects.filter(document=document).exclude(language="en").values_list(
        "language", flat=True
    )
    for other_language in other_languages:
        translated_explanation = translate.translate_texts([english_item["explanation"]], other_language)[0]
        translated_item = {**english_item, "explanation": translated_explanation}
        _append_explanation(document, other_language, translated_item)
        if other_language == language:
            requested_item = translated_item

    return requested_item
