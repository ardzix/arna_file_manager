from datetime import timedelta
from io import StringIO
import uuid
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import APIException

from .models import EventMediaGrant, EventMediaUpload


class EventMediaCleanupTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.grant = EventMediaGrant.objects.create(
            organization_id=uuid.uuid4(), tenant_id=uuid.uuid4(),
            event_id=uuid.uuid4(), service_id=uuid.uuid4(),
        )

    def upload(self, **values):
        return EventMediaUpload.objects.create(
            grant=self.grant, upload_id=uuid.uuid4(), filename="photo.jpg",
            content_type="image/jpeg", size_bytes=100, storage_bucket="test-bucket",
            **values,
        )

    @patch("apps.files.management.commands.cleanup_event_media.EventMediaStorage")
    def test_staging_cleanup_preserves_ready_media_and_waits_for_upload_grace(self, adapter):
        expired_at = self.now - timedelta(minutes=10)
        ready = self.upload(expires_at=expired_at, ready_at=expired_at)
        expired = self.upload(expires_at=expired_at)
        recent = self.upload(expires_at=self.now - timedelta(minutes=1))
        tombstone = self.upload(
            expires_at=expired_at, ready_at=expired_at, staged_cleaned_at=expired_at,
            deleted_at=self.now,
        )

        call_command("cleanup_event_media")

        self.assertCountEqual(
            [call.args[0] for call in adapter.return_value.delete_staged.call_args_list],
            [ready, expired],
        )
        self.assertCountEqual(
            [call.args[0] for call in adapter.return_value.delete_final.call_args_list],
            [expired, tombstone],
        )
        for cleaned_upload in (ready, expired):
            cleaned_upload.refresh_from_db()
            self.assertIsNotNone(cleaned_upload.staged_cleaned_at)
        recent.refresh_from_db()
        self.assertIsNone(recent.staged_cleaned_at)
        self.assertIsNone(ready.final_cleaned_at)
        tombstone.refresh_from_db()
        self.assertIsNotNone(tombstone.final_cleaned_at)

        adapter.return_value.reset_mock()
        call_command("cleanup_event_media")
        adapter.return_value.delete_staged.assert_not_called()
        adapter.return_value.delete_final.assert_not_called()

    @patch("apps.files.management.commands.cleanup_event_media.EventMediaStorage")
    def test_cleanup_failure_keeps_upload_eligible_for_retry(self, adapter):
        upload = self.upload(expires_at=self.now - timedelta(minutes=10))
        adapter.return_value.delete_staged.side_effect = APIException("unavailable")

        with self.assertRaises(CommandError):
            call_command("cleanup_event_media", stderr=StringIO())

        upload.refresh_from_db()
        self.assertIsNone(upload.staged_cleaned_at)
        adapter.return_value.delete_staged.side_effect = None
        call_command("cleanup_event_media")
        upload.refresh_from_db()
        self.assertIsNotNone(upload.staged_cleaned_at)
