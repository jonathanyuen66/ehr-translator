"""The reader-reviewed half of redaction. deidentify.py proposes what to hide;
this module turns that into something a person can check on the page, and turns
their decisions into the exact text the AI is allowed to see.

Everything here works in whole words. The same word list positions the black
bars on screen and builds the redacted text, so the two can't disagree.

Document.layout:
    {"pages": [{"width", "height"}, ...],
     "words": [[page, x0, y0, x1, y1, start, end], ...]}
    Boxes are fractions of the page (origin top left); start/end are offsets
    into Document.extracted_text.

Document.redactions, where a range is an inclusive [first word, last word]:
    {"auto": [range, ...],         what deidentify.py proposed
     "revealed": [index, ...],     which of those the reader chose to show
     "manual": [[range, ...], ...] each phrase they hid, everywhere it occurs}
"""

import re

from .deidentify import REDACTED, deidentify, find_spans

# Han characters count one by one, since OCR groups them into "words"
# arbitrarily; anything else is a run of letters or digits.
_HAN = "\u3400-\u9fff\uf900-\ufaff"
_PIECE = re.compile(rf"[{_HAN}]|[^\W_{_HAN}]+")


def propose(text: str, layout: dict) -> dict:
    """The automatic redactions, widened to whole words."""
    words = layout["words"]
    ranges = []
    for start, end in find_spans(text):
        touched = [i for i, w in enumerate(words) if w[5] < end and w[6] > start]
        if not touched:
            continue
        if ranges and touched[0] <= ranges[-1][1]:
            ranges[-1][1] = max(ranges[-1][1], touched[-1])
        else:
            ranges.append([touched[0], touched[-1]])
    return {"auto": ranges, "revealed": [], "manual": []}


def with_choices(redactions: dict, choices: dict, word_count: int) -> dict:
    """`redactions` updated with what the review screen sent. The proposed
    ranges themselves are never taken from the client. Raises ValueError on
    anything malformed: a range that can't be applied must not be quietly
    dropped, since the reader believes it's hidden."""

    def is_index(value, limit):
        return type(value) is int and 0 <= value < limit

    if not isinstance(choices, dict):
        raise ValueError("Expected an object.")
    revealed, manual = choices.get("revealed"), choices.get("manual")
    if not isinstance(revealed, list) or not all(is_index(i, len(redactions["auto"])) for i in revealed):
        raise ValueError("Invalid 'revealed'.")
    if not isinstance(manual, list) or not all(isinstance(group, list) and group for group in manual):
        raise ValueError("Invalid 'manual'.")
    for group in manual:
        for r in group:
            if not (
                isinstance(r, list) and len(r) == 2 and all(is_index(i, word_count) for i in r) and r[0] <= r[1]
            ):
                raise ValueError("Invalid range in 'manual'.")
    return {"auto": redactions["auto"], "revealed": sorted(set(revealed)), "manual": manual}


def _expand(ranges) -> set[int]:
    return {i for first, last in ranges for i in range(first, last + 1)}


def hidden_words(redactions: dict) -> set[int]:
    revealed = set(redactions["revealed"])
    hidden = _expand(r for i, r in enumerate(redactions["auto"]) if i not in revealed)
    for group in redactions["manual"]:
        hidden |= _expand(group)
    return hidden


def _runs(indexes: set[int]) -> list[list[int]]:
    runs: list[list[int]] = []
    for i in sorted(indexes):
        if runs and i == runs[-1][-1] + 1:
            runs[-1].append(i)
        else:
            runs.append([i])
    return runs


def apply(text: str, layout: dict, redactions: dict) -> str:
    words = layout["words"]
    pieces, cursor = [], 0
    for run in _runs(hidden_words(redactions)):
        pieces += [text[cursor:words[run[0]][5]], REDACTED]
        cursor = words[run[-1]][6]
    return "".join(pieces) + text[cursor:]


def for_review(document) -> dict:
    """What the review screen needs. Each word is sent with the whitespace
    that follows it, so the client can rebuild the redacted text exactly."""
    text, words = document.extracted_text, document.layout["words"]
    following = [w[5] for w in words[1:]] + [len(text)]
    return {
        "pages": document.layout["pages"],
        "words": [
            {"page": w[0], "box": w[1:5], "text": text[w[5]:w[6]], "after": text[w[6]:nxt]}
            for w, nxt in zip(words, following)
        ],
        "redactions": document.redactions,
    }


def _pieces(text: str) -> list[str]:
    return _PIECE.findall(text.casefold())


def _contains(haystack: list[str], needle: list[str]) -> bool:
    return bool(needle) and any(
        haystack[i:i + len(needle)] == needle for i in range(len(haystack) - len(needle) + 1)
    )


def is_private(document, term: str) -> bool:
    """Whether a phrase the reader asked about has to be kept from the AI.

    They select from the original, un-redacted file, so without this a phrase
    they hid by hand could go straight out again. Anything in the text they
    approved is fine by definition; deidentify()'s guess about a phrase on its
    own, with no sentence around it, is only used for phrases that aren't (it
    takes a bare "lymph node" for a person's name)."""
    if document.redaction_confirmed_at is None:
        return deidentify(term) != term

    wanted = _pieces(term)
    # Split at the bars, so words either side of one don't look adjacent.
    visible = [_pieces(part) for part in document.redacted_text.split(REDACTED)]

    def is_visible(phrase):
        return any(_contains(part, phrase) for part in visible)

    if is_visible(wanted):
        return False

    text, words = document.extracted_text, document.layout["words"]
    for run in _runs(hidden_words(document.redactions)):
        phrase = _pieces(text[words[run[0]][5]:words[run[-1]][6]])
        if _contains(phrase, wanted) or _contains(wanted, phrase):
            return True
        # A selection that only partly overlaps ("Doe presents"). Short
        # numbers are skipped: the "14" of a hidden date isn't a reason to
        # refuse "14 mm".
        for piece in set(phrase) & set(wanted):
            telling = len(piece) >= 4 if piece.isdigit() else len(piece) >= 2
            if telling and not is_visible([piece]):
                return True
    return deidentify(term) != term
