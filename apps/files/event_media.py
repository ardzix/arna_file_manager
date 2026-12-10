"""Tenant- and event-scoped photo uploads and private media delivery."""

import re
from datetime import timedelta
from uuid import UUID

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, NotFound, PermissionDenied
from rest_framework.response import Response

from apps.authn.permissions import require_permission

from .event_media_storage import (
    MAX_PHOTO_BYTES,
    PHOTO_TYPES,
    UPLOAD_URL_SECONDS,
    EventMediaStorage,
    EventMediaStorageUnavailable,
)
from .models import EventMediaGrant, EventMediaUpload
from .views import FileAPIView

MANAGE_SCOPE = "storage.event_media.grants.manage"
UPLOAD_SCOPE = "storage.event_media.upload"
READ_SCOPE = "storage.event_media.read"
DELETE_SCOPE = "storage.event_media.delete"
UPLOAD_INTENT_TTL = timedelta(minutes=15)


class EventMediaConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "event_media_conflict"


class EventMediaExpired(APIException):
    status_code = status.HTTP_410_GONE
    default_code = "upload_expired"
    default_detail = "This upload intent has expired. Create a new upload."


class GrantInput(serializers.Serializer):
    organization_id = serializers.UUIDField()
    tenant_id = serializers.UUIDField()
    event_id = serializers.UUIDField()
    service_id = serializers.UUIDField()


class GrantOutput(GrantInput):
    grant_id = serializers.UUIDField()


class UploadInput(serializers.Serializer):
    upload_id = serializers.UUIDField()
    filename = serializers.CharField(max_length=255)
    content_type = serializers.ChoiceField(choices=PHOTO_TYPES)
    size_bytes = serializers.IntegerField(min_value=1, max_value=MAX_PHOTO_BYTES)

    def validate_filename(self, value):
        if value in {".", ".."} or re.search(r"[\\/\x00-\x1f\x7f]", value):
            raise serializers.ValidationError("Use a filename without a path or control characters.")
        return value


class PendingUploadOutput(serializers.Serializer):
    upload_id = serializers.UUIDField()
    status = serializers.ChoiceField(choices=["pending"])
    upload_url = serializers.URLField()
    upload_headers = serializers.DictField(child=serializers.CharField())
    expires_at = serializers.DateTimeField(help_text="Expiration of the signed upload URL.")
    intent_expires_at = serializers.DateTimeField(help_text="Deadline to complete or renew the upload.")


class ReadyUploadOutput(serializers.Serializer):
    upload_id = serializers.UUIDField()
    file_id = serializers.UUIDField(help_text="Private file identifier scoped to this event grant.")
    status = serializers.ChoiceField(choices=["ready"])
    content_type = serializers.CharField()
    size_bytes = serializers.IntegerField()


class UploadReplayOutput(serializers.Serializer):
    upload_id = serializers.UUIDField()
    status = serializers.ChoiceField(choices=["pending", "ready"])
    upload_url = serializers.URLField(required=False)
    upload_headers = serializers.DictField(child=serializers.CharField(), required=False)
    expires_at = serializers.DateTimeField(required=False)
    intent_expires_at = serializers.DateTimeField(required=False)
    file_id = serializers.UUIDField(required=False)
    content_type = serializers.CharField(required=False)
    size_bytes = serializers.IntegerField(required=False)


class DownloadOutput(ReadyUploadOutput):
    url = serializers.URLField(help_text="Short-lived signed URL for the sanitized file.")


def _require_service(request, scope):
    principal = request.user
    if principal.principal_type != "service" or not principal.service_id:
        raise PermissionDenied("An event media service identity is required.")
    require_permission(principal, scope)
    if scope == MANAGE_SCOPE and any(grant in principal.scopes for grant in (UPLOAD_SCOPE, READ_SCOPE, DELETE_SCOPE)):
        raise PermissionDenied("Use a dedicated event media grant provisioner.")
    return principal


def _workspace_claims(principal):
    workspace = {}
    try:
        for key, values in (
            ("organization_id", (principal.org_id, principal.claims.get("organization_id"))),
            ("tenant_id", (principal.tenant_id,)),
        ):
            claim_ids = {UUID(str(value)) for value in values if value is not None}
            if len(claim_ids) > 1:
                raise PermissionDenied("Conflicting organization claims.")
            if claim_ids:
                workspace[key] = claim_ids.pop()
    except (ValueError, TypeError, AttributeError) as exc:
        raise PermissionDenied("Invalid event media workspace claims.") from exc
    return workspace


def _grant(principal, grant_id, *, lock=False, active=True):
    grants = EventMediaGrant.objects.filter(service_id=principal.service_id, **_workspace_claims(principal))
    if active:
        grants = grants.filter(revoked_at__isnull=True)
    if lock:
        grants = grants.select_for_update(no_key=True)
    return get_object_or_404(grants, pk=grant_id)


def _uploads(grant):
    return EventMediaUpload.objects.select_related("grant").select_for_update(of=("self",)).filter(grant=grant)


def _ready(upload):
    return {
        "upload_id": str(upload.upload_id),
        "file_id": str(upload.id),
        "status": "ready",
        "content_type": upload.final_content_type,
        "size_bytes": upload.final_size_bytes,
    }


def _require_pending_time(upload):
    if upload.upload_url_seconds == 0:
        raise EventMediaExpired()


class EventMediaView(FileAPIView):
    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response


class EventMediaGrantCreateView(EventMediaView):
    @swagger_auto_schema(
        operation_summary="Provision a private event media grant",
        request_body=GrantInput,
        responses={200: GrantOutput, 201: GrantOutput, 403: "Provisioning scope required", 409: "Event already bound"},
    )
    @transaction.atomic
    def post(self, request):
        principal = _require_service(request, MANAGE_SCOPE)
        serializer = GrantInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        binding = serializer.validated_data
        if str(binding["service_id"]) == str(principal.service_id):
            raise PermissionDenied("An event media provisioner cannot grant itself access.")
        if any(binding[field] != value for field, value in _workspace_claims(principal).items()):
            raise PermissionDenied("The workspace does not match the provisioner.")

        grant, created = EventMediaGrant.objects.select_for_update(no_key=True).get_or_create(
            event_id=binding["event_id"], defaults=binding,
        )
        if grant.revoked_at is not None or any(getattr(grant, field) != value for field, value in binding.items()):
            raise EventMediaConflict("This event is already bound to an existing media grant.")
        return Response(
            {"grant_id": str(grant.id), **{field: str(value) for field, value in binding.items()}},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class EventMediaGrantRevokeView(EventMediaView):
    @swagger_auto_schema(
        operation_summary="Revoke an event media grant",
        responses={204: "Revoked", 403: "Provisioning scope required", 404: "Grant not found"},
    )
    @transaction.atomic
    def delete(self, request, grant_id):
        principal = _require_service(request, MANAGE_SCOPE)
        grant = get_object_or_404(
            EventMediaGrant.objects.select_for_update(no_key=True), pk=grant_id, **_workspace_claims(principal),
        )
        if grant.revoked_at is None:
            grant.revoked_at = timezone.now()
            grant.save(update_fields=["revoked_at", "updated_at"])
        return Response(status=status.HTTP_204_NO_CONTENT)


class EventMediaUploadCreateView(EventMediaView):
    @swagger_auto_schema(
        operation_summary="Create or renew an event photo upload",
        operation_description="Send an upload UUID for idempotency and PUT the raw file to the returned signed URL. "
                              "A replay of a completed upload returns its ready metadata.",
        request_body=UploadInput,
        responses={
            200: UploadReplayOutput,
            201: PendingUploadOutput,
            409: "Upload metadata conflicts",
            410: "Intent expired",
        },
    )
    @transaction.atomic
    def post(self, request, grant_id):
        principal = _require_service(request, UPLOAD_SCOPE)
        grant = _grant(principal, grant_id)
        serializer = UploadInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        upload_id = data.pop("upload_id")
        storage = EventMediaStorage()
        if not storage.bucket:
            raise EventMediaStorageUnavailable()
        upload, created = _uploads(grant).get_or_create(
            grant=grant, upload_id=upload_id,
            defaults={**data, "storage_bucket": storage.bucket, "expires_at": timezone.now() + UPLOAD_INTENT_TTL},
        )
        if upload.deleted_at is not None:
            raise NotFound("This upload no longer exists.")
        if any(getattr(upload, name) != value for name, value in data.items()):
            raise EventMediaConflict("This upload ID is already bound to different file metadata.")
        _grant(principal, grant_id, lock=True)
        if upload.ready_at is not None:
            return Response(_ready(upload))

        _require_pending_time(upload)
        url_expires_at = timezone.now() + timedelta(seconds=min(UPLOAD_URL_SECONDS, upload.upload_url_seconds))
        return Response(
            {
                "upload_id": str(upload.upload_id),
                "status": "pending",
                "upload_url": storage.sign_upload(upload),
                "upload_headers": {"Content-Type": upload.content_type},
                "expires_at": url_expires_at,
                "intent_expires_at": upload.expires_at,
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class EventMediaUploadCompleteView(EventMediaView):
    @swagger_auto_schema(
        operation_summary="Validate and finalize an event photo",
        operation_description="Returns the same private file UUID on retry. Ready media still requires Wedding moderation.",
        responses={200: ReadyUploadOutput, 400: "Invalid photo", 409: "Staged file missing", 410: "Intent expired"},
    )
    @transaction.atomic
    def post(self, request, grant_id, upload_id):
        principal = _require_service(request, UPLOAD_SCOPE)
        grant = _grant(principal, grant_id)
        upload = get_object_or_404(_uploads(grant), upload_id=upload_id, deleted_at__isnull=True)
        if upload.ready_at is not None:
            _grant(principal, grant_id, lock=True)
            return Response(_ready(upload))
        _require_pending_time(upload)
        final = EventMediaStorage().finalize(upload)
        _grant(principal, grant_id, lock=True)
        upload.final_content_type = final["content_type"]
        upload.final_size_bytes = final["size_bytes"]
        upload.ready_at = timezone.now()
        upload.save(update_fields=["final_content_type", "final_size_bytes", "ready_at", "updated_at"])
        return Response(_ready(upload))


class EventMediaDownloadView(EventMediaView):
    @swagger_auto_schema(
        operation_summary="Sign a download for ready event media",
        responses={200: DownloadOutput, 404: "File or active grant not found"},
    )
    @transaction.atomic
    def get(self, request, grant_id, upload_id=None, file_id=None):
        principal = _require_service(request, READ_SCOPE)
        grant = _grant(principal, grant_id)
        identity = {"upload_id": upload_id} if file_id is None else {"pk": file_id}
        upload = get_object_or_404(
            _uploads(grant), **identity, ready_at__isnull=False, deleted_at__isnull=True,
        )
        _grant(principal, grant_id, lock=True)
        return Response({**_ready(upload), "url": EventMediaStorage().sign_download(upload)})


class EventMediaUploadDeleteView(EventMediaView):
    @swagger_auto_schema(
        operation_summary="Withdraw an event photo",
        operation_description="Hides the photo before attempting object removal. A retry completes a failed removal.",
        responses={204: "Withdrawn", 404: "File not found", 503: "Object store temporarily unavailable"},
    )
    def delete(self, request, grant_id, upload_id):
        principal = _require_service(request, DELETE_SCOPE)
        # A service can honor retention for its own assets after the grant has been revoked.
        grant = _grant(principal, grant_id, active=False)
        with transaction.atomic():
            upload = get_object_or_404(_uploads(grant), upload_id=upload_id)
            if upload.deleted_at is None:
                upload.deleted_at = timezone.now()
                upload.save(update_fields=["deleted_at", "updated_at"])
        if upload.final_cleaned_at is None:
            EventMediaStorage().delete_final(upload)
            EventMediaUpload.objects.filter(pk=upload.pk, grant=grant, final_cleaned_at__isnull=True).update(
                final_cleaned_at=timezone.now(),
            )
        return Response(status=status.HTTP_204_NO_CONTENT)
