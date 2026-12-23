from django.conf import settings
from django.db import models


class Document(models.Model):
    class Status(models.TextChoices):
        PROCESSING = "processing", "Processing"
        # Text extracted and redactions proposed; nothing goes to the AI until
        # the owner has checked them and confirmed (DocumentViewSet.confirm).
        REVIEW = "review", "Needs review"
        READY = "ready", "Ready"
        FAILED = "failed", "Failed"

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="documents")
    file = models.FileField(upload_to="documents/%Y/%m/")
    original_filename = models.CharField(max_length=255)
    # User-editable label shown in the UI — defaults to original_filename at
    # upload time but can be changed any time; original_filename itself never
    # changes, since it's the provenance record of what was actually uploaded.
    display_name = models.CharField(max_length=255, blank=True)
    # SHA-256 of the file bytes, used to reject a duplicate upload from the
    # same owner. Deliberately scoped per-owner (not a global unique
    # constraint) — a global one would let one user's upload attempt reveal
    # that another user already has the identical file, which is exactly the
    # kind of cross-account leak this app's isolation model exists to prevent.
    content_hash = models.CharField(max_length=64, blank=True, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PROCESSING)
    extracted_text = models.TextField(blank=True)
    # Where each word of extracted_text sits on the page, and which of those
    # words are hidden from the AI — see redaction.py for both shapes.
    layout = models.JSONField(default=dict, blank=True)
    redactions = models.JSONField(default=dict, blank=True)
    # The exact text the owner approved, and the only version of a reviewed
    # document the AI is ever given. Null confirmed_at with status READY means
    # the document predates the review step.
    redacted_text = models.TextField(blank=True)
    redaction_confirmed_at = models.DateTimeField(null=True, blank=True)
    # Language-independent output of the "identify findings + gather real
    # PubMed candidates" pass, cached so switching the annotation language
    # later only needs one more Gemini call, not a full re-run.
    findings = models.JSONField(default=list, blank=True)
    # What identify_findings said the document *is* ({"modality",
    # "body_region"}, only as the document states it) — kept so the on-demand
    # "explain this term" path can search PubMed in the same scan context the
    # automatic pass used, instead of searching the bare selected text.
    search_context = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # The one shared, synthetic document behind the guided product tour —
    # owned by a hidden system account, never a real user's upload. Flagged
    # rather than identified by a hardcoded id (which would vary per
    # environment) so DocumentViewSet.get_queryset can grant every
    # authenticated user read/explain access to this one row without
    # widening access to anyone's real documents.
    is_tour_sample = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["owner", "content_hash"],
                condition=~models.Q(content_hash=""),
                name="unique_owner_content_hash",
            ),
            models.UniqueConstraint(
                fields=["is_tour_sample"],
                condition=models.Q(is_tour_sample=True),
                name="unique_tour_sample",
            ),
        ]

    def __str__(self):
        return f"{self.original_filename} ({self.owner.email})"


class Annotation(models.Model):
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="annotations")
    language = models.CharField(max_length=10, default="en")
    summary = models.TextField(blank=True)
    items = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ["document", "language"]

    def __str__(self):
        return f"{self.document_id} ({self.language})"


class DocumentAccessLog(models.Model):
    """The application-level half of "a full audit trail" — Cloud Audit Logs
    (infra/terraform/audit-logging.tf) already record that *the app's shared
    service account* touched a GCS object or DB row, but every user's access
    goes through that same service account, so GCP's own logs can't tell
    users apart. This is what actually answers "did user X access document
    Y, and when" — the specific claim made in the app's own "How this works"
    copy.

    user/document are SET_NULL, not CASCADE: a genuine audit trail has to
    outlive the thing it's about — deleting a document (or, hypothetically,
    a user) shouldn't erase the historical record that it was once accessed.
    The denormalized snapshot fields are what keep a post-deletion row
    actually readable once the live FK is gone.
    """

    class Action(models.TextChoices):
        UPLOAD = "upload", "Uploaded"
        CONFIRM = "confirm", "Confirmed redactions"
        VIEW = "view", "Viewed"
        DOWNLOAD = "download", "Downloaded"
        DELETE = "delete", "Deleted"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    user_email = models.EmailField()
    document = models.ForeignKey(Document, on_delete=models.SET_NULL, null=True, related_name="access_logs")
    document_display_name = models.CharField(max_length=255)
    action = models.CharField(max_length=10, choices=Action.choices)
    occurred_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-occurred_at"]

    def __str__(self):
        return f"{self.user_email} {self.action} {self.document_display_name} at {self.occurred_at}"

    @classmethod
    def record(cls, user, document, action):
        cls.objects.create(
            user=user,
            user_email=user.email,
            document=document,
            document_display_name=document.display_name,
            action=action,
        )
