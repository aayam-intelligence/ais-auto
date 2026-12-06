# AIS AUTO

Standalone publishing workspace. The current delivery phase completes the platform-independent publishing foundation; YouTube OAuth/channel connection and live upload are intentionally deferred to the final phase.

## Included
- Responsive dashboard with Overview, Manual Publishing, Publishing Queue, Content Library, and Settings.
- FastAPI service with health/readiness checks and runtime status.
- Owner-token-protected upload, metadata, approval, scheduling, worker, and content deletion operations.
- Streaming upload to persistent storage with a 2 GB limit, extension allowlist, SHA-256 digest, and cleanup on failed writes.
- SQLAlchemy persistence for content and publishing jobs.
- Duplicate scheduling protection and approval gates.
- Background due-job scheduler that operates in dry-run mode only.
- Worker job states and failure/blocked reporting.
- GitHub Actions CI tests.

## Deliberately deferred
- YouTube OAuth, channel connection, credential refresh, and live uploads.
- External social platform integrations.
- AutoClip, Highlighter, audio/video analysis, and Google Drive ingestion.

## Safe defaults
- `PUBLISH_MODE=dry_run`
- `AUTO_PUBLISH_ENABLED=false`
- `YOUTUBE_PRIVACY_STATUS=private`
- No external publishing is performed by the current worker, even if an operator accidentally changes the mode to live.

## Railway configuration
Configure the following in the AIS AUTO service's Railway variables:
- `DATABASE_URL=sqlite:////data/ais_auto.db`
- `STORAGE_DIR=/data/media`
- `AIS_OWNER_TOKEN` — generate a strong random value and keep it private.
- `PUBLISH_MODE=dry_run`
- `AUTO_PUBLISH_ENABLED=false`
- `YOUTUBE_PRIVACY_STATUS=private`
- `SCHEDULER_TIMEZONE=Asia/Kolkata`

Attach a persistent Railway volume at `/data`. Never commit credentials or paste them into chat.

## API overview
- `GET /health` — database and storage readiness.
- `GET /api/status` — safe runtime capabilities and configuration state.
- `GET /api/jobs` — publishing queue summary.
- `GET /api/content` — owner-authenticated content inventory.
- `POST /api/content` — owner-authenticated video upload.
- `PUT /api/content/{id}/metadata` — save metadata; approval resets.
- `POST /api/content/{id}/approve` — explicit owner approval.
- `POST /api/content/{id}/schedule` — queue approved content.
- `DELETE /api/content/{id}` — delete source file and records when no job is active.
- `POST /api/worker/run` — owner-triggered dry-run worker.

Owner-protected requests use the `X-AIS-Owner-Token` header.

## Tests
Run `pip install -r requirements.txt pytest` then `pytest -q`. GitHub Actions runs the same test suite on pushes and pull requests to `main`.
