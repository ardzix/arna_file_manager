# API Specification

## Conventions

- All authenticated endpoints accept `Authorization: Bearer <jwt>`
- JWT is verified locally using the configured public key
- JSON is the default request and response format
- Timestamps are ISO 8601 UTC
- UUIDs are string identifiers

Base URL example:

```text
https://storage.arnatech.id/api
```

## Auth Context

Expected JWT claims include:

```json
{
  "token_type": "access",
  "user_id": "ce079f91-9d06-407a-a790-98d143956760",
  "org_id": "0fd36716-e6b8-415b-9c30-ad7127c202c3",
  "org_name": "BAF Production",
  "roles": [],
  "permissions": [],
  "is_owner": true
}
```

## Upload Workflow

### 1. Initiate Upload

`POST /files/upload`

Purpose:

- create file record
- assign canonical UUID URL
- initiate multipart upload

Request body:

```json
{
  "filename": "avatar.png",
  "size_bytes": 582314,
  "mime_type": "image/png",
  "owner_scope": "user",
  "visibility": "private",
  "folder_id": "63a4db61-c8e2-4620-8c36-e402981db4a4"
}
```

Response:

```json
{
  "file_id": "0df6d19d-4c9f-4eb1-8dca-e5fd20f3f4db",
  "url": "https://storage.arnatech.id/0df6d19d-4c9f-4eb1-8dca-e5fd20f3f4db",
  "status": "upload_pending",
  "multipart": {
    "upload_id": "s3-provider-upload-id",
    "part_size_bytes": 8388608,
    "expires_at": "2026-03-29T10:00:00Z"
  }
}
```

Notes:

- Return the stable file URL immediately
- The URL is safe for downstream services to store before upload completion

### 2. Presign Upload Parts

`POST /files/{file_id}/parts/presign`

Request body:

```json
{
  "parts": [1, 2, 3]
}
```

Response:

```json
{
  "file_id": "0df6d19d-4c9f-4eb1-8dca-e5fd20f3f4db",
  "parts": [
    {
      "part_number": 1,
      "url": "https://s3-compatible.example/upload-part-1"
    },
    {
      "part_number": 2,
      "url": "https://s3-compatible.example/upload-part-2"
    },
    {
      "part_number": 3,
      "url": "https://s3-compatible.example/upload-part-3"
    }
  ]
}
```

### 3. Complete Multipart Upload

`POST /files/{file_id}/complete`

Request body:

```json
{
  "parts": [
    {
      "part_number": 1,
      "etag": "\"etag-part-1\""
    },
    {
      "part_number": 2,
      "etag": "\"etag-part-2\""
    }
  ]
}
```

Response:

```json
{
  "file_id": "0df6d19d-4c9f-4eb1-8dca-e5fd20f3f4db",
  "url": "https://storage.arnatech.id/0df6d19d-4c9f-4eb1-8dca-e5fd20f3f4db",
  "status": "active",
  "size_bytes": 582314,
  "mime_type": "image/png"
}
```

### 4. Abort Multipart Upload

`POST /files/{file_id}/abort`

Response:

```json
{
  "file_id": "0df6d19d-4c9f-4eb1-8dca-e5fd20f3f4db",
  "status": "aborted"
}
```

## File Metadata And Management

### Get File Metadata

`GET /files/{file_id}`

Response:

```json
{
  "id": "0df6d19d-4c9f-4eb1-8dca-e5fd20f3f4db",
  "url": "https://storage.arnatech.id/0df6d19d-4c9f-4eb1-8dca-e5fd20f3f4db",
  "display_name": "avatar.png",
  "visibility": "private",
  "owner_scope": "user",
  "folder_id": "63a4db61-c8e2-4620-8c36-e402981db4a4",
  "status": "active"
}
```

### Update File Metadata

`PATCH /files/{file_id}`

Request body example:

```json
{
  "display_name": "avatar-new.png",
  "visibility": "public"
}
```

### Move File

`POST /files/{file_id}/move`

Request body:

```json
{
  "folder_id": "9c85a0ef-8e2a-4927-b77f-7c90fdb96f2b"
}
```

Response:

```json
{
  "file_id": "0df6d19d-4c9f-4eb1-8dca-e5fd20f3f4db",
  "folder_id": "9c85a0ef-8e2a-4927-b77f-7c90fdb96f2b"
}
```

### Delete File

`DELETE /files/{file_id}`

Behavior:

- soft delete file metadata
- optionally schedule storage cleanup

## Folder API

### Create Folder

`POST /folders`

Request body:

```json
{
  "name": "Profile Pictures",
  "parent_id": null,
  "owner_scope": "user"
}
```

### List Folder Children

`GET /folders/{folder_id}/children`

Response:

```json
{
  "folder": {
    "id": "63a4db61-c8e2-4620-8c36-e402981db4a4",
    "name": "Profile Pictures"
  },
  "folders": [],
  "files": [
    {
      "id": "0df6d19d-4c9f-4eb1-8dca-e5fd20f3f4db",
      "display_name": "avatar.png",
      "url": "https://storage.arnatech.id/0df6d19d-4c9f-4eb1-8dca-e5fd20f3f4db"
    }
  ]
}
```

### Update Folder

`PATCH /folders/{folder_id}`

### Delete Folder

`DELETE /folders/{folder_id}`

Behavior:

- soft delete folder
- either prevent delete if non-empty or require explicit move strategy

## Stable URL Access

### Resolve And Access File

`GET /{uuid}`

Behavior:

1. Resolve `uuid` to file record
2. Evaluate access policy
3. Return one of:
   - `302` redirect to short-lived presigned GET URL
   - proxied file stream
   - `403` if not allowed
   - `404` if not found or intentionally hidden

## Authorization Rules

### `private`

- owner only
- org admins can optionally be granted override later, but keep v1 strict unless needed

### `org`

- requester must be authenticated
- requester `org_id` must match file `owner_org_id`

### `public`

- unauthenticated access allowed if product chooses public resolver behavior
- alternatively authenticated optional but not required

### `shared`

- requester must match explicit share grant
- best deferred from v1 unless required

## Validation Rules

- reject unsupported MIME types if policy configured
- enforce max file size at initiation
- ensure completed multipart upload part list is ordered and complete
- ensure file owner scope aligns with JWT context

## Error Format

Recommended standard:

```json
{
  "error": {
    "code": "permission_denied",
    "message": "You do not have access to this file."
  }
}
```

Example error codes:

- `invalid_token`
- `permission_denied`
- `file_not_found`
- `upload_expired`
- `invalid_part_list`
- `invalid_visibility`
- `invalid_owner_scope`

## Minimal Client Flow Example

Example: SSO profile picture upload.

1. SSO frontend calls `POST /files/upload`
2. File manager returns stable URL and multipart metadata
3. Frontend uploads parts directly to S3
4. Frontend calls `POST /files/{id}/complete`
5. Frontend saves returned `url` into SSO `profile_picture`

This keeps the SSO service independent from storage implementation details.

## Private CRM Attachments

`/api/v1/crm-attachments/{organization_id}/{tenant_id}/{attachment_id}` is reserved for an Arna SSO service token with the `storage` audience and `storage.crm_attachments` scope. The signed `org_id` must match the route. A signed `tenant_id`, when present, must also match. CRM authorizes access to the tenant and conversation before it calls File Manager. Every operation uses the service, organization, tenant, and attachment UUIDs to locate the file.

| Request | Result |
| --- | --- |
| `POST` to the attachment URL with `filename`, `content_type` and `size_bytes` | `201` on first use, or `200` for matching pending metadata. Returns `upload_url` and `upload_headers`. |
| `PUT` raw file bytes to `upload_url` with the returned headers | Writes to the staging prefix. The signer binds the exact `Content-Length` and `Content-Type`. Use a fixed-size file body so the client supplies `Content-Length`. The URL expires after 10 minutes. |
| `POST` to the attachment URL plus `/complete` | Verifies size and file format markers, then publishes the checked bytes to a separate private object. Returns `filename`, `content_type` and `size_bytes`. Safe to repeat after success. |
| `GET` from the attachment URL | Returns the same metadata and a signed `url` for a completed file. The URL expires after 60 seconds. PDF is downloaded. Images can be displayed inline, or requested with `?download=1`. |

Allowed types are JPEG, PNG, and PDF with a limit of 10 MiB each. Format detection checks file markers and size. This does not perform antivirus scanning or parse documents. URLs are temporary bearer credentials. Keep them out of logs and persist the attachment UUID in CRM.

Error responses use `error`, `detail`, and `request_id`. A conflicting re-init with different metadata returns `409 attachment_conflict`. Re-init after completion returns `409 attachment_already_completed`. The caller can recover through `GET`. Completion before a successful PUT returns `409 attachment_upload_missing`. Unavailable storage returns `503 storage_unavailable`.

The backing bucket must be private. For direct browser uploads, configure S3 CORS for `PUT` and `Content-Type` from the authorized dashboard origins and verify the signed PUT from a browser. Set object lifecycle expiry on `crm-attachments/pending/` after a period longer than the 10-minute upload window. Exclude `crm-attachments/ready/` from this expiry. A replay of an unexpired upload URL can write only to staging. Ready files are exposed through the CRM service route and are absent from generic File Manager listing and sharing. Choose retention for ready files separately with the CRM data owner.

## Private Event Media

The Wedding backend owns QR sessions, package entitlements, per-event quotas, and gallery moderation. Arna Storage owns the object keys, upload verification, private delivery, and deletion. Event media is accessed through this API with a grant and upload ID.

Call Storage from the server with a scoped SSO service token for audience `storage`. Use a dedicated trusted provisioning identity for `storage.event_media.grants.manage`. The provisioner resolves the verified customer organization and ArnaSite tenant and binds the event to the Wedding runtime's SSO service UUID. Keep the provisioning credential separated from the runtime that handles guest requests. The Wedding backend must check the guest session and event eligibility before selecting any grant or upload.

All routes below are relative to `/api/v1/event-media`.

| Request | Required scope and result |
| --- | --- |
| `POST /grants` with `organization_id`, `tenant_id`, `event_id`, and `service_id` | `storage.event_media.grants.manage`. Returns `grant_id`; reuse the same verified binding on retry. |
| `DELETE /grants/{grant_id}` | `storage.event_media.grants.manage`. Revokes the grant. Use Wedding's upload-window rules when the owner still needs gallery access after uploads close. |
| `POST /grants/{grant_id}/uploads` with `upload_id`, `filename`, `content_type`, and `size_bytes` | `storage.event_media.upload`. Pick one UUID per selected file and reuse it on retry. Save it alongside the eventual `file_id`. |
| `POST /grants/{grant_id}/uploads/{upload_id}/complete` | `storage.event_media.upload`. Validates the stored photo and returns private media metadata. Repeat the same request to recover its result. |
| `GET /grants/{grant_id}/files/{file_id}/download` | `storage.event_media.read`. Authorize the gallery audience in Wedding before forwarding the short-lived URL. The upload ID is also accepted at `GET /grants/{grant_id}/uploads/{upload_id}/download`. |
| `DELETE /grants/{grant_id}/uploads/{upload_id}` | `storage.event_media.delete`. Withdraw the media and remove the final object. The original service may perform this operation after grant revocation to honor retention. |

Forward only the upload URL and required headers to the guest. Use the raw file or Blob as the `PUT` body so the browser supplies the signed `Content-Length`, and send the returned `Content-Type`. The URL is valid for at most five minutes (`expires_at`). Retry capability issuance through the same upload intent until `intent_expires_at`, 15 minutes from creation. Verify against the deployed object provider from the Wedding origin, including the CORS preflight.

This API accepts static JPEG, PNG, and WebP up to 20 MiB and 20 megapixels. Completion processes one photo synchronously. Storage decodes and re-encodes the image, drops metadata, and saves a separate private result. A ready result can enter Wedding moderation. Bound concurrent completion requests in Wedding and verify peak event load before public rollout. Signed download URLs are valid for 60 seconds. Grant revocation blocks further URL issuance and completion. Issued URLs keep their provider expiry. Keep upload and download URLs out of logs.

The included Storage supervisor runs `python manage.py cleanup_event_media --watch` every five minutes. The command also supports a one-shot run. For production, apply an object-store lifecycle rule to `event-media/staging/` as a backstop for late writes and incomplete sessions. Scope the rule to staging, include noncurrent staging versions if versioning is enabled, and keep final files on the product's retention policy. Confirm the running container's supervisor configuration includes the cleanup program when using a mounted override.
