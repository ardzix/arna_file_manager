# Private E-Office PDF archive

`/api/v1/eoffice-archive/{organization_id}/{tenant_id}/{artifact_id}` is a service-only endpoint. Use a short-lived SSO token with audience `storage`, the workspace organization and tenant IDs, and the permission for the operation. Each object is namespaced by the service identity UUID as well as organization, tenant and artifact. Keep that service identity stable when rotating its secret.

| Method | Scope | Behavior |
| --- | --- | --- |
| PUT | `storage.eoffice_archive.write` | Store a PDF up to 20 MiB with an atomic S3 create-only condition. Existing keys return 409. |
| GET | `storage.eoffice_archive.read` | Return private PDF bytes as an attachment. |
| DELETE | `storage.eoffice_archive.cleanup` | Remove an artifact by ID for rollback. Missing objects return 204. |

The runtime should use a private bucket with support for S3 conditional PUT. Restrict the cleanup capability to the E-Office runtime. E-Office is responsible for document lifecycle. Explicit bucket retention, backups and staging validation are prerequisites for a production archive. This endpoint does not create browser-visible file records or public sharing links.
