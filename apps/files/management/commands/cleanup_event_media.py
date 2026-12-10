from datetime import timedelta
from time import sleep

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections, transaction
from django.utils import timezone
from rest_framework.exceptions import APIException

from apps.files.event_media_storage import EventMediaStorage, UPLOAD_URL_SECONDS
from apps.files.models import EventMediaUpload


class Command(BaseCommand):
    help = "Remove expired event media staging and retry pending media deletions."

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=100)
        parser.add_argument("--watch", action="store_true", help="Sweep every five minutes.")

    def handle(self, *, batch_size, watch, **options):
        if not 1 <= batch_size <= 1000:
            raise CommandError("--batch-size must be between 1 and 1000.")

        while True:
            if watch:
                close_old_connections()
            try:
                failures = self.sweep(batch_size)
            except DatabaseError:
                if not watch:
                    raise
                self.stderr.write("Event media cleanup database unavailable; retrying next cycle.")
            else:
                if failures and not watch:
                    raise CommandError(f"{failures} event media cleanup operations need a retry.")
            if not watch:
                return
            sleep(300)

    def sweep(self, batch_size):
        # Allow an upload request started just before its signed URL expired to finish.
        cutoff = timezone.now() - timedelta(seconds=UPLOAD_URL_SECONDS)
        staged = EventMediaUpload.objects.filter(staged_cleaned_at__isnull=True, expires_at__lte=cutoff)
        deleted = EventMediaUpload.objects.filter(deleted_at__isnull=False, final_cleaned_at__isnull=True)
        storage = EventMediaStorage()
        failures = self.clean_batch(staged.order_by("expires_at", "pk"), batch_size, storage, staging=True)
        failures += self.clean_batch(deleted.order_by("deleted_at", "pk"), batch_size, storage, staging=False)
        if failures:
            self.stderr.write(f"{failures} event media cleanup operations need a retry.")
        return failures

    def clean_batch(self, queryset, batch_size, storage, *, staging):
        failures = 0
        for upload_id in list(queryset.values_list("pk", flat=True)[:batch_size]):
            try:
                with transaction.atomic():
                    upload = (
                        queryset.select_for_update(skip_locked=True, of=("self",))
                        .select_related("grant").filter(pk=upload_id).first()
                    )
                    if upload is None:
                        continue
                    if staging:
                        storage.delete_staged(upload)
                        upload.staged_cleaned_at = timezone.now()
                        upload.save(update_fields=["staged_cleaned_at"])
                        # Completion may have written the final object before its DB commit failed.
                        if upload.ready_at is None and upload.final_cleaned_at is None:
                            storage.delete_final(upload)
                            upload.final_cleaned_at = timezone.now()
                            upload.save(update_fields=["final_cleaned_at"])
                    else:
                        storage.delete_final(upload)
                        upload.final_cleaned_at = timezone.now()
                        upload.save(update_fields=["final_cleaned_at"])
            except APIException:
                failures += 1
        return failures
