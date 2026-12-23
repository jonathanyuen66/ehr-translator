import io
import shutil
import tempfile
from datetime import timedelta
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from google.cloud import vision as gcv
from rest_framework.test import APITestCase

from accounts.models import User

from . import deidentify, redaction, services, vision
from .models import Annotation, Document, DocumentAccessLog

REPORT = """Patient Name: Jane Doe
Date of Birth: 01/01/1900

HISTORY: Patient Jane Doe presents with a persistent cough. Zorblax Quimby was present.

FINDINGS: A 2.1 cm nodule in the right lower lobe. Zorblax will arrange follow-up."""


def make_pdf(*pages):
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=letter)
    for page in pages:
        for i, line in enumerate(page.split("\n")):
            pdf.drawString(72, 720 - 18 * i, line)
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def words_of(text):
    """A layout for plain text, for tests that don't care about positions."""
    words, cursor = [], 0
    for word in text.split():
        start = text.index(word, cursor)
        cursor = start + len(word)
        words.append([0, 0, 0, 1, 1, start, cursor])
    return {"pages": [{"width": 1, "height": 1}], "words": words}


@mock.patch.object(deidentify.dlp, "find_spans", return_value=[])
class FindSpansTests(SimpleTestCase):
    def test_matches_the_published_example(self, _):
        # The before/after pair shown to users in HowItWorks.jsx.
        before = (
            "Patient Name: Jane Doe\nDate of Birth: 01/01/1900\nMRN: 4471002\n"
            "Address: 123 Main Street, Springfield, IL 62701\n\n"
            "CLINICAL HISTORY: Patient Jane Doe presents with a persistent cough.\n\n"
            "FINDINGS: A 2.1 cm nodule is noted in the right lower lobe, concerning for malignancy."
        )
        after = (
            "Patient Name: [REDACTED]\nDate of Birth: [REDACTED]\nMRN: [REDACTED]\n"
            "Address: [REDACTED]\n\n"
            "CLINICAL HISTORY: Patient [REDACTED] presents with a persistent cough.\n\n"
            "FINDINGS: A 2.1 cm nodule is noted in the right lower lobe, concerning for malignancy."
        )
        self.assertEqual(deidentify.deidentify(before), after)

    def test_offsets_point_into_the_original_text(self, dlp):
        # An early redaction shorter/longer than its token must not shift later ones.
        dlp.return_value = [(0, 2)]
        text = "Al was seen.\nMRN: 4471002\nStable."
        self.assertIn("4471002", [text[a:b] for a, b in deidentify.find_spans(text)])

    def test_dlp_failure_propagates(self, dlp):
        dlp.side_effect = RuntimeError("DLP down")
        with self.assertRaises(RuntimeError):
            deidentify.find_spans("Jane Doe")


class ExtractionTests(SimpleTestCase):
    def test_pdf_words_line_up_with_text_and_page(self):
        file = SimpleUploadedFile("r.pdf", make_pdf(REPORT, "Second page"))
        text, layout = services.extract_text(file)
        self.assertEqual([text[w[5]:w[6]] for w in layout["words"]], text.split())
        self.assertEqual(len(layout["pages"]), 2)
        self.assertEqual(layout["words"][-1][0], 1)
        first = layout["words"][0]
        self.assertAlmostEqual(first[1], 72 / 612, places=2)
        self.assertAlmostEqual(first[4], (792 - 720) / 792, delta=0.01)

    def test_cropped_pdf_positions_are_relative_to_what_is_shown(self):
        from reportlab.pdfgen import canvas

        buffer = io.BytesIO()
        pdf = canvas.Canvas(buffer, pagesize=(612, 792))
        pdf.setCropBox((50, 300, 500, 700))
        pdf.drawString(95, 500, "Maria")
        pdf.save()
        _, layout = services.extract_text(SimpleUploadedFile("r.pdf", buffer.getvalue()))
        self.assertEqual(layout["pages"], [{"width": 450.0, "height": 400.0}])
        _, x0, _, _, y1, _, _ = layout["words"][0]
        self.assertAlmostEqual(x0, 45 / 450, places=3)
        self.assertAlmostEqual(y1, 200 / 400, delta=0.02)

    def test_ocr_words_line_up_with_text(self):
        breaks = gcv.TextAnnotation.DetectedBreak.BreakType

        def word(text, x, brk):
            symbols = [gcv.Symbol(text=c) for c in text]
            if brk:
                symbols[-1].property.detected_break.type_ = brk
            box = [gcv.Vertex(x=x, y=10), gcv.Vertex(x=x + 20, y=10), gcv.Vertex(x=x + 20, y=30), gcv.Vertex(x=x, y=30)]
            return gcv.Word(symbols=symbols, bounding_box=gcv.BoundingPoly(vertices=box))

        words = [word("Jane", 0, breaks.SPACE), word("Doe", 30, None), word(".", 60, breaks.LINE_BREAK)]
        page = gcv.Page(width=100, height=100, blocks=[gcv.Block(paragraphs=[gcv.Paragraph(words=words)])])
        text, out = vision._read_words(gcv.TextAnnotation(pages=[page]))
        self.assertEqual(text, "Jane Doe.\n")
        self.assertEqual([text[w[5]:w[6]] for w in out], ["Jane", "Doe", "."])
        self.assertEqual(out[1][1:5], [0.3, 0.1, 0.5, 0.3])


class RedactionTests(SimpleTestCase):
    text = "Jane Doe, seen 3 months ago. Stable."
    layout = words_of(text)
    proposed = {"auto": [[0, 1], [3, 4]], "revealed": [], "manual": []}

    def test_proposals_cover_whole_words(self):
        with mock.patch.object(redaction, "find_spans", return_value=[(1, 3), (6, 7)]):
            self.assertEqual(redaction.propose(self.text, self.layout)["auto"], [[0, 0], [1, 1]])

    def test_apply(self):
        self.assertEqual(
            redaction.apply(self.text, self.layout, self.proposed), "[REDACTED] seen [REDACTED] ago. Stable."
        )

    def test_revealing_and_hiding(self):
        choices = redaction.with_choices(self.proposed, {"revealed": [1], "manual": [[[6, 6]]]}, 7)
        self.assertEqual(
            redaction.apply(self.text, self.layout, choices), "[REDACTED] seen 3 months ago. [REDACTED]"
        )

    def test_hiding_beats_revealing(self):
        choices = redaction.with_choices(self.proposed, {"revealed": [0], "manual": [[[1, 1]]]}, 7)
        self.assertNotIn("Doe", redaction.apply(self.text, self.layout, choices))

    def test_bad_choices_are_rejected_not_dropped(self):
        for bad in (
            None,
            {},
            {"revealed": [], "manual": [[[5, 7]]]},
            {"revealed": [], "manual": [[[2, 1]]]},
            {"revealed": [], "manual": [[[-1, 1]]]},
            {"revealed": [], "manual": [[["0", 1]]]},
            {"revealed": [], "manual": [[]]},
            {"revealed": [2], "manual": []},
            {"revealed": [True], "manual": []},
        ):
            with self.assertRaises(ValueError, msg=bad):
                redaction.with_choices(self.proposed, bad, 7)


@mock.patch.object(redaction, "deidentify", side_effect=lambda t: t.replace("3 months", "[REDACTED]"))
class IsPrivateTests(SimpleTestCase):
    def document(self, manual=(), revealed=()):
        text = "Jane Doe, a retired pilot, seen 3 months ago on 03/14/1968. A 14 mm nodule. The pilot study."
        document = Document(extracted_text=text, layout=words_of(text), redaction_confirmed_at=timezone.now())
        document.redactions = {"auto": [[0, 1], [6, 7], [10, 10]], "revealed": list(revealed), "manual": list(manual)}
        document.redacted_text = redaction.apply(text, document.layout, document.redactions)
        return document

    def test_hidden_phrases_are_refused(self, _):
        document = self.document(manual=[[[3, 4]]])
        for term in ("Jane Doe", "doe", "Doe seen", "retired pilot", "retired", "03/14/1968"):
            self.assertTrue(redaction.is_private(document, term), term)

    def test_visible_words_are_allowed(self, _):
        document = self.document(manual=[[[3, 4]]])
        for term in ("14 mm nodule", "nodule", "pilot study"):
            self.assertFalse(redaction.is_private(document, term), term)

    def test_revealed_phrases_are_allowed(self, _):
        self.assertTrue(redaction.is_private(self.document(), "3 months"))
        self.assertFalse(redaction.is_private(self.document(revealed=[1]), "3 months"))

    def test_automatic_check_only_applies_outside_the_approved_text(self, deidentify):
        deidentify.side_effect = lambda t: "[REDACTED]"
        self.assertFalse(redaction.is_private(self.document(), "nodule"))
        self.assertTrue(redaction.is_private(self.document(), "Alan Webb"))


@mock.patch.object(deidentify.dlp, "find_spans", return_value=[])
class ReviewFlowTests(APITestCase):
    def setUp(self):
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media)
        overrides = override_settings(
            STORAGES={
                "default": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": media}},
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            }
        )
        overrides.enable()
        self.addCleanup(overrides.disable)

        self.gemini = {}
        for name, value in {
            "identify_findings": {"context": {}, "findings": [{"term": "nodule", "concept": "", "synonyms": []}]},
            "generate_annotations": {"summary": "A summary", "items": [{"term": "nodule", "explanation": "A lump"}]},
        }.items():
            patch = mock.patch.object(services.gemini, name, return_value=value)
            self.gemini[name] = patch.start()
            self.addCleanup(patch.stop)
        for target, name, kwargs in (
            (services.pubmed, "search_many", {"return_value": []}),
            (services.translate, "translate_texts", {"side_effect": lambda texts, language: texts}),
        ):
            patch = mock.patch.object(target, name, **kwargs)
            patch.start()
            self.addCleanup(patch.stop)

        self.user = User.objects.create(email="a@example.com")
        self.client.force_authenticate(self.user)

    def upload(self, content=None):
        response = self.client.post(
            "/api/documents/", {"file": SimpleUploadedFile("r.pdf", content or make_pdf(REPORT))}
        )
        self.assertEqual(response.status_code, 201, response.content)
        return response.data["id"]

    def post(self, pk, action, manual=(), revealed=()):
        return self.client.post(
            f"/api/documents/{pk}/{action}/", {"manual": list(manual), "revealed": list(revealed)}, format="json"
        )

    def find(self, pk, word):
        words = self.client.get(f"/api/documents/{pk}/review/").data["words"]
        return [[[i, i]] for i, w in enumerate(words) if w["text"] == word]

    def test_upload_stops_before_the_ai(self, _):
        pk = self.upload()
        self.assertEqual(Document.objects.get(pk=pk).status, "review")
        self.gemini["identify_findings"].assert_not_called()
        self.assertEqual(self.client.get(f"/api/documents/{pk}/annotations/").status_code, 404)
        self.assertEqual(
            self.client.post(f"/api/documents/{pk}/explain/", {"term": "nodule"}, format="json").status_code, 409
        )
        self.gemini["generate_annotations"].assert_not_called()

    def test_ai_gets_exactly_the_approved_text(self, _):
        pk = self.upload()
        response = self.post(pk, "confirm", manual=self.find(pk, "Zorblax") + self.find(pk, "Quimby"))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.data["status"], "ready")

        document = Document.objects.get(pk=pk)
        for word in ("Jane", "Doe", "1900", "Zorblax", "Quimby"):
            self.assertNotIn(word, document.redacted_text)
        self.assertEqual(self.gemini["identify_findings"].call_args.args[0], document.redacted_text)
        self.assertEqual(self.gemini["generate_annotations"].call_args.args[1], document.redacted_text)
        self.assertEqual(Annotation.objects.filter(document=document).count(), 3)
        self.assertTrue(DocumentAccessLog.objects.filter(document=document, action="confirm").exists())

        refused = self.client.post(f"/api/documents/{pk}/explain/", {"term": "Zorblax"}, format="json")
        self.assertEqual(refused.status_code, 400)

    def test_choices_are_saved_between_visits(self, _):
        pk = self.upload()
        manual = self.find(pk, "Quimby")
        self.assertEqual(self.post(pk, "review", manual=manual).status_code, 204)
        saved = self.client.get(f"/api/documents/{pk}/review/").data["redactions"]
        self.assertEqual(saved["manual"], manual)

    def test_confirming_is_final(self, _):
        pk = self.upload()
        self.assertEqual(self.post(pk, "confirm").status_code, 200)
        self.assertEqual(self.post(pk, "confirm").status_code, 409)
        self.assertEqual(self.post(pk, "review").status_code, 409)
        self.assertEqual(self.gemini["identify_findings"].call_count, 1)

    def test_malformed_choices_never_reach_the_ai(self, _):
        pk = self.upload()
        self.assertEqual(self.post(pk, "confirm", manual=[[[0, 9999]]]).status_code, 400)
        self.assertEqual(self.client.post(f"/api/documents/{pk}/confirm/", {}, format="json").status_code, 400)
        self.gemini["identify_findings"].assert_not_called()

    def test_ai_failure_returns_to_review_with_choices_kept(self, _):
        pk = self.upload()
        manual = self.find(pk, "Quimby")
        self.gemini["identify_findings"].side_effect = RuntimeError("down")
        self.assertEqual(self.post(pk, "confirm", manual=manual).status_code, 502)
        document = Document.objects.get(pk=pk)
        self.assertEqual((document.status, document.redactions["manual"]), ("review", manual))
        self.gemini["identify_findings"].side_effect = None
        self.assertEqual(self.post(pk, "confirm", manual=manual).status_code, 200)

    def test_stalled_generation_returns_to_review(self, _):
        pk = self.upload()
        Document.objects.filter(pk=pk).update(
            status="processing", redaction_confirmed_at=timezone.now() - timedelta(hours=1)
        )
        self.assertEqual(self.client.get("/api/documents/").data[0]["status"], "review")

    def test_nothing_readable_or_dlp_down_fails_closed(self, dlp):
        self.assertEqual(Document.objects.get(pk=self.upload(make_pdf(""))).status, "failed")
        dlp.side_effect = RuntimeError("DLP down")
        pk = self.upload()
        self.assertEqual(Document.objects.get(pk=pk).status, "failed")
        self.assertEqual(self.post(pk, "confirm").status_code, 409)

    def test_other_users_cannot_review(self, _):
        pk = self.upload()
        self.client.force_authenticate(User.objects.create(email="b@example.com"))
        self.assertEqual(self.client.get(f"/api/documents/{pk}/review/").status_code, 404)
        self.assertEqual(self.post(pk, "confirm").status_code, 404)

    def test_older_tour_sample_gets_a_practice_review(self, _):
        pk = self.upload()
        Document.objects.filter(pk=pk).update(is_tour_sample=True, status="ready", layout={}, redactions={})
        self.client.force_authenticate(User.objects.create(email="b@example.com"))
        data = self.client.get(f"/api/documents/{pk}/review/").data
        self.assertTrue(data["words"] and data["redactions"]["auto"])
        self.assertEqual(self.post(pk, "confirm").status_code, 403)
        self.assertEqual(self.post(pk, "review").status_code, 403)

    def test_documents_from_before_reviews_still_work(self, _):
        document = Document(extracted_text=REPORT, status="ready")
        self.assertNotIn("Jane", services.text_for_ai(document))
        document.status = "review"
        with self.assertRaises(RuntimeError):
            services.text_for_ai(document)
