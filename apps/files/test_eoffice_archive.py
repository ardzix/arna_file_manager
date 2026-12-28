from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from botocore.exceptions import ClientError
from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from .eoffice_archive import EOfficeArchiveView


class ArchiveTests(SimpleTestCase):
    def setUp(self):
        self.organization, self.tenant, self.artifact = uuid4(), uuid4(), uuid4()
        self.scope = dict(organization_id=self.organization, tenant_id=self.tenant, artifact_id=self.artifact)
        self.factory = APIRequestFactory()
        self.pdf = b"%PDF-1.7\nexample\n%%EOF\n"
        self.client = Mock()
        storage = patch("apps.files.eoffice_archive.PrivateAttachmentStorage").start().return_value
        self.addCleanup(patch.stopall)
        storage.bucket = "private-test-bucket"
        storage.attachment_client.return_value = self.client
        self.service = self.principal()

    def principal(self, **kwargs):
        return SimpleNamespace(**({
            "principal_type": "service", "service_id": str(uuid4()), "is_authenticated": True,
            "org_id": str(self.organization), "tenant_id": str(self.tenant), "claims": {},
            "scopes": [f"storage.eoffice_archive.{action}" for action in ("write", "read", "cleanup")],
        } | kwargs))

    def call(self, method, principal=None, payload=None, **scope):
        request = self.factory.generic(method, "/archive", data=payload or b"", content_type="application/pdf")
        force_authenticate(request, user=principal or self.service)
        return EOfficeArchiveView.as_view()(request, **(self.scope | scope))

    def test_put_cannot_overwrite_and_get_is_private(self):
        self.assertEqual(self.call("PUT", payload=self.pdf).status_code, 201)
        args = self.client.put_object.call_args.kwargs
        self.assertEqual(args["IfNoneMatch"], "*")
        self.assertEqual(args["Body"], self.pdf)
        self.assertIn(str(self.tenant), args["Key"])
        self.client.put_object.side_effect = ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.assertEqual(self.call("PUT", payload=self.pdf).status_code, 409)
        self.client.get_object.return_value = {"Body": BytesIO(self.pdf), "ContentLength": len(self.pdf)}
        result = self.call("GET")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result["Cache-Control"], "private, no-store")
        self.assertEqual(result["X-Content-Type-Options"], "nosniff")
        self.assertEqual(result.content, self.pdf)
        self.assertEqual(args["Key"], self.client.get_object.call_args.kwargs["Key"])

    def test_each_operation_requires_right_principal_scope_and_workspace(self):
        self.assertEqual(self.call("PUT", payload=self.pdf, tenant_id=uuid4()).status_code, 403)
        self.assertEqual(self.call("GET", principal=self.principal(tenant_id=None)).status_code, 403)
        self.assertEqual(self.call("GET", principal=self.principal(principal_type="user")).status_code, 403)
        self.assertEqual(self.call("DELETE", principal=self.principal(scopes=["storage.eoffice_archive.write"])).status_code, 403)
        self.assertEqual(self.call("PUT", payload=b"invalid").status_code, 400)
        self.client.get_object.assert_not_called()
        self.client.put_object.assert_not_called()
        self.client.delete_object.assert_not_called()

    def test_cleanup_is_idempotent_for_missing_object(self):
        self.client.delete_object.side_effect = ClientError({"Error": {"Code": "NoSuchKey"}}, "DeleteObject")
        self.assertEqual(self.call("DELETE").status_code, 204)
