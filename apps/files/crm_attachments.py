"""Private, scoped staging and delivery for CRM attachments."""

import re
from contextlib import closing
from urllib.parse import quote
from uuid import UUID

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.response import Response

from .models import CRMAttachment
from .services import S3MultipartService
from .views import FileAPIView
from apps.authn.permissions import require_permission

ATTACHMENT_SCOPE = "storage.crm_attachments"
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
UPLOAD_URL_SECONDS = 600
DOWNLOAD_URL_SECONDS = 60
SAFE_TYPES = ("image/jpeg", "image/png", "application/pdf")


class AttachmentConflict(APIException):
    status_code = 409
    default_code = "attachment_conflict"
    default_detail = "Attachment identity is already in use."


class AttachmentAlreadyCompleted(AttachmentConflict):
    default_code = "attachment_already_completed"
    default_detail = "This attachment is already completed."


class AttachmentUploadMissing(AttachmentConflict):
    default_code = "attachment_upload_missing"
    default_detail = "Upload the attachment before completion."


class StorageUnavailable(APIException):
    status_code = 503
    default_code = "storage_unavailable"
    default_detail = "Private attachment storage is temporarily unavailable."


class AttachmentUploadInput(serializers.Serializer):
    filename = serializers.CharField(max_length=255)
    content_type = serializers.ChoiceField(choices=SAFE_TYPES)
    size_bytes = serializers.IntegerField(min_value=1, max_value=MAX_ATTACHMENT_BYTES)

    def validate_filename(self, filename):
        if filename in (".", "..") or re.search(r"[\\/\x00-\x1f\x7f]", filename):
            raise serializers.ValidationError("Use a filename without a path or control characters.")
        return filename


class AttachmentUploadOutput(serializers.Serializer):
    upload_url = serializers.URLField()
    upload_headers = serializers.DictField(child=serializers.CharField())


class AttachmentMetadata(serializers.Serializer):
    filename = serializers.CharField()
    content_type = serializers.ChoiceField(choices=SAFE_TYPES)
    size_bytes = serializers.IntegerField()


class AttachmentDownloadOutput(AttachmentMetadata):
    url = serializers.URLField()


def _binding(principal, organization_id, tenant_id, attachment_id):
    if principal.principal_type != "service" or not principal.service_id:
        raise PermissionDenied("A CRM storage service identity is required.")
    require_permission(principal, ATTACHMENT_SCOPE)
    if not principal.org_id:
        raise PermissionDenied("An organization-bound service token is required.")
    try:
        for claim in (principal.org_id, principal.claims.get("organization_id")):
            if claim is not None and UUID(claim) != organization_id:
                raise PermissionDenied("Attachment organization does not match the token.")
        if principal.tenant_id is not None and UUID(principal.tenant_id) != tenant_id:
            raise PermissionDenied("Attachment tenant does not match the token.")
    except (ValueError, TypeError, AttributeError) as exc:
        raise PermissionDenied("Invalid attachment ownership in service token.") from exc
    return {
        "service_id": principal.service_id,
        "organization_id": organization_id,
        "tenant_id": tenant_id,
        "attachment_id": attachment_id,
    }


def _matches_format(data, content_type):
    if content_type == "image/jpeg":
        return len(data) >= 11 and data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")
    if content_type == "image/png":
        return (
            len(data) >= 57
            and data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            and data.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82")
        )
    return bool(re.match(rb"%PDF-[12]\.[0-9][\r\n]", data) and data.rstrip().endswith(b"%%EOF"))


class PrivateAttachmentStorage(S3MultipartService):
    def attachment_client(self):
        if not self.bucket or not self._enabled():
            raise StorageUnavailable()
        return self._client(config=Config(
            signature_version="s3v4",
            connect_timeout=3,
            read_timeout=10,
            retries={"total_max_attempts": 1},
            request_checksum_calculation="when_required",
        ))

    def sign_upload(self, attachment):
        try:
            return self.attachment_client().generate_presigned_url(
                ClientMethod="put_object",
                Params={
                    "Bucket": attachment.storage_bucket,
                    "Key": attachment.storage_key("pending"),
                    "ContentLength": attachment.size_bytes,
                    "ContentType": attachment.content_type,
                },
                ExpiresIn=UPLOAD_URL_SECONDS,
            )
        except (BotoCoreError, ClientError) as exc:
            raise StorageUnavailable() from exc

    def complete(self, attachment):
        client = self.attachment_client()
        try:
            staged = client.get_object(Bucket=attachment.storage_bucket, Key=attachment.storage_key("pending"))
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code in {"NoSuchKey", "NotFound", "404"}:
                raise AttachmentUploadMissing() from exc
            raise StorageUnavailable() from exc
        except BotoCoreError as exc:
            raise StorageUnavailable() from exc

        try:
            with closing(staged["Body"]) as body:
                if staged["ContentLength"] != attachment.size_bytes:
                    raise ValidationError("Actual upload size does not match the declared size.")
                data = body.read(attachment.size_bytes + 1)
            if len(data) != attachment.size_bytes or not _matches_format(data, attachment.content_type):
                raise ValidationError("Uploaded content does not match the allowed attachment type and size.")

            # Publish the bytes already checked above, independently of later PUTs to the staging key.
            client.put_object(
                Bucket=attachment.storage_bucket,
                Key=attachment.storage_key("ready"),
                Body=data,
                ContentLength=len(data),
                ContentType=attachment.content_type,
                CacheControl="private, no-store",
            )
        except (BotoCoreError, ClientError) as exc:
            raise StorageUnavailable() from exc

    def sign_download(self, attachment, *, download=False):
        mode = "attachment" if download or attachment.content_type == "application/pdf" else "inline"
        fallback = re.sub(r"[^\w .-]", "_", attachment.filename, flags=re.ASCII)
        encoded_filename = quote(attachment.filename, safe="")
        disposition = f"{mode}; filename=\"{fallback}\"; filename*=UTF-8''{encoded_filename}"
        try:
            return self.attachment_client().generate_presigned_url(
                ClientMethod="get_object",
                Params={
                    "Bucket": attachment.storage_bucket,
                    "Key": attachment.storage_key("ready"),
                    "ResponseContentType": attachment.content_type,
                    "ResponseContentDisposition": disposition,
                    "ResponseCacheControl": "private, no-store",
                },
                ExpiresIn=DOWNLOAD_URL_SECONDS,
            )
        except (BotoCoreError, ClientError) as exc:
            raise StorageUnavailable() from exc


class PrivateAttachmentView(FileAPIView):
    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response


class CRMAttachmentView(PrivateAttachmentView):
    @swagger_auto_schema(request_body=AttachmentUploadInput, responses={200: AttachmentUploadOutput, 201: AttachmentUploadOutput})
    @transaction.atomic
    def post(self, request, organization_id, tenant_id, attachment_id):
        binding = _binding(request.user, organization_id, tenant_id, attachment_id)
        serializer = AttachmentUploadInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        storage = PrivateAttachmentStorage()
        attachment, created = CRMAttachment.objects.select_for_update().get_or_create(
            **binding, defaults={**values, "storage_bucket": storage.bucket},
        )
        if any(getattr(attachment, field) != value for field, value in values.items()):
            raise AttachmentConflict()
        if attachment.ready_at:
            raise AttachmentAlreadyCompleted()
        return Response(
            {
                "upload_url": storage.sign_upload(attachment),
                "upload_headers": {"Content-Type": attachment.content_type},
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    @swagger_auto_schema(responses={200: AttachmentDownloadOutput})
    def get(self, request, organization_id, tenant_id, attachment_id):
        binding = _binding(request.user, organization_id, tenant_id, attachment_id)
        attachment = get_object_or_404(CRMAttachment, **binding, ready_at__isnull=False)
        url = PrivateAttachmentStorage().sign_download(
            attachment, download=request.query_params.get("download") == "1",
        )
        return Response({**AttachmentMetadata(attachment).data, "url": url})


class CRMAttachmentCompleteView(PrivateAttachmentView):
    @swagger_auto_schema(responses={200: AttachmentMetadata})
    @transaction.atomic
    def post(self, request, organization_id, tenant_id, attachment_id):
        binding = _binding(request.user, organization_id, tenant_id, attachment_id)
        attachment = get_object_or_404(CRMAttachment.objects.select_for_update(), **binding)
        if not attachment.ready_at:
            PrivateAttachmentStorage().complete(attachment)
            attachment.ready_at = timezone.now()
            attachment.save(update_fields=["ready_at", "updated_at"])
        return Response(AttachmentMetadata(attachment).data)
