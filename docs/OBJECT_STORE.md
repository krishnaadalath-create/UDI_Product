# Artifact storage: local directory or S3-compatible object store

Everything UDI keeps as files (Fusion generated files and load results, FBDI/HDL template versions, spooled chunks, execution artifacts)
goes through one `ArtifactStore` interface. Two backends implement it:

| | `local` (default) | `s3` |
|---|---|---|
| Select | `UDI_ARTIFACT_BACKEND=local`, `UDI_ARTIFACT_DIR=<dir>` | `UDI_ARTIFACT_BACKEND=s3` + the settings below |
| Several API/worker nodes | the directory MUST be a shared volume | works as is: any worker can resume any run |
| Encryption at rest | disk encryption / permissions | SSE-S3 (`AES256`) or SSE-KMS (`aws:kms`) requested per object |
| Integrity | atomic rename | SHA-256 sent as an S3 checksum (the service verifies the upload) and stored in object metadata (every read verifies the download) |

## S3 settings (environment, same as the DB URL: infrastructure configuration, never stored in flows or the database)
| Variable | Meaning |
|---|---|
| `UDI_S3_BUCKET` | bucket name (required) |
| `UDI_S3_PREFIX` | key prefix inside the bucket, e.g. `udi/prod` (lets installations share a bucket; they cannot see each other) |
| `UDI_S3_ENDPOINT` | endpoint URL for non-AWS products (MinIO, OCI, Ceph, ...). Must be `https://` |
| `UDI_S3_ALLOW_INSECURE=1` | allows an `http://` endpoint. **Local development only** |
| `UDI_S3_REGION` | default `us-east-1` |
| `UDI_S3_PATH_STYLE=1` | path-style addressing (MinIO and most S3-compatible products need it) |
| `UDI_S3_SSE`, `UDI_S3_KMS_KEY_ID` | `AES256` or `aws:kms` (+ key id/alias) |
| `UDI_S3_ACCESS_KEY_ID`, `UDI_S3_SECRET_ACCESS_KEY`, `UDI_S3_SESSION_TOKEN` | optional explicit credentials. Without them the standard chain is used (environment, shared config, instance/pod role): **prefer a role** |
| `UDI_S3_CONNECT_TIMEOUT`, `UDI_S3_READ_TIMEOUT`, `UDI_S3_MAX_ATTEMPTS` | defaults 5 s, 30 s, 4 attempts (a stalled store cannot hang a worker) |

Minimum bucket permissions for the identity UDI uses: `s3:PutObject`, `s3:GetObject`, `s3:DeleteObject`, `s3:ListBucket` (and `s3:GetBucketLocation`/`HeadBucket`) on the bucket and prefix. Add a lifecycle rule for retention; UDI does not delete finished runs' artifacts by itself.

## Checking it
* `python -m udi.artifacts check` (exit 0 = healthy): reaches the bucket, writes, reads back and deletes one probe object.
* Admin UI: **Workers** page -> "Artifact storage" (backend, bucket, endpoint, encryption, "Run storage check").
* API: `GET /api/v1/system/storage`, `POST /api/v1/system/storage/check` (both need `env.manage`; the check is audited as `storage.check`). Neither ever returns a credential.

## Behaviour you should know
* Paths follow the same rules as the local store (no `..`, no absolute paths, restricted characters), so nothing can address outside the prefix.
* A failure is an `ArtifactError` with the S3 error code only (e.g. `NoSuchBucket`, `AccessDenied`), never the endpoint, bucket, request or credentials.
* A tampered or corrupted object (body changed after it was written) fails with "failed its integrity check". Objects written by other tools (no checksum metadata) are readable but unverified.
* `exists()` cannot tell a missing bucket from a missing object (S3 answers HEAD with a bodyless 404 for both). Writes, reads and listing do report a wrong bucket; run the check after changing configuration.
* Artifacts are handled as bytes in memory and written with a single PUT (limit set by the service, 5 GB on AWS). Very large files need a streaming API that does not exist yet.
* S3-compatible products without strong read-after-write consistency may show a just-written object late; AWS S3 and MinIO are strongly consistent.

## Verified how
Against `moto` (an independent S3 implementation) served over real HTTP, never against AWS or a production MinIO. The same conformance tests run against the local store.
