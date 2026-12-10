from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from botocore.exceptions import ClientError, EndpointConnectionError
from django.test import SimpleTestCase, override_settings
from PIL import Image, PngImagePlugin
from rest_framework.exceptions import ValidationError

from .event_media_storage import (
    MAX_PHOTO_BYTES,
    EventMediaStorage,
    EventMediaStorageUnavailable,
    EventMediaUploadMissing,
    _safe_photo,
)


def photo_bytes(image_format="PNG", *, size=(4, 2), **options):
    with BytesIO() as body, Image.new("RGB", size, "green") as photo:
        photo.save(body, format=image_format, **options)
        return body.getvalue()


def upload_for(data, **overrides):
    values = {
        "storage_bucket": "test-photos",
        "staging_key": "event-media/staging/photo",
        "final_key": "event-media/final/photo",
        "filename": 'Foto “acara”.png',
        "content_type": "image/png",
        "final_content_type": "image/png",
        "upload_url_seconds": 42,
        "size_bytes": len(data),
    }
    return SimpleNamespace(**(values | overrides))


class EventMediaStorageTests(SimpleTestCase):
    def setUp(self):
        self.storage = EventMediaStorage()
        self.client = Mock()
        patcher = patch.object(self.storage, "_media_client", return_value=self.client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def stage(self, data, *, reported_size=None):
        self.client.get_object.return_value = {
            "Body": BytesIO(data),
            "ContentLength": len(data) if reported_size is None else reported_size,
        }

    def test_upload_signs_exact_content_length_and_type_for_staging_only(self):
        upload = upload_for(photo_bytes())

        self.storage.sign_upload(upload)

        self.client.generate_presigned_url.assert_called_once_with(
            ClientMethod="put_object",
            Params={
                "Bucket": upload.storage_bucket,
                "Key": upload.staging_key,
                "ContentLength": upload.size_bytes,
                "ContentType": upload.content_type,
            },
            ExpiresIn=42,
        )

    def test_upload_refuses_expired_and_oversized_intents_before_storage(self):
        with self.assertRaisesMessage(ValidationError, "expired"):
            self.storage.sign_upload(upload_for(b"x", upload_url_seconds=0))
        with self.assertRaisesMessage(ValidationError, "outside the allowed photo range"):
            self.storage.sign_upload(upload_for(b"x", size_bytes=MAX_PHOTO_BYTES + 1))
        self.client.generate_presigned_url.assert_not_called()

    def test_completion_normalizes_orientation_and_strips_metadata(self):
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("Location", "Wedding venue")
        exif = Image.Exif()
        exif[274] = 6  # Rotation from a portrait camera held sideways.
        data = photo_bytes(pnginfo=metadata, exif=exif)
        self.stage(data)
        upload = upload_for(data)

        result = self.storage.finalize(upload)

        self.client.get_object.assert_called_once_with(
            Bucket=upload.storage_bucket, Key=upload.staging_key,
        )
        final = self.client.put_object.call_args.kwargs
        self.assertEqual(final["Key"], upload.final_key)
        self.assertEqual(final["CacheControl"], "private, no-store")
        self.assertEqual(result, {"size_bytes": len(final["Body"]), "content_type": "image/png"})
        with Image.open(BytesIO(final["Body"])) as photo:
            self.assertEqual(photo.size, (2, 4))
            self.assertEqual(len(photo.getexif()), 0)
            self.assertNotIn("Location", photo.info)

    def test_completion_accepts_static_jpeg_and_webp(self):
        for image_format, mime in (("JPEG", "image/jpeg"), ("WEBP", "image/webp")):
            with self.subTest(image_format=image_format):
                data = photo_bytes(image_format)
                self.stage(data)
                self.assertEqual(self.storage.finalize(upload_for(data, content_type=mime))["content_type"], mime)
                with Image.open(BytesIO(self.client.put_object.call_args.kwargs["Body"])) as photo:
                    self.assertEqual(photo.format, image_format)

    def test_storage_rejects_unsupported_images_and_invalid_sizes(self):
        data = photo_bytes()
        for name, payload, reported_size, content_type in (
            ("size header mismatch", data, len(data) - 1, "image/png"),
            ("actual size mismatch", data[:-1], len(data), "image/png"),
            ("type mismatch", data, len(data), "image/jpeg"),
            ("malformed image", bytes(len(data)), len(data), "image/png"),
        ):
            with self.subTest(name=name):
                self.stage(payload, reported_size=reported_size)
                with self.assertRaises(ValidationError):
                    self.storage.finalize(upload_for(data, content_type=content_type))
        self.client.put_object.assert_not_called()

    def test_animation_and_pixel_limit_are_rejected(self):
        with Image.new("RGB", (4, 2), "red") as frame:
            animated = photo_bytes(save_all=True, append_images=[frame], duration=100)
        self.stage(animated)
        with self.assertRaisesMessage(ValidationError, "Animated images"):
            self.storage.finalize(upload_for(animated))

        data = photo_bytes()
        self.stage(data)
        with patch("apps.files.event_media_storage.MAX_PHOTO_PIXELS", 7):
            with self.assertRaisesMessage(ValidationError, "allowed pixel count"):
                self.storage.finalize(upload_for(data))
        self.client.put_object.assert_not_called()

    def test_missing_upload_and_provider_failure_have_different_errors(self):
        upload = upload_for(b"not yet uploaded")
        self.client.get_object.side_effect = ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        with self.assertRaises(EventMediaUploadMissing):
            self.storage.finalize(upload)
        self.client.get_object.side_effect = EndpointConnectionError(endpoint_url="https://storage.example.test")
        with self.assertRaises(EventMediaStorageUnavailable):
            self.storage.finalize(upload)
        self.client.put_object.assert_not_called()

    def test_encoded_photo_respects_output_byte_limit(self):
        data = photo_bytes()
        with patch("apps.files.event_media_storage.MAX_PHOTO_BYTES", 16):
            with self.assertRaisesMessage(ValidationError, "Processed photo exceeds"):
                _safe_photo(data, "image/png")

    def test_download_signs_final_only_and_does_not_cache(self):
        upload = upload_for(photo_bytes())

        self.storage.sign_download(upload)

        call = self.client.generate_presigned_url.call_args.kwargs
        self.assertEqual(call["ClientMethod"], "get_object")
        self.assertEqual(call["ExpiresIn"], 60)
        params = call["Params"]
        self.assertEqual(params["Key"], upload.final_key)
        self.assertEqual(params["ResponseContentType"], upload.final_content_type)
        self.assertEqual(params["ResponseCacheControl"], "private, no-store")
        self.assertIn("filename*=UTF-8''Foto%20%E2%80%9Cacara%E2%80%9D.png", params["ResponseContentDisposition"])

    def test_deleting_staging_cannot_touch_final(self):
        upload = upload_for(photo_bytes())
        self.client.delete_object.side_effect = ClientError({"Error": {"Code": "NoSuchKey"}}, "DeleteObject")

        self.storage.delete_staged(upload)

        self.client.delete_object.assert_called_once_with(Bucket=upload.storage_bucket, Key=upload.staging_key)


@override_settings(
    S3_ACCESS_KEY_ID="test-access",
    S3_SECRET_ACCESS_KEY="test-secret",
    S3_ENDPOINT_URL="https://storage.example.test",
    S3_BUCKET_NAME="test-photos",
)
class EventMediaPresignTests(SimpleTestCase):
    def test_real_boto_signer_includes_content_length_and_content_type(self):
        upload = upload_for(photo_bytes(), upload_url_seconds=600)
        query = parse_qs(urlsplit(EventMediaStorage().sign_upload(upload)).query)

        self.assertEqual(query["X-Amz-SignedHeaders"], ["content-length;content-type;host"])
        self.assertEqual(query["X-Amz-Expires"], ["300"])
