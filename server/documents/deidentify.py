import logging
import re

import spacy

from . import dlp

logger = logging.getLogger(__name__)

# Best-effort redaction, run in four passes before any text leaves the system
# on its way to Gemini. No single pass is sufficient on its own — that's why
# there are four:
#
# 0. Cloud DLP (see dlp.py), over the raw text. Pre-built, Google-maintained
#    detectors for generic HIPAA identifiers (names, SSNs, phone numbers,
#    addresses, dates) — the first line of defense, and the only one of the
#    four that isn't specific to this app's code or this app's blind spots.
# 1. A labeled-field regex, for the structured header block most scan
#    reports use ("Patient Name: Jane Doe" -> "Patient Name: [REDACTED]").
#    Catches things a generic language model has no special notion of, like
#    "MRN:" or "Account Number:", but only when the identifier follows one of
#    these exact labels on its own line.
# 2. A targeted regex for "Patient <Name>" / "Pt. <Name>" narrative mentions.
#    This exists because of a specific, confirmed blind spot: spaCy's small
#    English model fails to recognize a name at all when it directly follows
#    a capitalized "Patient" at the start of a sentence (e.g. "Patient Jane
#    Doe presents with...") — rephrasing as "Jane Doe presents..." is
#    recognized fine, but this exact phrasing, which is extremely common in
#    clinical narrative text, is not. Cheap, targeted patch for a
#    demonstrated gap rather than a hypothetical one.
# 3. A spaCy NER (named entity recognition) pass over the whole remaining
#    text, which catches other identifiers mentioned in free-flowing prose
#    that neither regex reaches, by recognizing a span as a person's name (or
#    location, or date) from context, not from a preceding label.
#
# This is still a mitigation, not a guarantee: NER models make mistakes (miss
# unusual names, occasionally mis-tag ordinary words), and de-identification
# in general is a hard, actively-researched problem. That's why its output is
# only a proposal: the reader checks and corrects it (see redaction.py) before
# any of the text reaches the AI. It exists specifically
# because the Gemini free tier's terms permit Google to use inputs to improve
# their products — reducing exposure, not eliminating it.

_LABELED_FIELD_PATTERNS = [
    r"(patient\s*name|name)",
    r"(date\s*of\s*birth|dob)",
    r"(medical\s*record\s*(number|no\.?)|mrn)",
    r"(account\s*(number|no\.?))",
    r"(address)",
    r"(phone|telephone)",
    r"(ssn|social\s*security\s*(number|no\.?))",
]

_FIELD_REGEX = re.compile(
    r"(?im)^(?P<label>\s*(?:" + "|".join(_LABELED_FIELD_PATTERNS) + r")\s*:)\s*(?P<value>.+)$"
)

_NARRATIVE_PATIENT_NAME_REGEX = re.compile(
    r"\b(?:Patient|Pt\.?)\s+(?P<name>[A-Z][a-zA-Z'-]*\.?(?:\s+[A-Z][a-zA-Z'-]*\.?){0,3})"
)

# Entity types redacted by the NER pass. PERSON and location-ish spans are
# unambiguous identifiers; DATE is included too since any date mentioned in
# prose (not just DOB) can be quasi-identifying in combination with other
# details. ORG is deliberately left alone — it would just as often catch a
# drug or device manufacturer mentioned in the findings as a hospital name,
# and over-redacting clinical content is its own kind of harm here.
_NER_LABELS_TO_REDACT = {"PERSON", "GPE", "LOC", "FAC", "DATE"}

_nlp = None


def _get_nlp():
    global _nlp
    if _nlp is None:
        _nlp = spacy.load("en_core_web_sm")
    return _nlp


Span = tuple[int, int]

REDACTED = "[REDACTED]"


def _merge(text: str, spans: list[Span]) -> list[Span]:
    """Sorted, non-overlapping spans. Spans separated only by spaces are
    joined too, so a first and last name found separately read as one
    redaction rather than two back-to-back tokens."""
    merged: list[Span] = []
    for start, end in sorted(s for s in spans if s[0] < s[1]):
        if merged and not text[merged[-1][1]:start].strip(" \t"):
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _mask(text: str, spans: list[Span]) -> tuple[str, list[Span]]:
    """Replaces each span with the redaction token, and returns alongside it
    the span of the original text that every character of the result stands
    for — what lets a later pass read the already-masked text but still
    report where in the *original* it found something."""
    pieces: list[str] = []
    origins: list[Span] = []
    cursor = 0
    for start, end in spans:
        pieces += [text[cursor:start], REDACTED]
        origins += [(i, i + 1) for i in range(cursor, start)]
        origins += [(start, end)] * len(REDACTED)
        cursor = end
    pieces.append(text[cursor:])
    origins += [(i, i + 1) for i in range(cursor, len(text))]
    return "".join(pieces), origins


def _labeled_field_spans(text: str) -> list[Span]:
    return [m.span("value") for m in _FIELD_REGEX.finditer(text)]


def _narrative_name_spans(text: str) -> list[Span]:
    # Skip "Patient Name:" itself — that's the field label, already handled
    # (and already redacted) by _FIELD_REGEX above. Only redact narrative
    # mentions like "Patient Jane Doe presents...".
    return [
        m.span("name")
        for m in _NARRATIVE_PATIENT_NAME_REGEX.finditer(text)
        if not re.match(r"\s*:", text[m.end():])
    ]


def _entity_spans(text: str) -> list[Span]:
    return [
        (ent.start_char, ent.end_char)
        for ent in _get_nlp()(text).ents
        if ent.label_ in _NER_LABELS_TO_REDACT
    ]


def find_spans(text: str) -> list[Span]:
    """Every part of `text` the four passes would redact, as offsets into it."""
    spans = _merge(text, dlp.find_spans(text))
    for find in (_labeled_field_spans, _narrative_name_spans, _entity_spans):
        # Each pass reads the text with the earlier ones' redactions already
        # applied, then has its own hits mapped back to the original.
        masked, origins = _mask(text, spans)
        found = [(origins[a][0], origins[b - 1][1]) for a, b in find(masked) if a < b]
        spans = _merge(text, spans + found)
    return spans


def deidentify(text: str) -> str:
    return _mask(text, find_spans(text))[0]
