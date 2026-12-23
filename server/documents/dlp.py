import logging

from django.conf import settings
from google.cloud import dlp_v2

logger = logging.getLogger(__name__)

# Built-in Cloud DLP infoTypes covering the HIPAA identifiers most likely to
# show up in free-flowing clinical narrative (as opposed to the labeled
# header fields deidentify.py's own regex pass already handles). Medical
# record numbers aren't included — DLP has no reliable built-in infoType for
# them since the format varies per institution, and that's already covered by
# the labeled-field regex pass.
_INFO_TYPES = [
    "PERSON_NAME",
    "DATE_OF_BIRTH",
    "AGE",
    "DATE",
    "PHONE_NUMBER",
    "EMAIL_ADDRESS",
    "STREET_ADDRESS",
    "LOCATION",
    "US_SOCIAL_SECURITY_NUMBER",
    "US_HEALTHCARE_NPI",
    "US_DRIVERS_LICENSE_NUMBER",
    "US_PASSPORT",
]

_client = None
_warned_not_configured = False


def _get_client():
    global _client
    if _client is None:
        _client = dlp_v2.DlpServiceClient()
    return _client


def find_spans(text: str) -> list[tuple[int, int]]:
    """First pass of the redaction pipeline: run the raw extracted text
    through Cloud DLP's pre-built HIPAA-identifier detectors, returning the
    (start, end) offsets of everything it flags. Offsets rather than
    already-redacted text because the review screen has to draw each
    redaction on the page, and let the reader undo it, before anything is
    actually removed. This is a defense-in-depth layer, not a replacement for
    the passes in deidentify.py — DLP's generic detectors and the app's
    clinical-context-aware regex/NER catch different things.

    Skips (with a one-time warning) if DLP_PROJECT_ID isn't configured, so
    local dev works without GCP credentials. In any deployed environment this
    must be configured — see README. If DLP_PROJECT_ID *is* configured but
    the API call itself fails, the exception is left to propagate: callers
    must not treat that as "nothing to redact", since silently falling
    through to just the second pass on an API failure would be a silent
    coverage gap, not a graceful degradation. The same goes for a truncated
    findings list.
    """
    if not text:
        return []

    if not settings.DLP_PROJECT_ID:
        global _warned_not_configured
        if not _warned_not_configured:
            logger.warning(
                "DLP_PROJECT_ID is not set — skipping the Cloud DLP redaction "
                "pass. This is fine for local dev but must be configured "
                "before processing any real patient data."
            )
            _warned_not_configured = True
        return []

    response = _get_client().inspect_content(
        request={
            "parent": f"projects/{settings.DLP_PROJECT_ID}/locations/global",
            "inspect_config": {"info_types": [{"name": name} for name in _INFO_TYPES]},
            "item": {"value": text},
        }
    )
    if response.result.findings_truncated:
        raise RuntimeError("Cloud DLP returned a truncated list of findings.")
    # codepoint_range, not byte_range: Python strings index by code point.
    return [
        (f.location.codepoint_range.start, f.location.codepoint_range.end)
        for f in response.result.findings
    ]
