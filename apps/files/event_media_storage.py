"""Private storage and bounded image processing for event uploads."""

import re
import struct
from io import BytesIO
from urllib.parse import quote

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from PIL import Image, ImageOps
from rest_framework.exceptions import APIException, ValidationError

from .services import S3MultipartService


UPLOAD_URL_SECONDS = 300
DOWNLOAD_URL_SECONDS = 60
MAX_PHOTO_BYTES = 20 * 1024 * 1024
MAX_PHOTO_PIXELS = 20_000_000
PHOTO_FORMATS = {
    "image/jpeg": "JPEG",
    "image/png": "PNG",
    "image/webp": "WEBP",
}
PHOTO_TYPES = tuple(PHOTO_FORMATS)
MISSING_OBJECT_CODES = {"404", "NoSuchKey", "NotFound"}


class EventMediaStorageUnavailable(APIException):
    status_code = 503
    default_code = "storage_unavailable"
    default_detail = "Event media storage is temporarily unavailable."


class EventMediaUploadMissing(APIException):
    status_code = 409
    default_code = "upload_missing"
    default_detail = "Upload the photo before completing it."


class BoundedPhotoBuffer(BytesIO):
    def write(self, data):
        if self.tell() + len(data) > MAX_PHOTO_BYTES:
            raise ValidationError("Processed photo exceeds the storage size limit.")
        return super().write(data)


def _safe_photo(data, content_type):
    expected_format = PHOTO_FORMATS[content_type]
    try:
        with Image.open(BytesIO(data), formats=(expected_format,)) as photo:
            if photo.width * photo.height > MAX_PHOTO_PIXELS:
                raise ValidationError("Photo exceeds the allowed pixel count.")
            if getattr(photo, "is_animated", False):
                raise ValidationError("Animated images are not supported.")
            photo.load()
            ImageOps.exif_transpose(photo, in_place=True)
            has_alpha = photo.mode in {"RGBA", "LA"} or "transparency" in photo.info
            target_mode = "RGBA" if has_alpha and expected_format != "JPEG" else "RGB"
            clean = photo.convert(target_mode) if photo.mode != target_mode else photo
            clean.info.clear()
            with BoundedPhotoBuffer() as output:
                clean.save(output, format=expected_format)
                return output.getvalue()
    except (OSError, ValueError, SyntaxError, struct.error, Image.DecompressionBombError) as exc:
        raise ValidationError("Upload must contain a valid photo of the declared format.") from exc


def _validate_intent(upload):
    if upload.content_type not in PHOTO_FORMATS:
        raise ValidationError("Only JPEG, PNG and WebP photos are supported.")
    if not 1 <= upload.size_bytes <= MAX_PHOTO_BYTES:
        raise ValidationError("Upload size is outside the allowed photo range.")


class EventMediaStorage(S3MultipartService):
    def _media_client(self):
        if not self.bucket or not self._enabled():
            raise EventMediaStorageUnavailable()
        return self._client(config=Config(
            signature_version="s3v4",
            connect_timeout=3,
            read_timeout=10,
            retries={"total_max_attempts": 1},
            request_checksum_calculation="when_required",
        ))

    def sign_upload(self, upload) -> str:
        _validate_intent(upload)
        expires_in = min(UPLOAD_URL_SECONDS, upload.upload_url_seconds)
        if expires_in <= 0:
            raise ValidationError("Upload authorization has expired.")
        try:
            return self._media_client().generate_presigned_url(
                ClientMethod="put_object",
                Params={
                    "Bucket": upload.storage_bucket,
                    "Key": upload.staging_key,
                    "ContentLength": upload.size_bytes,
                    "ContentType": upload.content_type,
                },
                ExpiresIn=expires_in,
            )
        except (BotoCoreError, ClientError) as exc:
            raise EventMediaStorageUnavailable() from exc

    def finalize(self, upload) -> dict:
        _validate_intent(upload)
        try:
            client = self._media_client()
            staged = client.get_object(Bucket=upload.storage_bucket, Key=upload.staging_key)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in MISSING_OBJECT_CODES:
                raise EventMediaUploadMissing() from exc
            raise EventMediaStorageUnavailable() from exc
        except BotoCoreError as exc:
            raise EventMediaStorageUnavailable() from exc

        try:
            with staged["Body"] as body:
                if staged["ContentLength"] != upload.size_bytes:
                    raise ValidationError("Stored photo size does not match the declared size.")
                data = body.read(upload.size_bytes + 1)
            if len(data) != upload.size_bytes:
                raise ValidationError("Stored photo size does not match the declared size.")
            clean = _safe_photo(data, upload.content_type)
            client.put_object(
                Bucket=upload.storage_bucket,
                Key=upload.final_key,
                Body=clean,
                ContentLength=len(clean),
                ContentType=upload.content_type,
                CacheControl="private, no-store",
            )
        except (BotoCoreError, ClientError) as exc:
            raise EventMediaStorageUnavailable() from exc
        return {"size_bytes": len(clean), "content_type": upload.content_type}

    def sign_download(self, upload) -> str:
        fallback = re.sub(r"[^\w .-]", "_", upload.filename, flags=re.ASCII)
        encoded_filename = quote(upload.filename, safe="")
        disposition = f'inline; filename="{fallback}"; filename*=UTF-8\'\'{encoded_filename}'
        try:
            return self._media_client().generate_presigned_url(
                ClientMethod="get_object",
                Params={
                    "Bucket": upload.storage_bucket,
                    "Key": upload.final_key,
                    "ResponseContentType": upload.final_content_type,
                    "ResponseContentDisposition": disposition,
                    "ResponseCacheControl": "private, no-store",
                },
                ExpiresIn=DOWNLOAD_URL_SECONDS,
            )
        except (BotoCoreError, ClientError) as exc:
            raise EventMediaStorageUnavailable() from exc

    def _delete(self, upload, key) -> None:
        try:
            self._media_client().delete_object(Bucket=upload.storage_bucket, Key=key)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in MISSING_OBJECT_CODES:
                raise EventMediaStorageUnavailable() from exc
        except BotoCoreError as exc:
            raise EventMediaStorageUnavailable() from exc

    def delete_staged(self, upload) -> None:
        self._delete(upload, upload.staging_key)

    def delete_final(self, upload) -> None:
        self._delete(upload, upload.final_key)
