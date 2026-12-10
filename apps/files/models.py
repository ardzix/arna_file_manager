import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class OwnerScope(models.TextChoices):
    USER = "user", "User"
    ORG = "org", "Organization"
    SERVICE = "service", "Service"


class Visibility(models.TextChoices):
    PRIVATE = "private", "Private"
    ORG = "org", "Organization"
    PUBLIC = "public", "Public"
    SHARED = "shared", "Shared"


class FileStatus(models.TextChoices):
    UPLOAD_PENDING = "upload_pending", "Upload Pending"
    UPLOADING = "uploading", "Uploading"
    ACTIVE = "active", "Active"
    FAILED = "failed", "Failed"
    ABORTED = "aborted", "Aborted"
    DELETED = "deleted", "Deleted"


class MultipartStatus(models.TextChoices):
    INITIATED = "initiated", "Initiated"
    UPLOADING = "uploading", "Uploading"
    COMPLETED = "completed", "Completed"
    ABORTED = "aborted", "Aborted"
    EXPIRED = "expired", "Expired"
    FAILED = "failed", "Failed"


class TimestampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class CRMAttachment(TimestampedModel):
    """Private CRM media, separate from the file browser and public sharing routes."""

    attachment_id = models.UUIDField()
    organization_id = models.UUIDField()
    tenant_id = models.UUIDField()
    service_id = models.UUIDField()
    filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=32)
    size_bytes = models.PositiveIntegerField()
    storage_bucket = models.CharField(max_length=255)
    ready_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["service_id", "organization_id", "tenant_id", "attachment_id"],
                name="crm_attachment_service_tenant_id",
            ),
        ]

    def storage_key(self, stage):
        return (
            f"crm-attachments/{stage}/{self.service_id}/{self.organization_id}/"
            f"{self.tenant_id}/{self.attachment_id}"
        )


class EventMediaGrant(TimestampedModel):
    """An immutable tenant/event binding approved by the event provisioner."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization_id = models.UUIDField()
    tenant_id = models.UUIDField()
    event_id = models.UUIDField(unique=True)
    service_id = models.UUIDField()
    revoked_at = models.DateTimeField(null=True, blank=True)


class EventMediaUpload(TimestampedModel):
    """A private photo intent and its sanitized result, owned by its grant."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    grant = models.ForeignKey(EventMediaGrant, on_delete=models.PROTECT, related_name="uploads")
    upload_id = models.UUIDField()
    filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=32)
    size_bytes = models.PositiveIntegerField()
    storage_bucket = models.CharField(max_length=255)
    expires_at = models.DateTimeField()
    ready_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    staged_cleaned_at = models.DateTimeField(null=True, blank=True)
    final_cleaned_at = models.DateTimeField(null=True, blank=True)
    final_content_type = models.CharField(max_length=32, blank=True, default="")
    final_size_bytes = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["grant", "upload_id"], name="event_media_grant_upload_id"),
        ]
        indexes = [
            models.Index(
                fields=["expires_at"], condition=models.Q(staged_cleaned_at__isnull=True),
                name="event_media_stage_cleanup_idx",
            ),
            models.Index(
                fields=["deleted_at"],
                condition=models.Q(deleted_at__isnull=False, final_cleaned_at__isnull=True),
                name="event_media_final_cleanup_idx",
            ),
        ]

    @property
    def status(self):
        if self.deleted_at is not None:
            return "deleted"
        return "ready" if self.ready_at is not None else "pending"

    @property
    def upload_url_seconds(self):
        return max(0, int((self.expires_at - timezone.now()).total_seconds()))

    def _storage_key(self, stage):
        grant = self.grant
        return f"event-media/{stage}/{grant.organization_id}/{grant.tenant_id}/{grant.event_id}/{self.id}"

    @property
    def staging_key(self):
        return self._storage_key("staging")

    @property
    def final_key(self):
        return self._storage_key("final")


class Folder(TimestampedModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="children")
    owner_scope = models.CharField(max_length=10, choices=OwnerScope.choices)
    owner_user_id = models.UUIDField(null=True, blank=True)
    owner_org_id = models.UUIDField(null=True, blank=True)
    owner_tenant_id = models.UUIDField(null=True, blank=True)
    name = models.CharField(max_length=255)
    created_by_user_id = models.UUIDField(null=True, blank=True)
    created_by_device_id = models.UUIDField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["owner_scope", "owner_user_id"]),
            models.Index(fields=["owner_scope", "owner_org_id"]),
            models.Index(fields=['owner_org_id', 'owner_tenant_id', 'deleted_at'], name='folder_org_tenant_idx'),
            models.Index(fields=["parent"]),
        ]

    def clean(self):
        if self.owner_scope == OwnerScope.USER and not self.owner_user_id:
            raise ValidationError("owner_user_id is required for user scope.")
        if self.owner_scope == OwnerScope.ORG and not self.owner_org_id:
            raise ValidationError("owner_org_id is required for org scope.")
        if self.owner_scope == OwnerScope.USER and self.owner_org_id:
            raise ValidationError("owner_org_id must be null for user scope.")
        if self.owner_scope == OwnerScope.ORG and self.owner_user_id:
            raise ValidationError("owner_user_id must be null for org scope.")
        if self.owner_tenant_id and self.owner_scope != OwnerScope.ORG:
            raise ValidationError('Tenant ownership requires org scope.')
        if self.parent and any(getattr(self, name) != getattr(self.parent, name) for name in
                               ('owner_scope', 'owner_user_id', 'owner_org_id', 'owner_tenant_id')):
            raise ValidationError('Parent folder must have the same ownership and workspace.')

    def __str__(self) -> str:
        return f"{self.name} ({self.owner_scope})"


class FileAsset(TimestampedModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    folder = models.ForeignKey(Folder, null=True, blank=True, on_delete=models.SET_NULL, related_name="files")
    owner_scope = models.CharField(max_length=10, choices=OwnerScope.choices)
    owner_user_id = models.UUIDField(null=True, blank=True)
    owner_org_id = models.UUIDField(null=True, blank=True)
    owner_tenant_id = models.UUIDField(null=True, blank=True)
    owner_service_id = models.UUIDField(null=True, blank=True)
    created_by_user_id = models.UUIDField(null=True, blank=True)
    created_by_service_id = models.UUIDField(null=True, blank=True)
    created_by_device_id = models.UUIDField(null=True, blank=True)

    visibility = models.CharField(max_length=10, choices=Visibility.choices, default=Visibility.PRIVATE)
    status = models.CharField(max_length=20, choices=FileStatus.choices, default=FileStatus.UPLOAD_PENDING)

    original_name = models.CharField(max_length=255)
    display_name = models.CharField(max_length=255)
    extension = models.CharField(max_length=32, blank=True, default="")
    mime_type = models.CharField(max_length=255)
    size_bytes = models.BigIntegerField(null=True, blank=True)

    storage_bucket = models.CharField(max_length=255)
    storage_key = models.CharField(max_length=1024, unique=True)
    storage_version_id = models.CharField(max_length=255, null=True, blank=True)
    etag = models.CharField(max_length=255, null=True, blank=True)
    stable_url = models.URLField(max_length=512, unique=True)

    completed_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["owner_scope", "owner_user_id", "status"]),
            models.Index(fields=["owner_scope", "owner_org_id", "status"]),
            models.Index(fields=['owner_org_id', 'owner_tenant_id', 'status'], name='file_org_tenant_idx'),
            models.Index(fields=["owner_scope", "owner_service_id", "status"]),
            models.Index(fields=["folder", "status"]),
            models.Index(fields=["visibility", "status"]),
        ]

    def _build_stable_url(self) -> str:
        return f"{settings.STORAGE_PUBLIC_BASE_URL.rstrip('/')}/{self.id}"

    def full_clean(self, exclude=None, validate_unique=True, validate_constraints=True):
        if not self.stable_url and self.id:
            self.stable_url = self._build_stable_url()
        super().full_clean(
            exclude=exclude,
            validate_unique=validate_unique,
            validate_constraints=validate_constraints,
        )

    def clean(self):
        if not self.stable_url and self.id:
            self.stable_url = self._build_stable_url()

        if self.owner_scope == OwnerScope.USER and not self.owner_user_id:
            raise ValidationError("owner_user_id is required for user scope.")
        if self.owner_scope == OwnerScope.ORG and not self.owner_org_id:
            raise ValidationError("owner_org_id is required for org scope.")
        if self.owner_scope == OwnerScope.SERVICE and not self.owner_service_id:
            raise ValidationError("owner_service_id is required for service scope.")
        if self.owner_scope == OwnerScope.USER and self.owner_org_id:
            raise ValidationError("owner_org_id must be null for user scope.")
        if self.owner_scope == OwnerScope.ORG and self.owner_user_id:
            raise ValidationError("owner_user_id must be null for org scope.")
        if self.owner_scope != OwnerScope.SERVICE and self.owner_service_id:
            raise ValidationError("owner_service_id is only valid for service scope.")
        if self.visibility == Visibility.ORG and self.owner_scope != OwnerScope.ORG:
            raise ValidationError("org visibility is only valid for org-owned files.")
        if self.owner_tenant_id and self.owner_scope != OwnerScope.ORG:
            raise ValidationError('Tenant ownership requires org scope.')
        if self.folder and any(getattr(self, name) != getattr(self.folder, name) for name in
                               ('owner_scope', 'owner_user_id', 'owner_org_id', 'owner_tenant_id')):
            raise ValidationError('File and folder must have the same ownership and workspace.')

    def save(self, *args, **kwargs):
        if not self.stable_url:
            self.stable_url = self._build_stable_url()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.display_name} ({self.id})"


class MultipartUpload(TimestampedModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    file = models.OneToOneField(FileAsset, on_delete=models.CASCADE, related_name="multipart_upload")
    provider_upload_id = models.CharField(max_length=255)
    part_size_bytes = models.BigIntegerField()
    parts_expected = models.IntegerField(null=True, blank=True)
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=20, choices=MultipartStatus.choices, default=MultipartStatus.INITIATED)

    class Meta:
        indexes = [models.Index(fields=["status", "expires_at"])]

    def __str__(self) -> str:
        return f"{self.file_id} / {self.provider_upload_id}"


class MultipartUploadPart(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    multipart_upload = models.ForeignKey(MultipartUpload, on_delete=models.CASCADE, related_name="parts")
    part_number = models.IntegerField()
    etag = models.CharField(max_length=255)
    size_bytes = models.BigIntegerField(null=True, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("multipart_upload", "part_number")

    def __str__(self) -> str:
        return f"{self.multipart_upload_id}:{self.part_number}"


class FileShare(TimestampedModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    file = models.ForeignKey(FileAsset, on_delete=models.CASCADE, related_name="shares")
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_by_user_id = models.UUIDField(null=True, blank=True)
    created_by_service_id = models.UUIDField(null=True, blank=True)
    created_by_device_id = models.UUIDField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["token_hash", "expires_at", "revoked_at"])]
