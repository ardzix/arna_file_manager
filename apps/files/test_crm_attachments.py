import base64
import io
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from unittest.mock import patch

import jwt
from botocore.config import Config
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.authn.authentication import TokenPrincipal

from .crm_attachments import ATTACHMENT_SCOPE, MAX_ATTACHMENT_BYTES, PrivateAttachmentStorage
from .models import CRMAttachment


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aGk0AAAAASUVORK5CYII="
)


class CRMAttachmentTests(TestCase):
    def setUp(self):
        self.organization_id = uuid4()
        self.tenant_id = uuid4()
        self.attachment_id = uuid4()
        self.principal = TokenPrincipal(
            principal_type="service", user_id=None, service_id=str(uuid4()),
            org_id=str(self.organization_id), tenant_id=None, org_name=None,
            roles=[], permissions=[], scopes=[ATTACHMENT_SCOPE], is_owner=False, claims={},
        )
        self.path = f"/api/v1/crm-attachments/{self.organization_id}/{self.tenant_id}/{self.attachment_id}"
        self.metadata = {"filename": "contoh.png", "content_type": "image/png", "size_bytes": len(PNG)}
        self.client = APIClient()
        self.client.force_authenticate(user=self.principal)
        patcher = patch("apps.files.crm_attachments.PrivateAttachmentStorage.attachment_client")
        self.s3 = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.s3.generate_presigned_url.return_value = "https://storage.example.test/attachment?signature=example"

    def begin(self, **overrides):
        return self.client.post(self.path, {**self.metadata, **overrides}, format="json")

    def stage(self, data=PNG, declared_size=None):
        self.s3.get_object.return_value = {
            "Body": io.BytesIO(data),
            "ContentLength": len(data) if declared_size is None else declared_size,
        }

    def complete(self):
        return self.client.post(self.path + "/complete", {}, format="json")

    def test_staging_retry_is_idempotent_and_ready_file_uses_separate_key(self):
        response = self.begin()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["upload_headers"], {"Content-Type": "image/png"})
        attachment = CRMAttachment.objects.get()
        params = self.s3.generate_presigned_url.call_args.kwargs["Params"]
        self.assertEqual(params["Key"], attachment.storage_key("pending"))
        self.assertEqual(params["ContentLength"], len(PNG))
        self.assertEqual(self.begin().status_code, 200)
        self.assertEqual(CRMAttachment.objects.count(), 1)
        self.assertEqual(self.begin(filename="different.png").status_code, 409)
        self.assertEqual(self.client.get(self.path).status_code, 404)

        self.stage()
        response = self.complete()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, self.metadata)
        self.assertEqual(self.s3.put_object.call_args.kwargs["Body"], PNG)
        self.assertEqual(self.s3.put_object.call_args.kwargs["Key"], attachment.storage_key("ready"))
        self.assertEqual(self.complete().status_code, 200)
        self.s3.put_object.assert_called_once()
        response = self.begin()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["error"], "attachment_already_completed")

        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["filename"], self.metadata["filename"])
        self.assertEqual(response["Cache-Control"], "private, no-store")
        request = self.s3.generate_presigned_url.call_args.kwargs
        self.assertEqual(request["ExpiresIn"], 60)
        self.assertEqual(request["Params"]["Key"], attachment.storage_key("ready"))
        self.assertTrue(request["Params"]["ResponseContentDisposition"].startswith("inline;"))
        self.client.get(self.path + "?download=1")
        params = self.s3.generate_presigned_url.call_args.kwargs["Params"]
        self.assertTrue(params["ResponseContentDisposition"].startswith("attachment;"))
        self.principal.scopes.append("storage.files.read")
        self.assertEqual(self.client.get(f"/api/v1/files/{self.attachment_id}").status_code, 404)
        self.assertEqual(self.client.get(f"/{self.attachment_id}").status_code, 404)

    def test_pdf_is_always_downloaded_with_safe_unicode_filename(self):
        data = b"%PDF-1.7\nsynthetic\n%%EOF\n"
        response = self.begin(filename='Rancangan "A"–1.pdf', content_type="application/pdf", size_bytes=len(data))
        self.assertEqual(response.status_code, 201, response.data)
        self.stage(data)
        self.assertEqual(self.complete().status_code, 200)
        self.assertEqual(self.client.get(self.path).status_code, 200)
        params = self.s3.generate_presigned_url.call_args.kwargs["Params"]
        self.assertIn("filename*=UTF-8''Rancangan%20%22A%22%E2%80%931.pdf", params["ResponseContentDisposition"])
        self.assertTrue(params["ResponseContentDisposition"].startswith("attachment;"))

    def test_service_and_tenant_boundaries_are_enforced(self):
        self.assertEqual(self.begin().status_code, 201)
        self.stage()
        self.assertEqual(self.complete().status_code, 200)

        other_tenant = self.path.replace(str(self.tenant_id), str(uuid4()))
        self.assertEqual(self.client.get(other_tenant).status_code, 404)
        self.assertEqual(self.client.post(other_tenant + "/complete", {}).status_code, 404)
        self.principal.tenant_id = str(uuid4())
        self.assertEqual(self.client.get(self.path).status_code, 403)
        self.principal.tenant_id = None
        self.principal.org_id = str(uuid4())
        self.assertEqual(self.client.get(self.path).status_code, 403)
        self.assertEqual(self.begin().status_code, 403)
        self.principal.org_id = None
        self.assertEqual(self.begin().status_code, 403)
        self.principal.org_id = str(self.organization_id)
        self.principal.claims["organization_id"] = str(uuid4())
        self.assertEqual(self.client.get(self.path).status_code, 403)
        self.principal.claims.clear()
        self.principal.service_id = str(uuid4())
        self.assertEqual(self.client.get(self.path).status_code, 404)
        self.principal.scopes = []
        self.assertEqual(self.begin().status_code, 403)
        self.principal.scopes = [ATTACHMENT_SCOPE]
        self.principal.principal_type = "user"
        self.assertEqual(self.begin().status_code, 403)
        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get(self.path).status_code, 401)

    def test_org_bound_sso_service_token_requires_storage_audience_and_exact_scope(self):
        self.client.force_authenticate(user=None)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        claims = {
            "iss": "https://synthetic-sso.test", "aud": "storage", "jti": str(uuid4()),
            "principal_type": "service", "token_type": "access", "service_id": self.principal.service_id,
            "org_id": self.principal.org_id, "iat": int(time.time()), "exp": int(time.time()) + 300,
            "scopes": [ATTACHMENT_SCOPE],
        }
        with tempfile.TemporaryDirectory() as folder:
            public = Path(folder) / "public.pem"
            public.write_bytes(key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
            ))
            with override_settings(PUBLIC_KEY_PATH=public, JWT_ISSUER=claims["iss"], JWT_AUDIENCE="storage"):
                cases = (
                    ({"aud": "arna-crm"}, 401),
                    ({"org_id": None}, 403),
                    ({"scopes": ["storage.files.create"]}, 403),
                    ({}, 201),
                )
                for changes, code in cases:
                    with self.subTest(changes=changes):
                        token = jwt.encode({**claims, **changes}, key, algorithm="RS256")
                        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + token)
                        self.assertEqual(self.begin().status_code, code)

    def test_missing_invalid_and_oversize_files_never_become_readable(self):
        self.assertEqual(self.begin(size_bytes=MAX_ATTACHMENT_BYTES + 1).status_code, 400)
        self.assertEqual(self.begin(filename="../outside.png").status_code, 400)
        self.assertEqual(self.begin(content_type="text/html").status_code, 400)
        self.assertEqual(self.begin().status_code, 201)

        self.s3.get_object.side_effect = ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        response = self.complete()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data["error"], "attachment_upload_missing")
        self.s3.get_object.side_effect = None
        for data, reported_size in ((b"x" * len(PNG), len(PNG)), (PNG, len(PNG) + 1), (PNG + b"x", len(PNG))):
            with self.subTest(reported_size=reported_size, actual_size=len(data)):
                self.stage(data, reported_size)
                self.assertEqual(self.complete().status_code, 400)
        self.assertEqual(self.client.get(self.path).status_code, 404)
        self.s3.put_object.assert_not_called()

    def test_storage_failure_is_sanitized_and_completion_can_be_retried(self):
        self.assertEqual(self.begin().status_code, 201)
        self.stage()
        self.s3.put_object.side_effect = ClientError({"Error": {"Code": "AccessDenied", "Message": "sensitive"}}, "PutObject")
        response = self.complete()
        self.assertEqual(response.status_code, 503, response.data)
        self.assertEqual(response.data["error"], "storage_unavailable")
        self.assertNotIn("sensitive", response.data["detail"])
        self.assertIsNone(CRMAttachment.objects.get().ready_at)
        self.s3.put_object.side_effect = None
        self.stage()
        self.assertEqual(self.complete().status_code, 200)

    @override_settings(S3_ACCESS_KEY_ID="synthetic", S3_SECRET_ACCESS_KEY="synthetic-secret")
    def test_actual_s3_signer_binds_type_and_content_length(self):
        self.begin()
        attachment = CRMAttachment.objects.get()
        real_client = PrivateAttachmentStorage()._client(config=Config(signature_version="s3v4"))
        self.s3.generate_presigned_url.side_effect = real_client.generate_presigned_url
        url = PrivateAttachmentStorage().sign_upload(attachment)
        self.assertEqual(parse_qs(urlsplit(url).query)["X-Amz-SignedHeaders"], ["content-length;content-type;host"])
