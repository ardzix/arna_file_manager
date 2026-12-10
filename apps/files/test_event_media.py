import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from apps.authn.authentication import TokenPrincipal

from .models import EventMediaGrant, EventMediaUpload


GRANTS = "/api/v1/event-media/grants"
MANAGE = "storage.event_media.grants.manage"
UPLOAD = "storage.event_media.upload"
READ = "storage.event_media.read"
DELETE = "storage.event_media.delete"
UPLOAD_URL = "https://object.example.test/wedding-staging?signature=upload"
DOWNLOAD_URL = "https://object.example.test/wedding-photo?signature=download"


def service_principal(*scopes, service_id=None, org_id=None, tenant_id=None):
    return TokenPrincipal(
        principal_type="service",
        user_id=None,
        service_id=str(service_id or uuid4()),
        org_id=str(org_id) if org_id else None,
        tenant_id=str(tenant_id) if tenant_id else None,
        org_name=None,
        roles=[],
        permissions=[],
        scopes=list(scopes),
        is_owner=False,
        claims={},
    )


class EventMediaAuthorizationTests(TestCase):
    def setUp(self):
        self.wedding_service = service_principal(UPLOAD, READ, DELETE)
        self.provisioner = service_principal(MANAGE)
        self.client = APIClient()
        self.binding = {
            "organization_id": str(uuid4()),
            "tenant_id": str(uuid4()),
            "event_id": str(uuid4()),
            "service_id": self.wedding_service.service_id,
        }
        self.photo = {
            "upload_id": str(uuid4()),
            "filename": "wedding.png",
            "content_type": "image/png",
            "size_bytes": 100,
        }
        adapter = patch("apps.files.event_media.EventMediaStorage", autospec=True)
        self.storage = adapter.start().return_value
        self.addCleanup(adapter.stop)
        self.storage.bucket = "synthetic-private-bucket"
        self.storage.sign_upload.return_value = UPLOAD_URL
        self.storage.finalize.return_value = {"size_bytes": 90, "content_type": "image/png"}
        self.storage.sign_download.return_value = DOWNLOAD_URL

    def use(self, principal):
        self.client.force_authenticate(user=principal)

    def provision(self, **changes):
        self.use(self.provisioner)
        return self.client.post(GRANTS, {**self.binding, **changes}, format="json")

    def grant(self, **changes):
        response = self.provision(**changes)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNotNone(response.data["grant_id"])
        self.use(self.wedding_service)
        return f"{GRANTS}/{response.data['grant_id']}"

    def begin(self, grant, **changes):
        return self.client.post(grant + "/uploads", {**self.photo, **changes}, format="json")

    def start_upload(self, grant):
        response = self.begin(grant)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["status"], "pending")
        self.assertEqual(response.data["upload_id"], self.photo["upload_id"])
        self.assertEqual(response.data["upload_url"], UPLOAD_URL)
        self.assertEqual(response.data["upload_headers"], {"Content-Type": "image/png"})
        self.assertEqual(response["Cache-Control"], "private, no-store")
        intent = self.storage.sign_upload.call_args.args[0]
        self.assertEqual(str(intent.grant.organization_id), self.binding["organization_id"])
        self.assertEqual(str(intent.grant.tenant_id), self.binding["tenant_id"])
        self.assertEqual(intent.storage_bucket, "synthetic-private-bucket")
        return f"{grant}/uploads/{self.photo['upload_id']}"

    def complete(self, upload):
        return self.client.post(upload + "/complete", {}, format="json")

    def test_provisioning_is_separate_idempotent_and_cannot_rebind_event(self):
        self.use(self.wedding_service)
        self.assertEqual(self.client.post(GRANTS, self.binding, format="json").status_code, 403)

        original = self.provision()
        self.assertEqual(original.status_code, 201, original.data)
        retry = self.provision()
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertEqual(retry.data["grant_id"], original.data["grant_id"])
        self.assertEqual(retry.data["tenant_id"], self.binding["tenant_id"])

        for field in ("organization_id", "tenant_id", "service_id"):
            with self.subTest(field=field):
                response = self.provision(**{field: str(uuid4())})
                self.assertEqual(response.status_code, 409, response.data)

        self.use(self.provisioner)
        grant = f"{GRANTS}/{original.data['grant_id']}"
        self.assertEqual(self.begin(grant).status_code, 403)
        self.storage.sign_upload.assert_not_called()

    def test_grants_hide_other_services_and_signed_tenant_context(self):
        grant = self.grant()
        path = self.start_upload(grant)
        for principal in (
            service_principal(UPLOAD, READ, DELETE),
            service_principal(
                UPLOAD, READ, DELETE, service_id=self.wedding_service.service_id, org_id=uuid4(),
            ),
            service_principal(
                UPLOAD, READ, DELETE, service_id=self.wedding_service.service_id,
                org_id=self.binding["organization_id"], tenant_id=uuid4(),
            ),
        ):
            with self.subTest(principal=principal):
                self.use(principal)
                self.assertEqual(self.begin(grant).status_code, 404)
                self.assertEqual(self.complete(path).status_code, 404)
                self.assertEqual(self.client.get(path + "/download").status_code, 404)
        self.storage.sign_upload.assert_called_once()
        self.storage.finalize.assert_not_called()
        self.storage.sign_download.assert_not_called()

    def test_upload_cannot_be_completed_or_read_through_another_event_in_same_tenant(self):
        first_grant = self.grant()
        first_upload = self.start_upload(first_grant)
        ready = self.complete(first_upload)
        self.assertEqual(ready.status_code, 200, ready.data)
        second_grant = self.grant(event_id=str(uuid4()))
        foreign_upload = f"{second_grant}/uploads/{self.photo['upload_id']}"
        self.assertEqual(self.complete(foreign_upload).status_code, 404)
        self.assertEqual(self.client.get(foreign_upload + "/download").status_code, 404)
        self.assertEqual(self.client.delete(foreign_upload).status_code, 404)
        self.assertEqual(self.client.get(f"{second_grant}/files/{ready.data['file_id']}/download").status_code, 404)
        self.storage.finalize.assert_called_once()
        self.storage.sign_download.assert_not_called()
        download = self.client.get(f"{first_grant}/files/{ready.data['file_id']}/download")
        self.assertEqual(download.status_code, 200, download.data)
        self.assertEqual(download.data["url"], DOWNLOAD_URL)
        self.storage.delete_final.assert_not_called()

    def test_pending_failed_complete_and_generic_routes_do_not_expose_media(self):
        grant = self.grant()
        path = self.start_upload(grant)
        self.assertEqual(self.client.get(path + "/download").status_code, 404)
        self.storage.finalize.side_effect = ValidationError("Uploaded photo is invalid.")
        self.assertEqual(self.complete(path).status_code, 400)
        self.assertEqual(self.client.get(path + "/download").status_code, 404)
        self.storage.sign_download.assert_not_called()

        self.storage.finalize.side_effect = None
        result = self.complete(path)
        self.assertEqual(result.status_code, 200, result.data)
        file_id = result.data["file_id"]
        self.assertTrue(file_id)
        self.use(TokenPrincipal(
            principal_type="user", user_id=str(uuid4()), service_id=None,
            org_id=self.binding["organization_id"], tenant_id=self.binding["tenant_id"],
            org_name=None, roles=[], permissions=["storage.files.read"],
            scopes=[], is_owner=True, claims={},
        ))
        self.assertEqual(self.client.get(f"/api/v1/files/{file_id}").status_code, 404)
        self.assertEqual(self.client.get(f"/{file_id}").status_code, 404)

    def test_upload_and_completion_retries_cannot_change_photo_or_duplicate_finalization(self):
        grant = self.grant()
        path = self.start_upload(grant)
        retry = self.begin(grant)
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertEqual(retry.data["upload_id"], self.photo["upload_id"])
        self.assertEqual(self.begin(grant, size_bytes=500).status_code, 409)
        self.assertEqual(EventMediaUpload.objects.count(), 1)

        ready = self.complete(path)
        self.assertEqual(ready.status_code, 200, ready.data)
        self.assertEqual(ready.data["status"], "ready")
        self.assertEqual(ready.data["size_bytes"], 90)
        retried_complete = self.complete(path)
        self.assertEqual(retried_complete.status_code, 200, retried_complete.data)
        self.assertEqual(retried_complete.data, ready.data)
        retried_init = self.begin(grant)
        self.assertEqual(retried_init.status_code, 200, retried_init.data)
        self.assertEqual(retried_init.data, ready.data)
        self.storage.finalize.assert_called_once()

    def test_upload_type_and_size_are_validated_before_signing(self):
        grant = self.grant()
        for changes in (
            {"size_bytes": 0},
            {"size_bytes": 20 * 1024 * 1024 + 1},
            {"content_type": "text/plain"},
        ):
            with self.subTest(changes=changes):
                response = self.begin(grant, **changes)
                self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(EventMediaUpload.objects.exists())
        self.storage.sign_upload.assert_not_called()

    def test_distinct_permissions_for_upload_read_and_delete(self):
        grant = self.grant()
        path = self.start_upload(grant)
        response = self.complete(path)
        self.assertEqual(response.status_code, 200, response.data)
        self.use(service_principal(UPLOAD, service_id=self.wedding_service.service_id))
        self.assertEqual(self.client.get(path + "/download").status_code, 403)
        self.assertEqual(self.client.delete(path).status_code, 403)
        self.use(service_principal(READ, service_id=self.wedding_service.service_id))
        self.assertEqual(self.begin(grant).status_code, 403)
        self.assertEqual(self.complete(path).status_code, 403)
        response = self.client.get(path + "/download")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["url"], DOWNLOAD_URL)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.use(service_principal(DELETE, service_id=self.wedding_service.service_id))
        self.assertEqual(self.client.delete(path).status_code, 204)
        self.assertEqual(self.client.delete(path).status_code, 204)
        self.storage.delete_final.assert_called_once()
        self.use(self.wedding_service)
        self.assertEqual(self.client.get(path + "/download").status_code, 404)

    def test_expiry_and_revocation_block_new_signed_urls_and_completion(self):
        grant = self.grant()
        path = self.start_upload(grant)
        EventMediaUpload.objects.update(expires_at=timezone.now())
        self.assertEqual(self.begin(grant).status_code, 410)
        self.assertEqual(self.complete(path).status_code, 410)

        self.photo["upload_id"] = str(uuid4())
        ready_upload = self.start_upload(grant)
        self.assertEqual(self.complete(ready_upload).status_code, 200)

        self.use(self.provisioner)
        self.assertEqual(self.client.delete(grant).status_code, 204)
        self.assertEqual(self.client.delete(grant).status_code, 204)
        self.assertEqual(self.provision().status_code, 409)
        self.use(self.wedding_service)
        self.assertEqual(self.begin(grant).status_code, 404)
        self.assertEqual(self.complete(ready_upload).status_code, 404)
        self.assertEqual(self.client.get(ready_upload + "/download").status_code, 404)
        self.assertEqual(self.storage.sign_upload.call_count, 2)
        self.storage.finalize.assert_called_once()
        self.storage.sign_download.assert_not_called()

    def test_signed_sso_principal_audience_expiry_type_and_scope(self):
        grant = self.grant()
        self.use(None)
        self.assertEqual(self.begin(grant).status_code, 401)

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = int(time.time())
        claims = {
            "iss": "https://synthetic-sso.test", "aud": "storage", "jti": str(uuid4()),
            "principal_type": "service", "token_type": "access",
            "service_id": self.wedding_service.service_id,
            "org_id": self.binding["organization_id"], "tenant_id": self.binding["tenant_id"],
            "iat": now - 2, "exp": now + 300, "scopes": [UPLOAD],
        }
        with tempfile.TemporaryDirectory() as folder:
            public_key = Path(folder) / "public.pem"
            public_key.write_bytes(key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
            ))
            with override_settings(PUBLIC_KEY_PATH=public_key, JWT_ISSUER=claims["iss"], JWT_AUDIENCE="storage"):
                for variations, code in (
                    ({"aud": "arna-commerce"}, 401),
                    ({"exp": now - 1}, 401),
                    ({"principal_type": "user", "user_id": str(uuid4()), "permissions": [UPLOAD]}, 403),
                    ({"scopes": ["storage.files.create"]}, 403),
                    ({"scopes": [], "permissions": [UPLOAD]}, 403),
                    ({}, 201),
                ):
                    with self.subTest(variations=variations):
                        token = jwt.encode({**claims, **variations}, key, algorithm="RS256")
                        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + token)
                        response = self.begin(grant)
                        self.assertEqual(response.status_code, code, response.data)
        self.storage.sign_upload.assert_called_once()


class EventMediaConcurrencyTests(TransactionTestCase):
    def setUp(self):
        service_id = uuid4()
        self.runtime = service_principal(UPLOAD, READ, service_id=service_id)
        self.provisioner = service_principal(MANAGE)
        self.grant = EventMediaGrant.objects.create(
            organization_id=uuid4(), tenant_id=uuid4(), event_id=uuid4(), service_id=service_id,
        )
        self.upload = EventMediaUpload.objects.create(
            grant=self.grant, upload_id=uuid4(), filename="wedding.png",
            content_type="image/png", size_bytes=100, storage_bucket="synthetic-bucket",
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        self.grant_url = f"{GRANTS}/{self.grant.id}"
        self.complete_url = f"{self.grant_url}/uploads/{self.upload.upload_id}/complete"
        self.processing = Event()
        self.resume = Event()
        adapter = patch("apps.files.event_media.EventMediaStorage")
        self.storage = adapter.start().return_value
        self.storage.finalize.side_effect = self.finalize_photo
        self.addCleanup(adapter.stop)

    def finalize_photo(self, upload):
        self.processing.set()
        if not self.resume.wait(timeout=10):
            raise AssertionError("Photo test worker did not resume")
        return {"content_type": "image/png", "size_bytes": 90}

    def request(self, method, url, principal):
        client = APIClient()
        client.force_authenticate(user=principal)
        try:
            return getattr(client, method)(url)
        finally:
            connections.close_all()

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_completion_finalizes_one_photo(self):
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(self.request, "post", self.complete_url, self.runtime)
            try:
                self.assertTrue(self.processing.wait(timeout=5))
                second = executor.submit(self.request, "post", self.complete_url, self.runtime)
            finally:
                self.resume.set()
            first_result = first.result(timeout=10)
            second_result = second.result(timeout=10)
        self.assertEqual((first_result.status_code, second_result.status_code), (200, 200))
        self.assertEqual(first_result.data, second_result.data)
        self.storage.finalize.assert_called_once()

    @skipUnlessDBFeature("has_select_for_update")
    def test_revocation_during_processing_prevents_ready_media(self):
        with ThreadPoolExecutor(max_workers=2) as executor:
            complete = executor.submit(self.request, "post", self.complete_url, self.runtime)
            try:
                self.assertTrue(self.processing.wait(timeout=5))
                revoke = executor.submit(self.request, "delete", self.grant_url, self.provisioner)
                self.assertEqual(revoke.result(timeout=5).status_code, 204)
            finally:
                self.resume.set()
            self.assertEqual(complete.result(timeout=10).status_code, 404)
        self.upload.refresh_from_db()
        self.assertIsNone(self.upload.ready_at)
