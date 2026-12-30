# Lumios — Claude Code Guide

Photo library platform for professional photographers. Photographers upload libraries and share them with customers via unique links. Customers view watermarked previews and mark favourites. Photographer is notified when a customer completes their selection.

Domain: **lumios.at** (landing page), **app.lumios.at** (app), **api.lumios.at** (API); the old `*.niecke-it.de` hosts redirect permanently | Open source

---

## Stack

| Layer | Technology |
|---|---|
| Backend API | Python 3.14, Flask 3.x, Gunicorn, python-slim container, uv (package mgmt) |
| Admin UI | Flask + Jinja2 templates, integrated in backend under `/admin` |
| Frontend SPA | React 19, TanStack Query, TanStack Router (file-based), Vite 8, TypeScript |
| Landing page | Separate static site, own nginx Deployment in the Talos cluster |
| Database | PostgreSQL 19 (StatefulSet in the Talos cluster, PVC on `hcloud-volumes`) |
| Cache / Sessions | Redis 8 (Deployment in the Talos cluster, no persistence) |
| File storage | S3-compatible object storage (Versity Gateway locally, Hetzner object storage in production) via boto3 |
| Image processing | Pillow on the `photo` worker (thumbnail + watermarked preview, `process_photo`); videos (ffmpeg) run on the `video` worker |
| Background jobs | Procrastinate (PostgreSQL-backed queue), worker pods on the backend image — see Background Worker |
| Auth | Google OAuth 2.0 (photographers + admins); JWT tokens for API; UUID share links (customers) |
| Email | Brevo (formerly Sendinblue) transactional API |
| Observability | OpenTelemetry → OTLP exporter (Jaeger locally), off unless `OTEL_EXPORTER_ENDPOINT` is set |
| CDN / SSL / Domain | Cloudflare free plan (proxy, SSL termination, edge caching) |
| IaC | Managed in the separate `Niecke/infrastructure` repo |
| Local dev | Podman + podman-compose |

---

## Repository Layout

```
lumios/
├── backend/                  # Flask application (start here)
│   ├── app/
│   │   ├── blueprints/
│   │   │   ├── admin.py      # /admin — Jinja2 UI, admin role required
│   │   │   ├── auth.py       # /auth — Google OAuth, login, logout (session-based)
│   │   │   ├── health.py     # /health (monitoring) and /health/ready (readiness: DB + Redis + schema)
│   │   │   └── api/          # JSON API (JWT-authenticated)
│   │   │       ├── __init__.py       # Parent blueprint, url_prefix=/api/v1
│   │   │       ├── auth.py           # /api/v1/auth — JWT login, register, OAuth
│   │   │       ├── libraries.py      # /api/v1/libraries — CRUD, watermark mgmt
│   │   │       ├── images.py         # /api/v1/libraries/<id>/images — upload, delete
│   │   │       ├── videos.py         # /api/v1/libraries/<id>/videos — presigned upload, finalize
│   │   │       ├── public.py         # /api/v1/public — share links, waitlist, registration status
│   │   │       ├── notifications.py  # /api/v1/notifications — user notifications
│   │   │       ├── support.py        # /api/v1/support — support tickets
│   │   │       └── feedback.py       # /api/v1/feedback — user feedback/ratings
│   │   ├── services/
│   │   │   ├── agb.py        # apply_agb_acceptance_now(): shared by the CLI command and the daily worker task
│   │   │   ├── audit.py      # Audit log creation helpers
│   │   │   ├── auth.py       # Auth service logic
│   │   │   ├── covers.py     # Library cover: enqueue, generate from previews, presigned cover_url
│   │   │   ├── gallery_access.py # Password-protected galleries: the signed per-gallery access cookie
│   │   │   ├── gdpr_export.py # GDPR export job: collect the account data, stream the ZIP to gdpr-exports/
│   │   │   ├── images.py     # Pillow processing: watermarked preview + thumbnail
│   │   │   ├── mail.py       # Brevo email sending
│   │   │   ├── mail_texts.py # Per-language text catalogue of the user-facing mails (de/en)
│   │   │   ├── metrics.py    # Prometheus counters, queue gauge collector, /metrics server (see Metrics)
│   │   │   ├── redis_client.py # Shared Redis client
│   │   │   ├── scan.py       # Upload check of photos/videos in the workers (verdicts) + quarantine of rejected files
│   │   │   ├── schema.py     # Is the DB schema at/past this code's Alembic head? (readiness checks)
│   │   │   ├── storage.py    # S3-compatible storage operations
│   │   │   ├── token.py      # JWT token generation/validation
│   │   │   ├── videos.py     # Video validation, ffmpeg probe + thumbnail extraction
│   │   │   ├── worker_probe.py # Worker pods' /live + /ready HTTP server (stdlib)
│   │   │   ├── workers.py    # Queue/worker state for the admin Workers page, retry + discard of failed jobs
│   │   │   └── zip_stream.py # Streaming ZIP download of a library
│   │   ├── migrations/       # Alembic migration files; procrastinate_schema.py applies the job-queue schema
│   │   ├── static/
│   │   ├── templates/
│   │   ├── tests/
│   │   ├── commands.py       # CLI commands: check_storage, purge_deleted_accounts, purge_audit_logs, purge_notifications, apply_agb_acceptance, seed_test_data, create_admin_user, set_admin_password
│   │   ├── config.py         # All env vars loaded here — fail-fast on missing
│   │   ├── current_user.py   # Thread-local current user helper
│   │   ├── log.py            # Structured JSON logging
│   │   ├── main.py           # App factory: create_app()
│   │   ├── models.py         # SQLAlchemy models
│   │   ├── password_handler.py # Argon2id config
│   │   ├── security.py       # @login_required, @require_role, @require_api_auth, @require_api_role
│   │   ├── worker.py         # Procrastinate app, queues (default/video/photo/export), tasks, schema wait + probe state
│   │   ├── tracing.py        # @traced decorator for OpenTelemetry spans
│   │   ├── gunicorn_conf.py # Gunicorn hooks: /metrics server in the master, multiprocess cleanup
│   │   └── gunicorn_logging.conf
│   ├── Dockerfile            # Multi-stage: builder + python-slim runtime
│   ├── entrypoint.py         # Waits for DB, runs flask db upgrade (unless RUN_MIGRATIONS=false), checks the S3 bucket (`flask check-storage`, unless STORAGE_STARTUP_CHECK=false), starts Gunicorn; `migrate` arg = migrate only; `worker --queue <name>` for the job workers (waits for the schema, serves `/live` + `/ready` on :8081)
│   ├── pyproject.toml        # Dependencies (managed via uv)
│   └── uv.lock               # Locked dependency versions
├── frontend/                 # React SPA (TanStack Router file-based routing)
│   ├── src/
│   │   ├── api/              # API client modules (auth, images, libraries, etc.)
│   │   ├── components/       # AppBar, CookieBanner, DownloadDialog, FeedbackWidget, InAppBrowserHint, LanguageSwitcher, UploadWidget
│   │   ├── uploads/          # App-level upload queue: store + provider, survives page changes
│   │   ├── i18n/             # i18next setup (index.ts) + locales/de.json, locales/en.json
│   │   ├── routes/           # File-based routes (TanStack Router): __root, index, login, register, activate, account, support, library.$libraryUuid
│   │   └── main.tsx
│   ├── Dockerfile
│   ├── nginx.conf.template
│   └── package.json
├── landingpage/              # Static landing page (nginx container)
├── charts/lumios/            # Helm chart (published as OCI chart on release)
├── docs/                     # Notes outside this guide (scaling-ideas.md)
├── deploy/                   # Flux GitOps manifests for production and staging on the Talos cluster (see deploy/README.md)
├── e2e/                      # Playwright end-to-end tests (run by e2e-tests.yml)
├── cloudflare-waf-rules.md   # Cloudflare WAF rule documentation
├── .github/workflows/        # CI/CD pipelines
├── docker-compose.pentest.yml # Isolated, seeded pentest target on 127.0.0.1 (see pentest/, scripts/pentest.sh)
├── pentest/                  # Pentest target: description (target.yaml), README, seed.py + its tests (not in the backend image)
├── scripts/pentest.sh        # up/down/reset/seed/status for the pentest target
├── docker-compose.yml        # Local dev: backend, workers, frontend, landingpage, postgres, redis, s3 (Versity Gateway), jaeger
├── CLAUDE.md                 # This file
├── FEATURES.md               # User-facing features per role (keep in sync, see Git & CI/CD)
└── README.md                 # Product description and local development
```

---

## Commands

```bash
# Local development
podman-compose up                        # Start all services
podman-compose up --build                # Rebuild after dependency changes

# Backend migrations (requires running services — run from lumios/)
# Always ensure services are up before generating or applying migrations:
podman-compose up -d --build --force-recreate
podman exec -e FLASK_APP="main:create_app()" lumios-backend /usr/bin/python3 -m flask db migrate -m "description"
podman exec -e FLASK_APP="main:create_app()" lumios-backend /usr/bin/python3 -m flask db upgrade

# Backend tests run against a real PostgreSQL 19 on tmpfs (fsync off), schema built by the Alembic migrations.
# Start the throwaway test database first (set POSTGRES_TEST_PORT / POSTGRES_PORT if 5432 is taken):
./scripts/test-db.sh start               # or: podman compose --profile test up -d postgres-test
./scripts/test-db.sh stop                # remove it again
./scripts/test-db.sh cleanup [-y]         # list, confirm and drop the lumios_test_* databases that belong to no worktree of this repository

# Backend tests (run from backend/)
# only for test setup (uv manages the virtualenv itself, no manual activation needed)
cd backend
uv sync --group test
# for each test run
uv run python -m pytest app/tests/ -v

# Dead code checks (CI runs the ruff check; knip is run manually, it needs npx to bring its own TypeScript 6 because the project uses TypeScript 7)
cd backend && uv run ruff check app/        # F401 / F841, configured in pyproject.toml
cd frontend && npm run knip

# Add/update a backend dependency
cd backend
uv add <package>==<version>          # adds to pyproject.toml + uv.lock
uv lock --upgrade-package <package>  # bump a pinned version

# Background worker (see Background Worker); the Helm chart runs these in the worker pods
python3 /entrypoint.py worker --queue video --concurrency 1   # run a pipeline's worker
python -m procrastinate --app=worker.worker_app shell         # inspect/retry jobs (from app/)

# CLI commands (registered in main.py)
flask purge-deleted-accounts             # Hard-delete accounts soft-deleted > 30 days (`ACCOUNT_RETENTION_DAYS` in config.py), and pending accounts whose 72 h activation token expired
flask purge-audit-logs                   # Purge audit logs older than 90 days
flask purge-notifications                # Purge notifications seen more than NOTIFICATION_RETENTION_DAYS (90) days ago
flask check-storage                      # HeadBucket on S3_BUCKET (10 s timeout; a 4xx other than 429 and config errors such as missing credentials fail at once, connection errors/timeouts, 5xx and 429 get 6 tries, 5 s apart); exit 1 naming bucket + endpoint. Run by the entrypoint before Gunicorn; never creates a bucket
flask apply-agb-acceptance               # Apply AGB acceptance after effective date (manual run; the default worker does it daily at 03:00 UTC)
flask create-admin-user --email <email>  # New admin with a random password, printed once (fails if the email exists)
flask set-admin-password [--email admin] # Set/reset an existing admin's password: hidden prompt on a TTY, else one line of stdin; never an argument
flask seed-test-data                     # Seed demo data (only runs when DEBUG=true; also run by entrypoint if SEED_TEST_DATA=true)

# Pentest target (throwaway VM only): isolated stack on 127.0.0.1:18080/18081/17070
scripts/pentest.sh up|down|reset|seed|status   # seed = python3 /pentest/seed.py in the backend container (needs DEBUG=true and PENTEST_MODE=true; idempotent)
cd backend && uv run python -m pytest ../pentest  # tests of pentest/seed.py (backend fixtures, same test database)

# Docker image (CI pattern)
docker build --build-arg GIT_SHA=$(git rev-parse --short HEAD) -t lumios-backend .
```

---

## Environment Variables

Defined and validated in `backend/app/config.py`. The app **refuses to start** if required vars are missing.

### Required
| Variable | Description |
|---|---|
| `SECRET_KEY` | Flask secret key, min 32 chars |
| `POSTGRES_PASSWORD` | PostgreSQL password |
| `JWT_SECRET` | JWT signing secret, min 32 chars |

### Optional (with defaults)
| Variable | Default | Description |
|---|---|---|
| `POSTGRES_USER` | `lumios` | DB user |
| `POSTGRES_HOST` | `postgres` | DB host |
| `POSTGRES_PORT` | `5432` | DB port |
| `POSTGRES_DB` | `lumios` | DB name |
| `REDIS_URL` | `None` | Falls back to filesystem sessions if unset. One shared connection pool (`services/redis_client.py`) serves sessions, caches and the binary preview cache |
| `WATERMARK_PREVIEW_CACHE_MAX_PER_LIBRARY` | `20` | Max cached watermark preview JPEGs per library in Redis (1 h TTL); the oldest are evicted first |
| `WATERMARK_PREVIEW_CACHE_MAX_BYTES` | `2097152` | Watermark previews larger than this (bytes) are served but not cached in Redis |
| `DEBUG` | `false` | Enables hot-reload, disables HTTPS enforcement |
| `GIT_HASH` | `dev` | Injected at Docker build time |
| `APP_VERSION` | `dev` | Release version, set at runtime by the Helm chart from the image tag |
| `BUILD_TIMESTAMP` | `unknown` | Build time, injected as a Docker build arg |
| `GOOGLE_CLIENT_ID` | — | Google OAuth client ID (backend / Jinja2 login) |
| `GOOGLE_CLIENT_SECRET` | — | Google OAuth client secret |
| `GOOGLE_FRONTEND_CLIENT_ID` | — | Separate OAuth client for React frontend (GIS flow) |
| `PUBLIC_BASE_URL` | `http://localhost:8080` | Must match OAuth redirect URIs |
| `FRONTEND_URL` | `http://localhost:5173` | URL of the React frontend |
| `JWT_EXPIRY_SECONDS` | `3600` | JWT token lifetime |
| `ADMIN_SESSION_LIFETIME_SECONDS` | `28800` | Absolute lifetime (8 h, counted from login) of an admin UI session; continuous use does not extend it |
| `S3_ENDPOINT_URL` | `http://s3:7070` | S3-compatible endpoint (Versity Gateway locally, Hetzner object storage in prod) |
| `S3_PUBLIC_ENDPOINT_URL` | same as above | Public URL for presigned URLs (must be browser-reachable) |
| `S3_ACCESS_KEY` | — | S3/HMAC access key |
| `S3_SECRET_KEY` | — | S3/HMAC secret key |
| `S3_BUCKET` | `lumios` | Bucket name |
| `S3_REGION` | `auto` | S3 signing region passed to boto3 (Helm: `s3.region`; Hetzner: `nbg1`/`fsn1`/`hel1`) |
| `VIDEO_UPLOADS_ENABLED` | `false` | Feature gate for the video upload routes |
| `MAX_VIDEO_FILE_SIZE` | `209715200` | Max video size in bytes (200MB) |
| `OTEL_EXPORTER_ENDPOINT` | — | OTLP endpoint (e.g. Jaeger); tracing is enabled when set |
| `SENTRY_DSN` | — | Sentry DSN; error tracking is off while empty |
| `SENTRY_ENVIRONMENT` | — | Sentry environment (`lumios` / `lumios-staging`, set by the Helm chart) |
| `SENTRY_RELEASE` | `$APP_VERSION` | Sentry release (`lumios-backend@<tag>` from the chart) |
| `SENTRY_TRACES_SAMPLE_RATE` | `0.0` | Sentry trace sampling; 0 = errors only |
| `BREVO_API_KEY` | — | Brevo transactional email API key |
| `MAIL_SENDER_EMAIL` | `hello@lumios.at` | Sender email address |
| `MAIL_SENDER_NAME` | `Lumios` | Sender display name |
| `BACKUP_DATABASE_BUCKET` / `BACKUP_PHOTOS_BUCKET` | — | Off-site backup buckets listed by the admin System page; empty = "not configured" |
| `BACKUP_DATABASE_ACCESS_KEY` / `_SECRET_KEY`, `BACKUP_PHOTOS_ACCESS_KEY` / `_SECRET_KEY` | — | **Read-only** HMAC keys of the two backup buckets (Helm: `backup.readOnly.*`) |
| `BACKUP_GCS_ENDPOINT` | `https://storage.googleapis.com` | S3-compatible endpoint of the backup buckets |
| `ADMIN_EMAIL` | — | Admin notification email |
| `BREVO_WAITLIST_LIST_ID` | `0` | Brevo contact list for waitlist (0 = disabled) |
| `MAX_USERS` | `100` | Max registered users: active users plus pending users whose activation token is still valid (72 h; a pending row without token timestamp counts too) |
| `FAILED_LOGIN_MAX_ATTEMPTS` | `5` | Failed password logins per client IP before it is blocked |
| `FAILED_LOGIN_BLOCK_MINUTES` | `15` | How long a client IP stays blocked (Redis TTL; in-memory fallback without Redis) |
| `TRUSTED_PROXY_COUNT` | `1` | Proxies appending to `X-Forwarded-For`; the client IP is that many entries from the right (`services/login_protection.py::get_client_ip`: login lockout, rate limiter, audit log IP, gallery view dedupe) |
| `CURRENT_AGB_VERSION` | `1.0` | Current Terms of Service version |
| `LANDINGPAGE_URL` | `https://lumios.at` | Landing page origin (CORS allowlist) |
| `MAX_CONTENT_LENGTH` | `20MB` | Max upload size |
| `RUN_MIGRATIONS` | `true` | Read by `entrypoint.py`: run `flask db upgrade` before starting Gunicorn. The Helm chart sets `false` on the backend Deployment; the migrate Job (regular Job on a first install, `pre-upgrade` hook on upgrades) runs `entrypoint.py migrate` instead |

### Secondary configuration

Also read in `backend/app/config.py`, `backend/entrypoint.py` or `services/storage.py`; the defaults are usually fine.

| Variable | Default | Description |
|---|---|---|
| `BACKUP_OVERDUE_SECONDS` | `129600` | Age (36 h) after which a backup counts as overdue |
| `BACKUP_CACHE_TTL` | `300` | Redis TTL (seconds) of the backup bucket listing |
| `OTEL_SERVICE_NAME` | `lumios-backend` | Service name reported to tracing |
| `OTEL_SERVICE_VERSION` | `$GIT_HASH` | Service version reported to tracing |
| `VIDEO_JOB_TIMEOUT_SECONDS` | `600` | Upper bound for one ffmpeg call of a video job; a hung process is killed and the job retried |
| `GDPR_EXPORT_ARCHIVE_MAX_GIB` | `50` | GDPR exports are split into ZIP files of at most about this size (1–70; one file can go past it by one photo or video) (Helm: `backend.gdprExportArchiveMaxGib`) |
| `NOTIFICATION_RETENTION_DAYS` | `90` | Notifications seen (`seen_at`) longer ago than this are deleted by the daily `flask purge-notifications` CronJob; unseen ones are kept (Helm: `backend.notificationRetentionDays`) |
| `WORKER_JOB_RETENTION_DAYS` | `30` | Finished Procrastinate jobs (`succeeded`, `failed`, `cancelled`, `aborted`) and their events are deleted by the daily `clean_old_jobs` task once the job finished this many days ago (Helm: `backend.jobRetentionDays`) |
| `METRICS_PORT` | `9090` | Port of the Prometheus `/metrics` server of the backend (Gunicorn master) and of every worker pod; never routed by an Ingress (Helm: `metrics.port`) |
| `PROMETHEUS_MULTIPROC_DIR` | `/dev/shm/prometheus` | Set and emptied by `entrypoint.py` before Gunicorn starts; the Gunicorn workers write their counters there. Unset for the worker pods (one process each) |
| `INIT_ADMIN_PASSWORD` | random | Password of the seeded admin; generated (16 chars, letters, digits and `!@#\$%&*`) if empty |
| `MIN_PASSWORD_LENGTH` | `8` | Minimum password length |
| `PASSWORD_HASHER_TIME_COST` | `2` | Argon2id time cost |
| `PASSWORD_HASHER_MEMORY_COST` | `65536` | Argon2id memory cost (KiB) |
| `PASSWORD_HASHER_PARALLELISM` | `4` | Argon2id parallelism |
| `RATELIMIT_ENABLED` | `true` | Rate limiter switch; only disabled in tests |
| `GUNICORN_WORKERS` | `2*cpu+1` | Gunicorn worker count |
| `GUNICORN_THREADS` | `4` | Threads per Gunicorn worker (`gthread`; Helm: `backend.gunicornThreads`). `--timeout 60` is then only the worker heartbeat timeout, not a per-request limit, so a long ZIP download is not killed; keep threads ≤ the SQLAlchemy pool per process (3 + 3) |
| `STORAGE_STARTUP_CHECK` | `true` | Read by `entrypoint.py`: only `false`/`0`/`no` skips it, any other value runs `flask check-storage` before Gunicorn and exit 1 when the bucket is missing or unreachable. The app never creates a bucket. With `DEBUG=true` the check also sets the dev bucket CORS rule, so skipping it skips that too |
| `SEED_TEST_DATA` | unset | `true` makes the entrypoint run `flask seed-test-data` (needs `DEBUG=true`) |
| `SQLALCHEMY_TRACK_MODIFICATIONS` | `false` | Flask-SQLAlchemy modification tracking |
| `SQLALCHEMY_ENGINE_OPTIONS_POOL_PRE_PING` | `true` | Engine option `pool_pre_ping` |
| `SQLALCHEMY_ENGINE_OPTIONS_POOL_RECYCLE` | `3600` | Engine option `pool_recycle` (seconds) |
| `SQLALCHEMY_ENGINE_OPTIONS_POOL_TIMEOUT` | `30` | Engine option `pool_timeout` (seconds) |
| `SQLALCHEMY_ENGINE_OPTIONS_POOL_SIZE` | `3` | Engine option `pool_size` |
| `SQLALCHEMY_ENGINE_OPTIONS_MAX_OVERFLOW` | `3` | Engine option `max_overflow` |

Never commit `.env`. Never bake secrets into the Docker image.

---

## Database Schema

All models in `backend/app/models.py`. Migrations in `backend/app/migrations/versions/`.

```python
# Key relationships
User          --< roles_users >-- Role          # many-to-many
User (photographer) --< Library                 # one-to-many
Library             --< Image                   # one-to-many
Library             --< Video                   # one-to-many
User                --< SupportTicket           # one-to-many
SupportTicket       --< SupportTicketComment    # one-to-many
User                --< Notification            # one-to-many
User                --< Feedback                # one-to-many
User                --> AuditLog                # append-only
```

### Enums

- `SubscriptionType`: `free`, `standard`, `premium`
- `CustomerState`: `none`, `liked`
- `VideoProcessingStatus`: `uploading`, `processing`, `ready`, `failed`
- `ImageProcessingStatus`: `processing`, `ready`, `failed`
- `ScanStatus`: `pending`, `clean`, `rejected` (see Upload checks)
- `NotificationType`: `library_marked`, `library_viewed`, `ticket_comment_added`, `upload_rejected`
- `SupportTicketStatus`: `open`, `closed`
- `AuditLogType`: `user_created`, `user_activated`, `user_deactivated`, `user_reactivated`, `user_deleted`, `password_changed`, `password_set_by_admin`, `login_backend`, `login_frontend`, `login_failed`, `library_created`, `library_edited`, `library_deleted`, `library_finished`, `library_downloaded`, `picture_uploaded`, `picture_deleted`, `picture_downloaded`, `gdpr_export`, `activation_token_resent`, `video_uploaded`, `video_deleted`, `video_downloaded`, `worker_job_retried`, `worker_job_discarded`, `upload_rejected`

### Tables

**user** — `id, email, active, activation_pending, activation_token, account_type ('local' | 'google'), auth_string, created_at, last_login, deleted_at, agb_accepted_at, agb_version, password_changed_at, language ('de' | 'en', NULL = no preference), is_system, subscription (SubscriptionType, default free)`

`account_type` determines how the user authenticates:
- `'local'` — `auth_string` holds an Argon2id-hashed password. Used only for the seeded admin account.
- `'google'` — `auth_string` holds the Google `sub` (subject identifier). Set on first successful OAuth callback.

`password_changed_at` is set by `User.set_password()` (not by the transparent Argon2 rehash). `require_api_auth` rejects a JWT whose `iat` is before it with 401 `Session expired`, and `load_current_user` logs out an admin session whose login time (`session["auth_at"]`) is before it or older than `ADMIN_SESSION_LIFETIME_SECONDS` (must be > 0, checked at startup). The user's own request stays logged in: `POST /api/v1/auth/change_password` returns a fresh `token`, the admin routes re-stamp the current session (`restamp_session`: new session id, so copies of the old cookie are revoked, and `session["pw_auth_at"]` = now is compared with `password_changed_at` instead of `auth_at`; `auth_at` keeps the login time, so the 8 h limit is not restarted).

Quota limits come solely from the subscription tier (`SUBSCRIPTION_LIMITS` in `config.py`). See `User.effective_limits`.

**roles** — `id, name ('admin' | 'photographer'), description`

**roles_users** — `user_id FK, role_id FK` (junction table, indexed on both columns)

**libraries** — `id, uuid (unique, indexed), user_id FK, name, created_at, archived_at, deleted_at, finished_at, use_original_as_preview, download_enabled, is_private, password_hash, last_viewed_at, watermark_gcs_key, watermark_scale, watermark_position, public_upload_enabled, cover_key, watermark_run_id, watermark_run_total, watermark_run_done, watermark_run_failed, watermark_run_started_at`

`password_hash` is the Argon2id hash of the optional gallery password (NULL = none; see Share Link Mechanism). API responses only carry `has_password`.

The `watermark_run_*` columns hold the progress of the last watermark run (see Photo processing); `Library.watermark_run_state()` returns `{total, done, failed, active}` (`done + failed` clamped to `total`) or `None` before the first run, served as `watermark_run` by the library endpoints.

**images** — `id, uuid (unique, indexed), library_id FK, s3_key, original_filename, content_type, size, width, height, customer_state (CustomerState, default none), is_external, created_at, deleted_at, processing_status (ImageProcessingStatus, server default ready), scan_status (ScanStatus, server default clean; uploads start pending), scan_reason (reason code of a rejection)`

`processing_status` is `processing` from the upload until the `photo` worker has written the thumbnail and the preview (`ready`), or `failed` after the last run. Rows created any other way (and all rows older than the photo worker) are `ready`.

`Image.storage_path(variant)` builds the full S3 key: `photos/{photographer_id}/{library_id}/{variant}/{uuid}.{ext}` where variant is `originals`, `previews`, `thumbs` or `quarantine` (original of a rejected upload).

**videos** — `id, uuid (unique, indexed), library_id FK, s3_key, original_filename, content_type, size, width, height, duration_ms, video_codec, audio_codec, bitrate, processing_status (VideoProcessingStatus, default uploading), hevc_warning, customer_state (CustomerState, default none), is_external, created_at, deleted_at, scan_status (ScanStatus, server default clean; init starts pending), scan_reason`

`Video.storage_path(variant)` builds `photos/{photographer_id}/{library_id}/{originals|uploads|quarantine}/{uuid}.{ext}` or `.../thumbs/{uuid}.jpg` (`uploads` is the staging key of the presigned PUT, see Video Uploads). There is no `previews` variant: originals are served for streaming and thumbnails are always JPEG.

`is_external` on `images` and `videos` marks files uploaded by a customer through the public upload routes (`libraries.public_upload_enabled`) rather than by the photographer.

**support_tickets** — `id, user_id FK, subject, body, status (SupportTicketStatus, default open), created_at, updated_at`

**support_ticket_comments** — `id, ticket_id FK, body, created_at`

**notifications** — `id, created_at, seen_at, type (NotificationType), user_id FK, related_object`

**waitlist** — `id, email (unique), created_at`

**audit_logs** — `id (UUIDBinary), audit_type (AuditLogType), ip_address, audit_date (indexed), creator_id FK, related_object_type, related_object_id`

**job_runs** — `id, job_name (indexed), ran_at, status, records_affected, error_message`

**worker_heartbeats** — `hostname (PK), queue_name (indexed), started_at, last_heartbeat` — one row per worker pod, written every 10 s by `entrypoint.py worker`; a pod counts as alive for 30 s. Procrastinate's own `procrastinate_workers` has a heartbeat too but no queue name, so it cannot tell the pipelines apart.

**worker_job_errors** — `job_id (PK), queue_name, task_name, error_message, created_at` — last error line of a job (one truncated line, URLs and paths replaced), shown on the Workers page; removed on retry, discard or success

**feedbacks** — `id, user_id FK, rating, body, admin_note, created_at, updated_at`

**agb_updates** — `id, version, summary, notified_at (indexed), effective_at, applied_at`

### Rules
- `deleted_at` is set when a user/library/image is soft-deleted. Hard delete runs after 30 days (`ACCOUNT_RETENTION_DAYS`, `config.py`) via `flask purge-deleted-accounts`; until then `/admin/users` lists soft-deleted users with a `Deleted` badge and their purge date (only the GDPR export is offered for them).
- A pending account (`activation_pending`, not `is_system`) whose activation token is older than 72 h does not count toward `MAX_USERS` and is hard-deleted by the same nightly `flask purge-deleted-accounts`, which frees its address. Pending rows without `activation_token_created_at` (legacy) never expire. `POST /api/v1/auth/register` refuses a malformed address with 400 `Invalid email address`.
- `archived_at` on libraries is currently not set by any lifecycle job (the column exists, nothing populates it; issue #435 was closed as not planned). The object storage provider has no storage tiers, so there is no lifecycle rule either; the column stays unused.
- Audit logs retain for 90 days then are purged via `flask purge-audit-logs` (IP address is personal data under GDPR).
- Seen notifications are deleted `NOTIFICATION_RETENTION_DAYS` (90) days after `seen_at` by `flask purge-notifications`; unseen notifications are kept.

---

## Flask App Patterns

Follow the existing codebase conventions precisely:

```python
# Blueprint registration in main.py create_app()
# Template-based routes (session auth):
from blueprints.auth import auth
app.register_blueprint(auth)

# API routes (JWT auth, nested under /api/v1):
from blueprints.api import api
app.register_blueprint(api)
# Sub-blueprints are registered inside blueprints/api/__init__.py

# Route protection — template routes (session-based)
from security import login_required, require_role

@admin.route('/admin/dashboard')
@login_required
@require_role('admin')
def dashboard():
    ...

# Route protection — API routes (JWT-based)
from security import require_api_auth, require_api_role

@libraries_api.route("", methods=["GET"])
@require_api_auth
@require_api_role("photographer")
def list_libraries():
    ...

# DB queries — always use SQLAlchemy 2.x style
from sqlalchemy import select
users = db.session.execute(select(User).where(User.active == True)).scalars().all()

# Audit logging — use the audit service
from services.audit import create_audit_log

# Rate limiting — use existing limiter from main.py
from main import limiter

@auth.route('/login', methods=['POST'])
@limiter.limit("2 per second")
def login():
    ...
```

### Security constraints (never skip these)
- Template routes are CSRF-protected via flask-wtf; API blueprints are CSRF-exempt (JWT-authenticated)
- Sessions are server-side in Redis (`SESSION_COOKIE_HTTPONLY=True`, `SAMESITE=Lax`)
- Argon2id for all password hashing via `password_handler.py` — never use any other hash
- flask-talisman enforces HTTPS and CSP in production (`DEBUG=false`)
- Rate limiter is always active — do not bypass it in production code
- CORS is configured to allow only the landing page origin (`LANDINGPAGE_URL`) on `/api/v1/public/*`

---

## S3 File Handling

```python
# S3 key structure (built by Image.storage_path())
f"photos/{photographer_id}/{library_id}/originals/{uuid}.{ext}"
f"photos/{photographer_id}/{library_id}/previews/{uuid}.{ext}"   # watermarked
f"photos/{photographer_id}/{library_id}/thumbs/{uuid}.{ext}"     # 600px longest side
f"photos/{photographer_id}/{library_id}/covers/cover-{8 hex}.jpg"  # library cover (640x400), fresh key per run
f"photos/{photographer_id}/{library_id}/quarantine/{uuid}.{ext}"   # original of a rejected upload (see Upload checks)
f"photos/{photographer_id}/{library_id}/uploads/{uuid}.{ext}"      # video staging key of the presigned PUT, until the check

# Access rules
# - Originals: NEVER served to customers, no signed URLs issued
# - Previews + thumbnails: presigned URLs via storage service
# - Image uploads: Flask receives multipart, validates, then streams to S3
# - Video uploads: browser PUTs directly to S3 via presigned URL (see Video Uploads)
```

The customer gallery's "Save to Photos" dialog (phones) `fetch`es the photo's `download_url` from the bucket, so the bucket CORS rule must allow `GET` besides `PUT` (see `deploy/README.md`, "CORS on the bucket"); without it only the plain download link is offered.

### Upload validation (images)
1. MIME type must be `image/jpeg`, `image/png` or `image/webp` — reject everything else (videos have their own list, see Video Uploads); at most 20 MB and `MAX_IMAGE_PIXELS` (64 MP) width × height, see item 5
2. Library must have fewer than `max_images_per_library` images (respects subscription tier)
3. Photographer must own the library
4. Originals are stored with private metadata stripped, all three formats fail closed. JPEG (`_strip_jpeg_metadata`) is rewritten with an allowlist of segments (structure, JFIF, ICC profile, Adobe APP14); its EXIF block keeps only the Orientation tag, and the embedded thumbnail, XMP, IPTC, comments and other APPn segments are dropped. Data after the first EOI of the final scan (second image of an MPO / gain-map JPEG, motion-photo trailer, padding) is truncated, not rejected; a JPEG without EOI is rejected. PNG (`_strip_png_metadata`) and WebP (`_strip_webp_metadata`) keep only the EXIF Orientation; a PNG or WebP with an unparseable EXIF chunk is rejected with 415 too. PNG keeps an allowlist of rendering chunks and a PNG with a malformed chunk structure (bad length or CRC, data after IEND) is rejected with 415; a JPEG whose segments or EXIF cannot be parsed and a WebP that cannot be parsed are rejected with 415 as well, in `validate_upload`, nothing is stored
5. Pixel limit: an image with more than `MAX_IMAGE_PIXELS` (64 MP, `services/images.py`) pixels is rejected with 413 `Image dimensions too large (max 64 megapixels)`, checked from the header (`open_checked`) before any pixel is decoded; a `DecompressionBombError` from Pillow gives the same answer. Watermark logos get the same check (413 `Watermark dimensions too large (max 64 megapixels)`; a stored logo above the limit is skipped like an unreadable one). `PIL.Image.MAX_IMAGE_PIXELS` is set to the same value at import, so every other `Image.open` in the process warns above 64 MP and raises above 128 MP
6. Original filenames (images and videos, photographer and customer) are reduced to a plain name by `storage.sanitize_filename`: control characters dropped, `\` treated as `/`, only the last path component kept, capped at 255 characters (extension kept); a name left empty or only dots, also after the cut, becomes `upload.<ext>`. The gallery ZIP download (`GET /api/v1/public/libraries/<uuid>/download`) sanitises the member names again (capped at 240, `ZIP_MEMBER_NAME_MAX`, so the ` (n)` suffix fits) before de-duplication, and the GDPR export does its own (`gdpr_export._member_basename`), so rows stored before this rule are covered

### Photo processing (photo worker)
The upload request never decodes the pixels; the `photo` worker builds the derivatives (`services/images.py`, `worker.py`).

1. **Upload** (`POST .../images`, customer: `POST /public/libraries/<uuid>/images`): validate type, size, pixel count and library capacity, read width/height from the header (swapped for EXIF Orientation 5–8), strip the metadata, store **only the original**, insert the `Image` row as `processing`, commit, then `enqueue_process_photo(image.id)` (never raises; a failed enqueue leaves the photo `processing` and is logged). The response is 201 with `processing_status: "processing"` and `preview_url`/`thumb_url` = `null`.
2. **Process** — `process_photo(image_id, run_id=None)` on the `photo` queue: downloads the original, applies the EXIF orientation, writes the 600 px thumbnail and the watermarked preview (scaled to at most 2048 px long edge (`PREVIEW_MAX_PX`, never upscaled) before the library logo or the text tile is drawn, JPEG quality 85 (`PREVIEW_QUALITY`), lower qualities only above `PREVIEW_MAX_BYTES`), sets `ready`, invalidates the public and watermark-preview caches and queues the cover job (see Library covers). `lock=photo-<id>`, `queueing_lock=photo-<id>` (upload) or `photo-<id>-run-<run_id>` (watermark run, so a waiting upload job never swallows the counted run job). Idempotent: without a run id a `ready` photo is left alone; within a run only the preview is rewritten under the same key; a deleted or missing photo returns quietly.
3. **Retries** — at most `PHOTO_MAX_RUNS` (3) runs with backoff (`PHOTO_RETRY`). After the last run the job stays `failed` and the photo becomes `failed` (`mark_photo_failed`); within a watermark run the photo keeps its old preview and status and only the run counts the failure. A given-up job of a dead worker (`recover_stalled_jobs`) is handled the same way. **Retry** on `/admin/workers` (target: the image id) puts a non-run photo back to `processing`; for a run job it takes the counted failure back (`uncount_watermark_run_failure`), so the photo counts once, at its new outcome, and the run stays active meanwhile.
4. **Serving** — the photographer's list (`GET .../images`, `GET .../images/<image_id>`) presigns `original_url` always, `preview_url`/`thumb_url` only for `ready` photos. Customers (public list, state change, finish count, single and ZIP download), the watermark sample preview and the cover only use `ready` photos.
5. **SPA** — a photo that is not `ready` gets the hourglass / error tile like a video, never an `<img>` without a source; the media list polls every 3 s while any item is `processing`. After an upload the item stays in the upload widget for up to 3 s (`awaitPhotoPreview`, `GET .../images/<image_id>`, beside the queue; each request is aborted at the deadline) so a fast worker shows the thumbnail directly instead of a processing tile that is replaced a moment later.

**Watermark runs** — `POST .../watermark/apply` locks the library row and starts a run (`start_library_watermark_run`: new `watermark_run_id`, `total` = non-deleted photos, `done = failed = 0`), queues `apply_library_watermark(library_id, run_id)` (`lock` and `queueing_lock` `library-watermark-<id>`) and returns 202 `{watermark_run}`. While a run is active it returns 409 `{error, watermark_run}`; a run older than 6 h counts as lost and can be restarted. If the fan-out job cannot be queued the run is ended (`abort_watermark_run`) and the route returns 503. The fan-out task (superseded run ids do nothing) re-syncs `total`, resets `done`/`failed` (a retried fan-out queues every photo again) and queues one `process_photo(image_id, run_id, library_id)` per photo (`library_id` so the result is counted even if the image row is gone); each job counts once at its final outcome (`record_watermark_run_result`, an atomic `UPDATE … WHERE watermark_run_id = :run_id`, so results of an old run are ignored). A fan-out that fails for good ends the run. The SPA polls the library every 3 s while `watermark_run.active` and shows "x of y done, z failed".

**Memory** — the watermark is pasted onto the RGB photo in place (no RGBA copy), the thumbnail is resized straight from the decoded photo and an upright photo is not copied, and the preview is scaled down before it is watermarked, so a job holds about one full-size RGB copy. An 89.5 MP upload of ≥ 10 MB (measured before the 64 MP limit and with the earlier full-size preview path, so an upper bound) peaked at ~1.1 GiB RSS in the worker (~175 MiB baseline + ~930 MiB per job; a 50 MP camera JPEG ~520 MiB), so `worker-photo` runs one job at a time with a 1536Mi limit (`charts/lumios/values.yaml`); raise the limit together with the concurrency. Watermark run jobs are queued with priority -1 (`WATERMARK_RUN_JOB_PRIORITY`), below uploads, so a run never holds back new photos.

### Video Uploads

Videos are gated by `VIDEO_UPLOADS_ENABLED` and capped by `MAX_VIDEO_FILE_SIZE` (default 200MB). Allowed types: `video/mp4`, `video/quicktime` (MOV), `video/webm`, `video/x-m4v`. The code lives in `blueprints/api/videos.py` (photographer routes), `blueprints/api/public.py` (customer upload routes), `services/videos.py` and `worker.py`.

1. **Init** — `POST .../videos/init` validates type, size and library capacity, creates the `videos` row (`processing_status=uploading`) and returns a presigned S3 PUT URL (valid 1 h) whose signature includes the declared `Content-Length`, so storage refuses a body of any other size, also on a re-used URL. The URL signs the staging key `uploads/{uuid}.{ext}`, never the served `originals/` key, so a second PUT within the hour cannot replace checked bytes. The file never passes through Flask.
2. **Upload** — the client PUTs the file straight to S3.
3. **Finalize** — `POST .../videos/<uuid>/finalize` reads the staging object's real size from storage (`services/videos.py::upload_source_key`; rows from before the upload check were uploaded to `originals/` directly) (`storage.get_object_size`, `head_object`). An object larger than the size declared at init or than `MAX_VIDEO_FILE_SIZE` is deleted, the video row soft-deleted and the request answered with 422 (the presigned URL stays valid, so the row is not reused). Otherwise the real size is stored (it is what the quota counts), the status set to `processing` and a `process_video` job deferred on the `video` queue (see Background Worker).
4. **Process** — the `video` worker runs the job: ffmpeg probes metadata (duration, codecs, bitrate, `hevc_warning`) and extracts one frame, Pillow writes a 600px JPEG thumbnail. Status ends as `ready`, or `failed` after the last retry. A video that is already `ready` is left alone, so a re-run is harmless.
5. **Expiry** — the presigned PUT URL lives `VIDEO_UPLOAD_URL_TTL_SECONDS` (1 h). A row still `uploading` after that no longer counts toward the media limit or the storage quota (`services/quota.py`), and the `expire_unfinalized_videos` job deletes it (and any object) once `VIDEO_UPLOAD_EXPIRY_GRACE_SECONDS` (15 min) more have passed. Finalize loads the row `FOR UPDATE` and checks its age (`services/quota.py::check_finalize_allowed`): after the TTL it runs the quota check again for the video's size (the stale row freed its space, so it must still fit), after TTL + grace it answers 404 whether or not the job has run. The job takes rows in batches of 100 with `FOR UPDATE SKIP LOCKED` and commits per batch, so it never deletes a row a finalize is holding.
6. **Serving** — there is no preview transcode. Originals are streamed to customers; the thumbnail is the only derived file.

### Background Worker

Jobs are enqueued by the backend and run by separate worker pods. Queue and results live in PostgreSQL ([Procrastinate](https://procrastinate.readthedocs.io), `procrastinate_*` tables), so jobs survive a restart of the backend or a worker. No Celery, no Redis queue.

| Queue | Deployment | Concurrency | Used for |
|---|---|---|---|
| `default` | `worker-default` | 4 | mail jobs (`send_*_email`, `resend_activation`, `services/mail.py`: `notify_*` enqueues, `send_*` sends; 3 runs, a Brevo 4xx other than 429 is not retried); the periodic `recover_stalled_jobs` task (every 5 min); the periodic `apply_agb_acceptance` task (daily, 03:00 UTC: `services/agb.py::apply_agb_acceptance_now`, shared with `flask apply-agb-acceptance`; applies notices whose effective date has passed, idempotent); the periodic `clean_old_jobs` janitor (daily, 00:00 UTC: deletes finished jobs older than `WORKER_JOB_RETENTION_DAYS` in batches of 1000, with their events and `worker_job_errors` rows; logs the count only); the periodic `expire_unfinalized_videos` task (every 15 min: `services/videos.py::expire_unfinalized_uploads` hard-deletes videos still `uploading` 75 min after init, soft-deleted ones included, and their `uploads/` and `originals/` objects first; a failed object delete keeps the row for the next run; logs the count only) |
| `video` | `worker-video` | 1 | `process_video`: ffmpeg probe + thumbnail |
| `photo` | `worker-photo` | 1 | `process_photo` (thumbnail + watermarked preview of an uploaded photo, 3 runs) and `apply_library_watermark` (fan-out of a watermark run), see Photo processing; `generate_library_cover` (see Library covers) |
| `export` | `worker-export` | 1 | `gdpr_export` (`services/gdpr_export.py`: JSON files + photo and video objects read with `iter_object_chunks`, ZIP from `stream_zip`, split into ZIPs `gdpr-exports/<id>/<ts>-partNN.zip` of at most about `GDPR_EXPORT_ARCHIVE_MAX_GIB` (50) GiB each (the split happens between two files; the JSON files are always in `part01`), each uploaded with `storage.upload_stream` in fixed 8 MiB parts, so memory stays at one part (10,000 parts = 78 GiB per ZIP); duplicate member names get a ` (n)` counter that never collides with a real name, across all parts); the read transaction ends before the upload; member names are sanitised basenames; only a missing object (`NoSuchKey`/404) is skipped with a warning, any other read error fails the run; unfinished multipart uploads of the export's parts (a run killed hard) are aborted before the upload, and parts of an earlier failed run that this run did not rewrite are deleted after it, and the parts this run stored are deleted when a later part fails; each photo or video gets one member name shared by all its variants; the next object is opened only once its ZIP is known to take it; the audit log line names every part; 3 runs (8 when the earlier runs were only cut off by a dead worker, `WorkerStalled`, e.g. a rollout), a user that no longer exists fails the job at once (`GdprExportUserMissing`, not retried), `lock`/`queueing_lock` `gdpr-export-<user_id>`; audit `gdpr_export` written only by the job, after a successful upload (no IP; the route writes none); pod grace period 120 s, too short for a large export, which then restarts from `part01`). Its own queue, so an export that runs for hours never holds back the photo jobs; memory is the worker baseline plus one 8 MiB part (384Mi limit) |


- **Code:** `app/worker.py` holds the `procrastinate.App` (`worker_app`), the queue names and the tasks. A task runs inside the Flask app context (`get_flask_app()`). Enqueue from a request with `process_video_task.configure(...).defer(...)` after `open_for_defer()`; import `worker` lazily inside the function, `worker.py` imports the services. `open_for_defer()` is a no-op inside a worker (the app is already open asynchronously there), so a job can queue another job (`process_photo` queues the cover).
- **Retries:** `process_video` runs at most `VIDEO_MAX_RUNS` (3) times with backoff (7 s, then 11 s). Errors are not swallowed in the service: the exception reaches the worker, which retries. After the last run the job stays in status `failed` (the dead letter, never deleted) and the video is marked `failed`.
- **Idempotency:** `lock=queueing_lock=video-<uuid>` keeps one job per video; a job for a `ready` video returns early.
- **Timeout:** every ffmpeg call is bounded by `VIDEO_JOB_TIMEOUT_SECONDS`; the pod gets `terminationGracePeriodSeconds` to finish a running job.
- **Disk:** the job downloads the original to `/tmp` and fails once it receives more than `min(video.size, MAX_VIDEO_FILE_SIZE)` bytes (an object replaced after finalize). Every worker pod's `/tmp` is an `emptyDir` with `sizeLimit` `workers.<name>.tmpSizeLimit` (video `512Mi`, photo `128Mi`, default and export `64Mi`); past it the kubelet evicts the pod and `recover_stalled_jobs` retries the job.
- **Dead workers:** a job left in `doing` by a killed worker is retried by `recover_stalled_jobs` with the task's retry policy, and ends `failed` once that is used up. Keep `worker-default` enabled.
- **Admin page:** `/admin/workers` (`services/workers.py`) shows per pipeline the queued/running/failed/finished-24h counts, the oldest queued age and the pods' heartbeats, plus running jobs, a **Finished jobs** list (successful jobs, newest first, capped at 100 and limited to the last 30 days; filter by `?pipeline=` and `?task=`; target shown like the other lists, a job that succeeded after retries is marked `retried`; backed by the partial index `idx_procrastinate_jobs_succeeded`) and failed jobs with **Retry** (library `retry_job_by_id`, video back to `processing`) and **Discard** (deletes the failed job; its events cascade). Both are audit logged. The current video step comes from Redis (`worker:video-step:<uuid>`); without `REDIS_URL` it is kept in the worker process only, so the web app shows no step then. A retry counts as one more attempt, so a retried video job runs once more and is not retried again by the policy.
- **Entrypoint:** `python3 /entrypoint.py worker --queue <default|video|photo|export> [--concurrency N]` waits for the database and runs the worker; the worker also starts a stdlib HTTP server (port 8081, `services/worker_probe.py`, only for the kubelet): `/live` is 200 while the database answered within the last 5 min (schema irrelevant: a missing schema never restarts the pod), `/ready` is 200 once the schema is at or past the code's head (re-checked every 30 s). It answers from the start, also while `wait_for_schema` blocks the Procrastinate loop (it logs the missing revisions, then at most every 60 s). The chart's startup/liveness probes use `/live`, readiness `/ready`; there is no exec probe.
- **Chart:** worker pods and the cleanup CronJobs read the reduced Secret `<fullname>-worker` (`charts/lumios/templates/worker-secret.yaml`: database, Redis, S3, Brevo, Sentry; no Google client secret, no backup keys; `SECRET_KEY`/`JWT_SECRET` are placeholders derived by sha256, so a worker task must never sign anything the backend verifies). Backend, worker and cleanup containers run with `readOnlyRootFilesystem` and a size-limited `emptyDir` at `/tmp` (`tmpSizeLimit` in `values.yaml`; the video worker's must exceed `backend.maxVideoFileSize`); the image's `/app` belongs to root.
- **Local dev:** `podman-compose up` starts `worker-default`, `worker-video`, `worker-photo` and `worker-export`; inspect jobs with `podman exec -it lumios-worker-video /usr/bin/python3 -m procrastinate --app=worker.worker_app shell` (`list_jobs`, `retry <id>`).
- **Schema and upgrades:** the queue tables are created by an Alembic revision that calls `migrations/procrastinate_schema.py::ensure_schema(bind, "<procrastinate migration version>")`. The helper records the applied version in `procrastinate_schema_version` and replays the library's SQL migrations up to that version. `procrastinate[psycopg]` is pinned exactly in `pyproject.toml`; **a bump needs a new Alembic revision** calling `ensure_schema` with the new highest version in `procrastinate/sql/migrations/` (the `pre` and `post` scripts of a version run together in the migrate Job, which is fine while no new pod runs; a later upgrade that ships `pre`/`post` scripts may need the two-step procedure of the Procrastinate docs for rolling workers). `procrastinate_*` tables are excluded from Alembic autogenerate (`include_object`). Migration files run inside the Alembic transaction, so `ensure_schema` strips `CONCURRENTLY` from their `CREATE`/`DROP INDEX` statements (never from `schema.sql`); `tests/test_procrastinate_schema.py` fails when the highest `PROCRASTINATE_VERSION` in `migrations/versions/` lags the installed library, and Renovate never automerges procrastinate (label `needs-schema-revision`).

### Upload checks

Every photo and video upload gets a structural check in the worker (#523, owner decision of 2026-12-02): no virus scanner, no content moderation, no external service, so the privacy policy and AVV are unchanged. `services/scan.py` holds the pure checks (they return a `ScanResult` verdict) and the quarantine helpers.

- **Status:** `images.scan_status` / `videos.scan_status` is `pending` for new uploads (`process_and_store_image`, `init_video_upload`), `clean` after the check, `rejected` with a `scan_reason` code. Rows that existed before (and rows created elsewhere) are `clean` (server default).
- **Photos** (`process_photo`, before the preview; also within a watermark run while the photo is still `pending`, never again once `clean`): magic bytes of the stored object and Pillow's format against `content_type` (`type_mismatch`), header over `MAX_IMAGE_PIXELS` (`too_many_pixels`), Pillow's bomb guard firing while decoding, warnings as errors (`decompression_bomb`), any decoder error of a full `load()` (`undecodable`). The upload request already ran `validate_upload` (magic bytes, pixel limit, `verify()`, metadata stripping); the worker adds the full decode. The original is not rewritten; customers only get the re-encoded preview and thumbnail (or the original with `use_original_as_preview`).
- **Videos** (`process_video`, before the thumbnail): the first 16 bytes against the declared type (ISO BMFF box `ftyp`/`moov`/`mdat`/`wide`/`free`/`skip`/`pnot` at offset 4 for MP4/MOV/M4V, EBML magic for WebM: `type_mismatch`), the `Input #0, <demuxer>` line of the `ffmpeg -i` call (only `mov,mp4,m4a,3gp,3g2,mj2` and `matroska,webm`, else `format_not_allowed`; ffmpeg runs with `-format_whitelist` of these names, so another format gets no such line) and a `Stream #0:n: Video:` line that is not `(attached pic)`, i.e. not the cover art of an audio file (`no_video_stream`). An ffmpeg killed by a signal (negative return code) is a checker error, not a verdict. The job checks the staging object it downloaded and then uploads exactly that local file to `originals/` (and deletes the staging object after the commit); a rejected one is uploaded to `quarantine/` instead. Every ffmpeg call has `-protocol_whitelist file -format_whitelist …` before `-i`.
- **Rejected:** `quarantine_image` copies the original to the `quarantine/` variant (`quarantine_video` uploads the checked local file there), commit `scan_status=rejected`, `scan_reason`, `processing_status=failed`, an `upload_rejected` audit entry (related object = image/video uuid) and an `upload_rejected` notification for the owner (related object = library uuid), then delete original (and the video staging object), preview and thumbnail (a failed delete is only logged). The job succeeds: a verdict is final. Rejected files are never listed for customers, not counted by finish, not used for covers or watermark runs; the photographer sees a rejected tile with the translated reason (`media.rejected.<reason>`, no URLs) and can delete it; `/admin/workers` lists the 100 newest under **Rejected uploads**; `purge-deleted-accounts` deletes the quarantine copy (it always tries the `quarantine/` key, and `uploads/` for videos). The GDPR export includes the quarantine copy as `<library>/quarantine/<name>` and the staging object of a video still `pending` as its original.
- **Downloads:** only `clean` files. A photo is not shown to customers at all until it has been checked and processed (`clean` and `ready` are set in the same commit); a pending video is listed as processing without URLs. The ZIP leaves pending files out (404 `Library has no media` if nothing is left), and the public media list has `download_url: null` until the file is `clean`. The 409 `File is still being checked` of the single downloads is defence in depth: with the rules above a pending file gets the 404 of a file that is not ready.
- **Checker errors** (S3, ffmpeg timeout, `MemoryError`) are not verdicts: they propagate and the job is retried by `PHOTO_RETRY`/`VIDEO_RETRY`. After the last run the file is `processing_status=failed` but stays `pending` (download blocked, never `rejected`); an admin Retry on `/admin/workers` checks it again. There is no setting for this: the owner fixed the behaviour. There is no periodic re-check.
- **Options not chosen** (figures from the issue, unverified): ClamAV `clamd` (signatures, about 1 GB RAM on a shared 8 GB node, catches classic malware, rare in photos), cloud moderation APIs (photos leave our infrastructure: DPA + privacy policy), self-hosted NSFW classifiers (RAM/CPU, false positives), hash lists such as PhotoDNA (restricted to approved organisations), Cloudflare's CSAM tool (does not see presigned S3 URLs).

### Mail languages

The user-facing mails (registration, activation, gallery finished, account cancellation, AGB change) are sent in the recipient's language, subject included. German is the default; the admin and support mails to the operator (`send_admin_new_account_email`, `send_new_support_ticket_email`) stay German.

- **Resolution order:** `User.language` → the UI language of a resend-activation request (`language` in the body, validated against `SUPPORTED_LANGUAGES`, only a fallback for an account without a stored language) → `de`. `NULL`, an unknown value or a non-string means `de` (`normalize_lang`).
- **Catalogue:** `services/mail_texts.py` holds data only. `MAILS[lang][mail][field]` are `str.format` templates (`subject`, `heading`, `body`, optionally `button`, `body_after` and mail specific fields), `FORMATS[lang]` holds the date pattern, month names and thousands separator. `services/mail.py` keeps the layout (`_html`, `_btn`) and renders from it. Helpers: `text`, `format_date`, `format_int`, `plural` (`<base>_one` for 1, else `<base>_other`; a language with more plural forms needs code in `plural()`).
- **Job arguments:** the language travels as a plain `lang` (`"de"`/`"en"`) argument, never anything else personal; the AGB job also carries `effective_date` (ISO date). Every new task parameter needs a default so jobs queued by an older version still run (and send German). The activation job holds only `user_id` (+ `lang` for the resend fallback).
- **Add a mail:** add the entry under *every* language in `MAILS`; write a `send_*` taking `lang` that renders it; write a `notify_*` that passes `lang=normalize_lang(...)`; add the worker task with `lang="de"` as default; call `notify_*` with the recipient's `user.language`.
- **Add a language (e.g. `fr`):** add `FORMATS["fr"]` and `MAILS["fr"]` (copy `en`) and extend `SUPPORTED_LANGUAGES` in `blueprints/api/auth.py`. `tests/test_mail_texts.py` fails when a language lacks a mail or field, has an empty text, uses other placeholders than German or differs from `SUPPORTED_LANGUAGES`.

### Library covers

`services/covers.py` builds the small cover shown on the photographer's library list. The `generate_library_cover(library_id)` job (queue `photo`) reads only `previews/` objects (watermarked, never originals) of the newest non-deleted images (`created_at DESC, id DESC`): 4 or more usable previews give a 640×400 JPEG as 2×2 grid (centre-cropped cells), 1–3 give the newest one full size. Only `ready` photos are candidates. Each preview is shrunk to 640×400 while it is decoded, so the cover job stays small. A missing or undecodable preview is skipped; a library without any image gets `cover_key = NULL` (the SPA shows the icon placeholder) and the old object is deleted, while a library whose candidates are all unusable keeps its current cover (warning logged). Each run writes a fresh key `covers/cover-<8 hex>.jpg`, commits `libraries.cover_key`, then deletes the previous object, so a cached URL never shows a half-written file. `cover_url` (presigned) is returned by `GET /api/v1/libraries` and `GET /api/v1/public/libraries/<uuid>`; the key itself is never exposed.

The job is enqueued by `enqueue_library_cover()` (best effort, never fails the caller, call it after the commit) at the end of every successful `process_photo` job (so the cover is built after the previews exist; the upload routes no longer queue it), and after an image delete. `lock` and `queueing_lock` are `library-cover-<id>` and `schedule_in` is 30 s, so a burst of changes gives one job. Retries and the `/admin/workers` error line work like the video job (3 runs, `COVER_MAX_RUNS`); the admin target is the library id. `flask purge-deleted-accounts` deletes the cover object.

### Metrics

Prometheus metrics (`services/metrics.py`, `prometheus_client`) are served on `METRICS_PORT` (9090), never on 8080: the Flask app has no `/metrics` route. The backend runs Gunicorn with `-c /app/gunicorn_conf.py`; its `when_ready` hook serves the counters of all workers, summed from `PROMETHEUS_MULTIPROC_DIR`, from the master, `child_exit` marks a dead worker. Only Counters are used in the request path (Info and Enum do not work in multiprocess mode). Every worker pod serves its own registry (`entrypoint.py worker`). The chart exposes the port as `metrics` on the backend Service and on the headless `<release>-workers-metrics` Service (selects the pod label `lumios.at/metrics: worker`).

- `lumios_logins_total{result=success|failure|locked}`: password and Google logins (API and template routes); `locked` = refused while the client IP is blocked. `lumios_login_lockouts_total`: IPs that reached `FAILED_LOGIN_MAX_ATTEMPTS`
- `lumios_uploads_total{kind=image|video,source=photographer|customer}` and `lumios_upload_bytes_total{kind,source}`: stored image uploads, finalized video uploads (video bytes are the size declared at init; a concurrent second finalize is not counted)
- `lumios_share_link_views_total`: first page of `GET /api/v1/public/libraries/<uuid>`
- `lumios_job_failures_total{queue,task}` (every worker pod): job runs that raised (not stalled recoveries)
- `worker-default` pod only, read from the database at most every 15 s (`QueueCollector`, `services/workers.py::queue_metrics`): `lumios_jobs{queue,state}`, `lumios_job_oldest_queued_age_seconds{queue}` (0 when nothing waits), `lumios_worker_pods_alive{queue}`

No label carries personal data (IP, email, library uuid, user id). Add a counter in `services/metrics.py` with a never-raising `record_*` helper and call it once the action succeeded (after the commit where the action writes to the database). Every known label combination starts at 0 (`init_series()` at import for logins and uploads; each worker pod creates its queue's `lumios_job_failures_total` series via `worker.init_failure_metrics`, list in `FAILURE_COUNTED_TASKS`), so `increase()` alerts see the first event after a restart: add the labels of a new counter there.

### Backups on the admin pages

`services/backups.py` lists the off-site backup buckets (GCS, S3 API, read-only keys, 3 s / 5 s timeouts) and the result is cached in Redis for `BACKUP_CACHE_TTL` (failures only for 60 s; the two listings run concurrently and a listing stops after 20 s as `unavailable`). `/admin/system` has a **Backups** section: per target (database, photos & videos) last backup time, age, status (`on time` / `overdue` after `BACKUP_OVERDUE_SECONDS` or when nothing is found / `unavailable` with the reason / `not configured`) and total size, plus the 30 newest `lumios-postgres-<TS>.tar` archives with size. The photo backup shows total size (current + `deleted/`) and file count; its last-backup time is the newest `.last_sync/<UTC timestamp>` marker key (one new key per run, no overwrite right needed) written by `backup/backup-photos.sh` (fallback: newest object). `/` shows one line per backup under Scheduled Jobs. A backup problem turns the System verdict to `warning`. Never give the backend write keys for these buckets.

---

## Frontend Translations (i18n)

The SPA is available in German (default) and English with `i18next` + `react-i18next`; the `/admin` Jinja pages stay English. Messages live in `frontend/src/i18n/locales/{de,en}.json` (nested keys, e.g. `libraries.title`).

- **Default:** first visit is always German, `navigator.language` is ignored. The choice is stored in `localStorage` (`lumios_locale`).
- **Account language:** `user.language` is NULL until a language is chosen. When set, it wins over the browser, but only at login and on page load (the first `authApi.me()`); a language switched after that stays until the next one. When NULL, the local choice stays and is saved on login (`authApi.meAfterLogin()`) only if it was picked with a switcher in this tab (`lumios_locale_chosen` in sessionStorage, cleared on logout), never a value an earlier visitor left in localStorage; a failed save is retried once by the next `me()`, which waits at most 2 s for a save in flight; registration sends a language only if one was chosen in this browser. `LanguageSwitcher` saves to the account (`PATCH /api/v1/auth/me`) only with `saveToAccount`, which only the photographer's own area sets (AppBar, account page). Public galleries and the auth pages change the local language only: they have no influence on a registered user.
- **Add a string:** use `const { t } = useTranslation()` and `t("section.key")`, add the key to **both** `en.json` and `de.json` (plural keys as `key_one` / `key_other`, pass `count`; markup via `<Trans i18nKey=… components={{ strong: <strong /> }} />`). Dates and sizes: `formatDate`, `formatDateTime`, `formatBytes`, `formatTimeAgo` from `i18n/index.ts` (never `toLocaleDateString(undefined, …)`).
- **Backend errors:** the API keeps returning English strings. Map new ones in `frontend/src/api/errors.ts` (`EXACT` table → `errors.*` key) and show them with `getApiErrorMessage(err, t)`; unknown messages are shown as sent. An error kept in component state stays untranslated (`DisplayError`, shown with `displayErrorMessage`), so a language switch on the page updates it.
- **Checks (`npm test`):** `tests/i18n.test.ts` fails when `de.json` and `en.json` differ in keys, a value is empty, a `t("…")` key used in `src/` is missing, or a component has a hard-coded text / `title` / `placeholder` / `aria-label` / `alt`. In `npm run dev` a key missing in German shows the English text prefixed with `[EN] `.
- **Add a language (e.g. `fr`):** copy `en.json` to `locales/fr.json` and translate it; register it in `i18n/index.ts` (import, `resources`, `SUPPORTED_LOCALES`); allow it in `SUPPORTED_LANGUAGES` in `blueprints/api/auth.py` (and the `user.language` length if needed; `tests/i18n.test.ts` fails when the two lists differ); add `language.fr` to all locale files.
- German wording: Library → *Galerie*, photo → *Foto*, watermark → *Wasserzeichen*, selection → *Auswahl*, share link → *Freigabe-Link*, formal address (*Sie*). Transactional mails follow the user's language too, see *Mail languages*.

---

## Share Link Mechanism

```
URL: https://app.lumios.at/library/<uuid>
- No authentication required
- Backend validates UUID exists, library is not deleted or private and the owner account is active and not deleted (`_get_public_library` in `blueprints/api/public.py`, used by every public library route; otherwise the same 404 as an unknown UUID)
- Writes audit_log entry on access
- Returns image metadata list (preview URLs and thumb URLs only — never original)
```

**Gallery password** (optional, 6–128 characters, trimmed; set/removed with `PATCH /api/v1/libraries/<id>` `{password}`): every public library route except `unlock` goes through `_open_public_library` and answers 401 `{code: "gallery_password_required"}` without a valid access cookie, before it reads or writes anything (no view, no notification, no page cache). `POST .../unlock` checks the password and sets the `gallery_access` cookie (`services/gallery_access.py`: signed, `HttpOnly`, `SameSite=Lax`, path = the gallery's API prefix, browser session, at most 7 days; bound to the password hash, so a change locks everyone out — never rehash it on verify). `FAILED_LOGIN_MAX_ATTEMPTS` wrong passwords per gallery and client IP block that pair for `FAILED_LOGIN_BLOCK_MINUTES` (`login_protection` scope `gallery:<uuid>`, not counted in the login lockout metric). A new route under `/public/libraries/<uuid>` needs the check and an entry in `tests/test_gallery_password.py`.

---

## API Endpoints

```
GET  /health                                        # DB ping, returns {status, database, git_hash}
GET  /health/ready                                  # Readiness: DB + Redis + schema at/past the code's head; 503 {status: schema_not_ready} (no revision ids)
GET  /version                                       # Public build identity {commit, version, built_at}

# Auth (template-based, session)
GET  /login                                         # Login page
POST /login                                         # Session login
GET  /auth/google                                   # Redirect to Google OAuth
GET  /auth/callback                                 # OAuth callback, sets session
POST /logout                                        # Clear session

# API Auth (/api/v1/auth, JWT)
GET  /api/v1/auth/me                                # Current user info (incl. `language`)
PATCH /api/v1/auth/me                               # Update own preferences {language: 'de' | 'en'}; returns the same resource as GET
POST /api/v1/auth/login                             # JWT login (email/password)
POST /api/v1/auth/google/verify                     # Verify Google ID token
POST /api/v1/auth/google/callback                   # GIS redirect callback (form POST); requires the g_csrf_token cookie + form field pair (double submit)
POST /api/v1/auth/exchange                          # Exchange session for JWT
POST /api/v1/auth/register                          # Register new account
POST /api/v1/auth/google/register                   # Register via Google
POST /api/v1/auth/activate                          # Activate account with token
POST /api/v1/auth/change_password                   # Change password (audit password_changed); returns a fresh {token}, older tokens are revoked
POST /api/v1/auth/resend-activation                 # Resend activation email by {email} (always 200 for a well-formed address, no enumeration; a `resend_activation` job does the lookup; limited per client IP and per address, one waiting job per address) or legacy {token}
DELETE /api/v1/auth/account                         # Delete own account (soft-delete)

# Libraries (/api/v1/libraries, JWT, photographer role)
GET  /api/v1/libraries                              # List photographer's libraries
POST /api/v1/libraries                              # Create library {name}
GET  /api/v1/libraries/uuid/<uuid>                  # Library detail by UUID
PATCH /api/v1/libraries/<id>                        # Update library settings
DELETE /api/v1/libraries/<id>                        # Soft-delete library
POST /api/v1/libraries/<id>/watermark               # Upload custom watermark
DELETE /api/v1/libraries/<id>/watermark              # Remove watermark
GET  /api/v1/libraries/<id>/watermark/preview        # Preview watermark on sample image
POST /api/v1/libraries/<id>/watermark/apply          # Start a background watermark run: 202 {watermark_run}; 409 while one is active

# Images (/api/v1/libraries/<id>/images, JWT, photographer role)
GET  /api/v1/libraries/<id>/images                  # List images in library
POST /api/v1/libraries/<id>/images                  # Upload image (multipart)
GET  /api/v1/libraries/<id>/images/<image_id>        # One photo with processing_status (URLs only when ready)
DELETE /api/v1/libraries/<id>/images/<image_id>      # Delete image

# Videos (/api/v1/libraries/<id>/videos, JWT, photographer role, VIDEO_UPLOADS_ENABLED)
POST /api/v1/libraries/<id>/videos/init                      # Create video row + presigned PUT URL
POST /api/v1/libraries/<id>/videos/<video_uuid>/finalize     # Confirm upload, start processing
GET  /api/v1/libraries/<id>/videos/<video_uuid>              # Video metadata / processing status
DELETE /api/v1/libraries/<id>/videos/<video_id>              # Delete video

# Public (/api/v1/public, no auth)
POST /api/v1/public/libraries/<uuid>/unlock         # Gallery password -> access cookie (403 wrong, 429 after too many)
GET  /api/v1/public/libraries/<uuid>                # Get library + image metadata (share link)
PATCH /api/v1/public/libraries/<uuid>/images/<image_uuid>/state  # Set customer state (liked/none)
PATCH /api/v1/public/libraries/<uuid>/videos/<video_uuid>/state  # Set customer state (liked/none)
POST /api/v1/public/libraries/<uuid>/finish          # Mark selection complete
GET  /api/v1/public/libraries/<uuid>/images/<id>/download  # Download original (if enabled; 409 while the upload check is pending)
GET  /api/v1/public/libraries/<uuid>/download        # Stream all images and videos as ZIP (if enabled; only files that passed the upload check); one `library_downloaded` audit row per ZIP
POST /api/v1/public/libraries/<uuid>/images          # Customer image upload (if public_upload_enabled)
POST /api/v1/public/libraries/<uuid>/videos/init     # Customer video upload: presigned PUT URL
POST /api/v1/public/libraries/<uuid>/videos/<video_uuid>/finalize  # Customer video upload: finalize
GET  /api/v1/public/libraries/<uuid>/videos/<video_uuid>           # Video metadata / status
GET  /api/v1/public/libraries/<uuid>/videos/<video_uuid>/download  # Download video original (if enabled; 409 while the upload check is pending)
GET  /api/v1/public/registration_status              # Check if registration is open
POST /api/v1/public/waitlist                         # Join waitlist
POST /api/v1/public/client-errors                    # Report frontend errors

# Notifications (/api/v1/notifications, JWT)
GET  /api/v1/notifications                          # List notifications (paginated)
PATCH /api/v1/notifications/<id>/seen               # Mark notification as seen

# Support (/api/v1/support, JWT)
GET  /api/v1/support/tickets                        # List user's tickets
POST /api/v1/support/tickets                        # Create support ticket
GET  /api/v1/support/tickets/<id>                   # Get ticket with comments

# Feedback (/api/v1/feedback, JWT)
POST /api/v1/feedback                               # Submit feedback (rating + body)

# Admin (admin role required, Jinja2-rendered)
GET  /                                              # Admin index / dashboard
GET  /admin/users
GET/POST /admin/user_create
GET/POST /admin/user_edit/<id>
GET/POST /change_password
GET/POST /admin/set_password/<id>
POST /admin/user_delete/<id>
POST /admin/user_activate/<id>                      # Activate a pending user (clears token, audit user_activated)
POST /admin/user_resend_activation/<id>             # Fresh 72 h token + mail for a pending user (audit activation_token_resent)
POST /admin/user_gdpr_export/<user_id>              # Queues a `gdpr_export` job (ZIPs streamed to `gdpr-exports/<id>/<ts>-partNN.zip`); the job writes the `gdpr_export` audit row after the upload
GET  /admin/support
GET  /admin/support/<ticket_id>
POST /admin/support/<ticket_id>/comment
POST /admin/support/<ticket_id>/close
GET  /admin/feedback
POST /admin/feedback/<feedback_id>/note
GET/POST /admin/notify_agb
GET  /admin/system                                  # Build info, dependency checks, job recency, Backups section
GET  /admin/workers                                 # Queue counts, worker pods, running + failed + finished jobs (?pipeline=, ?task= filter the finished list), rejected uploads
POST /admin/workers/jobs/<id>/retry                 # Queue a failed job again (audit worker_job_retried)
POST /admin/workers/jobs/<id>/discard               # Delete a failed job (audit worker_job_discarded)
GET  /admin/auditlogs
```

---

## Testing Conventions

Tests run against a real PostgreSQL (same major version as production), never SQLite, whose data directory is on tmpfs with `fsync`, `synchronous_commit` and `full_page_writes` off. Start it with `./scripts/test-db.sh start` (CI uses a `postgres` service container). Each checkout gets its own database so parallel runs in different worktrees never collide: `POSTGRES_DB` defaults to `lumios_test` for a checkout directory called `lumios`, else `lumios_test_<worktree dir name>` (lowercased, other characters become `_`, e.g. `lumios_test_561`). An explicit `POSTGRES_DB` wins; it must end in `_test` or start with `lumios_test_`, because the suite drops the whole public schema. The `app` fixture creates that database if missing (it tries `127.0.0.1` before `localhost`, since `localhost` may resolve to `::1`), rebuilds the schema by running the Alembic migrations once per session, and fails with startup instructions if PostgreSQL is unreachable. `./scripts/test-db.sh cleanup [-y]` (run it inside any worktree) lists every `lumios_test_*` database that does not match a worktree of this repository, asks for confirmation (skipped with `-y`) and drops them; `lumios_test` is kept. Databases of other clones of the repository and explicit `POSTGRES_DB=lumios_test_<x>` overrides look orphaned too, so check the list. `TEST_DB_CLEANUP_PREFIX` narrows the script to a longer `lumios_test_…` prefix (the tests use a unique one, so a test run never drops a database it did not create). `clean_db` deletes all rows after each test. `tests/test_migrations.py` fails when the migrations and the models disagree (including enum values). Follow `tests/conftest.py` exactly:

```python
# Always set env vars before any app import
os.environ.setdefault("POSTGRES_HOST", "localhost")
os.environ.setdefault("POSTGRES_PORT", "5432")
os.environ.setdefault("POSTGRES_USER", "lumios")
os.environ.setdefault("POSTGRES_PASSWORD", "test_password")
os.environ.setdefault("POSTGRES_DB", "lumios_test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-chars-long!")
os.environ.setdefault("JWT_SECRET", "test-jwt-secret-key-at-least-32-chars-long!")
os.environ.setdefault("DEBUG", "true")  # disables Talisman HTTPS enforcement

# Use minimal Argon2 params — hashing is slow otherwise
os.environ.setdefault("PASSWORD_HASHER_TIME_COST", "1")
os.environ.setdefault("PASSWORD_HASHER_MEMORY_COST", "8")
os.environ.setdefault("PASSWORD_HASHER_PARALLELISM", "1")

# The database URI comes from config.py (POSTGRES_* above); no override needed
test_config = {
    "TESTING": True,
    "WTF_CSRF_ENABLED": False,
    "RATELIMIT_ENABLED": False,
    "SESSION_TYPE": "cachelib",
    "SESSION_CACHELIB": FileSystemCache("/tmp/flask_test_sessions", threshold=500, mode=0o600),
}
```

### Test files
```
tests/
├── conftest.py               # Fixtures: app, client, admin_user, regular_user, inactive_user
├── test_admin.py
├── test_api_auth.py
├── test_api_images.py        # also the merged photo + video media list
├── test_api_libraries.py
├── test_api_public.py        # also the public video routes and the ZIP download with videos
├── test_api_videos.py        # photographer video routes: gate, auth, scoping, init/finalize/get/delete, quotas
├── test_api_watermark.py
├── test_auth.py
├── test_auth_google.py
├── test_client_ip.py         # get_client_ip at the limiter, audit log and gallery view dedupe
├── test_commands.py
├── test_covers.py            # services/covers.py: layout, previews only, empty/deleted, failures, cover_url
├── test_photos.py            # services/images.py photo pipeline: process_photo, idempotency, logo, watermark runs and fan-out
├── test_entrypoint.py
├── test_feedback.py
├── test_gallery_password.py  # gallery password: 401 on every public library route, unlock, cookie, attempts
├── test_gdpr_export.py       # services/gdpr_export.py: archive content, skipped objects, audit log, enqueue, bounded memory
├── test_health.py
├── test_login_protection.py
├── test_mail.py
├── test_mail_texts.py        # mail catalogue parity (every mail/field in every language, same placeholders)
├── test_metrics.py           # counters at their call sites, QueueCollector, gunicorn_conf hooks, no /metrics on 8080
├── test_migrations.py
├── test_models.py
├── test_procrastinate_schema.py
├── test_quota.py
├── test_redis_client.py
├── test_scan.py              # services/scan.py: photo/video checks, quarantine, the check in process_photo/process_video
├── test_security.py
├── test_sentry.py
├── test_storage.py
├── test_test_db.py           # test database helpers in conftest.py and scripts/test-db.sh cleanup
├── test_support.py
├── test_tracing.py
├── test_videos.py            # services/videos.py: validation, init, finalize, process_video, ffmpeg parsing, steps
├── test_worker.py            # queue round trip: enqueue, run, retry, dead letter, health; photo + watermark-run jobs
└── test_zip_stream.py
```

**Video coverage:** the photographer and public video routes (`test_api_videos.py`, `test_api_public.py`), `services/videos.py` (`test_videos.py`) and `services/zip_stream.py` are covered with storage, ffmpeg and Redis mocked. The queue round trip of `process_video` is in `test_worker.py`. Nothing runs a real ffmpeg binary on a real video file.

Every new blueprint needs a corresponding `tests/test_<blueprint>.py`. Test happy path, auth enforcement, role enforcement, and input validation for every route.

---

## Git & CI/CD

### Branching
Trunk-based: `main` is the only long-lived branch. `dev` is retired; never branch from it.

```
feature/xyz  →  PR to main  →  merge to main (deploys staging)  →  merge release-please PR (deploys production)
```

Some workflow triggers below still list `dev` (and `release/**`); those entries are leftovers, nothing is merged to `dev` any more.

### GitHub Actions workflows

Container images live in **GHCR** (`ghcr.io/niecke/lumios/{backend,frontend,landingpage}`) and are pushed with `GITHUB_TOKEN`. Workflows never deploy directly: Flux on the Talos cluster pulls the new tags for production and staging (see `deploy/README.md`).

| Workflow | Trigger | Actions |
|---|---|---|
| `commitlint.yml` | PR to `main`/`dev`/`release/**` | PR title must be a conventional commit |
| `ci.yml` | PR to `main`/`dev`/`release/**` | detect code changes → backend tests → build multi-arch (`linux/amd64,linux/arm64`) images, push as `ci-<head_sha40>` |
| `backend-tests.yml` | Push/PR to `backend/`, called by `ci.yml` | pytest |
| `e2e-tests.yml` | PR to `main`/`dev` | docker compose integration tests |
| `promote.yml` | Push to `main`/`release/**` | retag the tested `ci-<sha40>` digests to `sha-<main_sha7>` (no rebuild); update `deploy/flux/staging/helmrelease.yaml` if it exists |
| `release-please.yml` | Push to `main`/`release/**` | keep a release PR open (version bumps + `CHANGELOG.md`); merging it tags `vX.Y.Z` and creates the GitHub Release |
| `release.yml` | Tag `vX.Y.Z` | retag images `vX.Y.Z` + `stable`/`X.Y`/`X` by digest, publish Helm chart to `oci://ghcr.io/niecke/lumios/charts` (if `charts/lumios` exists), cosign-sign, Syft SBOM attestations, digests table in release notes |

Image tagging: PR → `ci-<head_sha40>`, merge to `main` → `sha-<main_sha7>`, release → `vX.Y.Z` (+ floating tags).

### Conventional Commits and releases

PRs are squash-merged, so the **PR title** is the commit release-please reads (`feat:` → minor, `fix:` → patch, `feat!:` → major; `chore`, `docs`, `ci`, … → no release). Never bump versions or edit `CHANGELOG.md` by hand: release-please owns `.release-please-manifest.json`, `backend/pyproject.toml`, `backend/uv.lock` and `charts/lumios/Chart.yaml`.

Optional secrets: `RELEASE_PLEASE_TOKEN` (PAT; without it the release PR and tag do not trigger further workflows) and `DEPLOY_KEY` (deploy key used by `promote.yml`/`release.yml` to push deploy commits to a protected `main`). Both live as secrets of the GitHub Environment `release`, not as repository secrets; the environment admits only `main` and `v*` tags, so a run from another branch cannot read them. The `release-please`, `promote` and `release` jobs set `environment: release`. Setup: `deploy/README.md`.

### Keep FEATURES.md in sync

A PR that adds, changes or removes something a photographer, customer or admin can see or do updates `FEATURES.md` in the same PR. Internal changes do not.

### Git Hash
The short git hash is injected at build time and available everywhere:
```dockerfile
ARG GIT_SHA=unknown
ENV GIT_HASH=$GIT_SHA
```
```python
# In create_app() — available in all Jinja2 templates as {{ GIT_HASH }}
@app.context_processor
def inject_config():
    return dict(MIN_PASSWORD_LENGTH=MIN_PASSWORD_LENGTH, GIT_HASH=GIT_HASH)
```

---

## Infrastructure

Production and staging run on the Talos cluster: production is public through `traefik-public`, the staging is private (VPN only, no Basic Auth). Both use Hetzner object storage. The cluster, volumes and DNS are managed in the separate `Niecke/infrastructure` repository; this repo holds no Terraform. Deployment is Flux GitOps with the Helm chart in `charts/lumios/`, see `deploy/README.md`.

Every pod of the chart runs as the ServiceAccount `<fullname>` (the `pre-upgrade` migrate hook as its own hook account `<fullname>-migrate`) with `automountServiceAccountToken: false`, so no pod gets a Kubernetes API token; the chart has no Role or RoleBinding. CI `helm-lint` fails on a pod template without both.

---

## Cloudflare and Ingress Setup

```
lumios.at                 → landingpage Service
app.lumios.at             → frontend Service (/api/ → backend Service via the frontend nginx, which passes X-Forwarded-For on unchanged)
api.lumios.at             → backend Service
(staging: lumios-staging, lumios-app-staging, lumios-api-staging on .niecke-it.de)
lumios.niecke-it.de, lumios-app.niecke-it.de, lumios-api.niecke-it.de, www.lumios.at
                          → permanent redirect to the same path on the new host
```

- The redirects come from `ingress.redirects` (old host → new host, set in `deploy/flux/prod/helmrelease.yaml`, rendered on Talos through `deploy/flux/prod-talos/`): per entry one Ingress with its own certificate and a Traefik `redirectRegex` Middleware (`permanent: true`) that keeps path and query
- Production's Ingresses (redirects included) also carry `ingress.extraMiddlewares`: the detect-only CrowdSec AppSec middleware from `traefik-public` (`deploy/flux/prod-talos/helmrelease-patch.yaml`), appended after the chart's own; staging and the defaults set none
- DNS records point at the Talos load balancers; Cloudflare may proxy them
- Traefik (running in the Talos cluster) is the ingress controller, one Ingress per host plus Traefik Middlewares (`charts/lumios/templates/ingress.yaml`)
- cert-manager issues one Let's Encrypt certificate per host (ClusterIssuer `letsencrypt`)
- Thumbnails and previews cached at Cloudflare edge (Cache-Control: public, max-age=31536000)
- API responses: Cache-Control: no-store; the SPA's `index.html`: `no-cache` (always revalidated)
- SPA bundles under `/assets/` (Vite, content-hashed): `public, max-age=31536000, immutable`; a missing chunk is a 404 with `no-store`, never the SPA fallback (`frontend/nginx.conf.template`)

---

## GDPR Notes (Austria / Germany)

- Application data (database, object storage) lives on Hetzner in the EU
- Audit logs contain IP address → personal data → purge after 90 days
- Customer sessions are anonymous — no name or email collected
- Photographer right-to-erasure: soft-delete → hard-delete after 30 days
- AGB (Terms of Service) acceptance tracked per user (`agb_accepted_at`, `agb_version`)
- DPAs required with the processors in use: Hetzner, Cloudflare, Brevo, Sentry, and Google Cloud for the off-site backups (#411). All are listed in `landingpage/src/datenschutz.html` and `avv.html`; keep them in step when a processor changes
- Privacy policy + Impressum pages required before go-live

---

## What NOT to do

- Do not add Celery or a second queue system — background jobs run on the Procrastinate workers; photo thumbnails, previews and watermark runs run on the `photo` worker, never in the request
- Do not use Cloud SQL or Memorystore — Postgres and Redis run in the Talos cluster
- Do not add a cloud load balancer — Traefik is the ingress, cert-manager handles certificates, Cloudflare may proxy in front
- Do not serve original photos to customers — only preview and thumbnail URLs
- Do not store secrets in code or Docker images — inject them through env vars from Kubernetes Secrets (`lumios-values`, see `deploy/README.md`)
- Do not use any password hashing other than Argon2id (used for `auth_string` on `local` accounts)
- Do not add separate `password` or `google_sub` columns — all credentials go in `auth_string`; `account_type` tells you how to interpret it
- Do not skip CSRF protection on template state-changing routes (API routes are JWT-authenticated and CSRF-exempt)
- Do not store personal data beyond what is listed in the schema
- Do not write alembic migrations. These should always be generated by alembic itself (the Procrastinate revisions are generated empty with `flask db revision` and then call `ensure_schema`)
- Do not use .env or docker-compose.yml file content for security or performance reports/audits
