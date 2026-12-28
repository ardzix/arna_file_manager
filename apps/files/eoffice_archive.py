"""Private E-Office PDFs, bound to a tenant-specific SSO service account."""

import re
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from django.http import HttpResponse
from rest_framework.exceptions import NotFound, ParseError, PermissionDenied, UnsupportedMediaType
from rest_framework.response import Response

from .crm_attachments import PrivateAttachmentStorage, PrivateAttachmentView, StorageUnavailable
from apps.authn.permissions import require_permission

MAX_PDF_BYTES = 20 * 1024 * 1024
MISSING = {"NoSuchKey", "NotFound", "404"}


def service_key(principal, organization_id, tenant_id, artifact_id, operation):
    if principal.principal_type != "service" or not principal.service_id:
        raise PermissionDenied("An E-Office archive service identity is required.")
    require_permission(principal, f"storage.eoffice_archive.{operation}")
    try:
        org = UUID(principal.org_id)
        tenant = UUID(principal.tenant_id)
        service = UUID(principal.service_id)
        if principal.claims.get("organization_id") is not None:
            if UUID(principal.claims["organization_id"]) != org:
                raise ValueError("Conflicting organization")
    except (TypeError, ValueError, AttributeError) as exc:
        raise PermissionDenied("A workspace-bound archive credential is required.") from exc
    if org != organization_id or tenant != tenant_id:
        raise PermissionDenied("This credential is bound to a different workspace.")
    return f"eoffice-archive/{service}/{org}/{tenant}/{artifact_id}.pdf"


def storage_error(error_code):
    if error_code in MISSING:
        raise NotFound("Archive PDF not found.")
    raise StorageUnavailable()


class EOfficeArchiveView(PrivateAttachmentView):
    def put(self, request, organization_id, tenant_id, artifact_id):
        key = service_key(request.user, organization_id, tenant_id, artifact_id, "write")
        if request.content_type != "application/pdf":
            raise UnsupportedMediaType(request.content_type)
        try:
            size = int(request.META.get("CONTENT_LENGTH") or "0")
        except ValueError as exc:
            raise ParseError("Invalid content length.") from exc
        if size <= 0 or size > MAX_PDF_BYTES:
            raise ParseError("Invalid PDF size.")
        data = request.stream.read(MAX_PDF_BYTES + 1)
        if len(data) != size or not re.match(rb"%PDF-[12]\.[0-9][\r\n]", data) or not data.rstrip().endswith(b"%%EOF"):
            raise ParseError("Invalid archive PDF.")
        storage = PrivateAttachmentStorage()
        try:
            storage.attachment_client().put_object(
                Bucket=storage.bucket, Key=key, Body=data, ContentType="application/pdf",
                ContentLength=size, CacheControl="private, no-store", IfNoneMatch="*",
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code in {"PreconditionFailed", "412", "ConditionalRequestConflict", "409"}:
                return Response({"error": "artifact_exists"}, status=409)
            storage_error(code)
        except BotoCoreError as exc:
            raise StorageUnavailable() from exc
        return Response(status=201)

    def get(self, request, organization_id, tenant_id, artifact_id):
        key = service_key(request.user, organization_id, tenant_id, artifact_id, "read")
        storage = PrivateAttachmentStorage()
        try:
            obj = storage.attachment_client().get_object(Bucket=storage.bucket, Key=key)
            with obj["Body"] as body:
                data = body.read(MAX_PDF_BYTES + 1)
            if len(data) != obj["ContentLength"] or len(data) > MAX_PDF_BYTES:
                raise StorageUnavailable()
        except ClientError as exc:
            storage_error(exc.response.get("Error", {}).get("Code"))
        except BotoCoreError as exc:
            raise StorageUnavailable() from exc
        response = HttpResponse(data, content_type="application/pdf")
        response["Content-Disposition"] = 'attachment; filename="document.pdf"'
        response["X-Content-Type-Options"] = "nosniff"
        return response

    def delete(self, request, organization_id, tenant_id, artifact_id):
        key = service_key(request.user, organization_id, tenant_id, artifact_id, "cleanup")
        storage = PrivateAttachmentStorage()
        try:
            storage.attachment_client().delete_object(Bucket=storage.bucket, Key=key)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in MISSING:
                raise StorageUnavailable() from exc
        except BotoCoreError as exc:
            raise StorageUnavailable() from exc
        return Response(status=204)
