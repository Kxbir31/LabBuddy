# LabBuddy Deployment & Operations Guide

## 1. Environment Configuration

Copy `.env.example` to `.env` and populate secrets outside version control:

- `ENVIRONMENT`: `development` or `production`.
- `SECRET_KEY`: **Required when `ENVIRONMENT=production`**. Must be explicitly set to a high-entropy random string of at least 32 characters (`python -c "import secrets; print(secrets.token_urlsafe(48))"`). Startup rejects missing, short, or placeholder values in production. In `development`/`test`, an ephemeral key is generated automatically if omitted.
- `DATABASE_PATH`: Path to the clinical SQLite database file (default: `data/labbuddy.db`). The ADK conversation database (`labbuddy_chat_sessions.db`) is placed automatically in the same parent directory (`<DATABASE_PATH parent>/labbuddy_chat_sessions.db`).
- `GROQ_API_KEY`: Groq API key for AI report explanations and the ADK conversational agent (`Ask LabBuddy`). If unset, report explanations fall back deterministically and conversational turns fail safely with `ChatAgentConfigurationError`.
- `MODEL_NAME` / `FALLBACK_MODEL_NAME`: Primary and fallback Groq LiteLLM model identifiers (see `.env.example`).
- `MAX_UPLOAD_SIZE_MB`: Maximum allowed PDF upload size in megabytes (default: `20`).
- `SESSION_TTL_HOURS`: Bearer session expiration window in hours (default: `24`).
- `AUTH_RATE_LIMIT_MAX_ATTEMPTS` / `AUTH_RATE_LIMIT_WINDOW_SECONDS`: Sliding-window rate limit for `/api/v1/auth/login` and `/api/v1/auth/register`.
- `LOG_LEVEL`: `INFO`, `WARNING`, or `ERROR` (never log raw PDF text, bearer tokens, or `SECRET_KEY`).
- `CORS_ORIGINS`: JSON array of allowed frontend origins.

## 2. Development Startup

```bash
.venv/bin/uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/` in your browser.

## 3. Production Startup

```bash
ENVIRONMENT=production LOG_LEVEL=INFO \
  .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

> Note: Keep `--workers 1` when using SQLite + process-local `AuthRateLimiter`, and place behind a TLS-terminating reverse proxy (Nginx / Caddy).

## 4. Health & Readiness Behavior

`GET /health` and `GET /api/v1/health` perform read-only checks on both databases without creating empty files as a side effect:

- **Clinical DB (`data/labbuddy.db`)**: Must exist, open cleanly in read-only mode, and contain the initialized clinical schema (`"ok"`).
- **Chat Session DB (`labbuddy_chat_sessions.db`)**:
  - Before the first chat session is created, its lazy absence (with a writable parent directory) reports `"uninitialized"` and keeps overall health `"healthy"` (HTTP `200`).
  - Once created by ADK `SqliteSessionService`, it must contain valid SQLite `sessions` and `events` tables (`"ok"`).
- If either database is missing unexpectedly, unreadable, or corrupt (`"unavailable"`), the health endpoint returns HTTP `503` with `status: "degraded"`.

## 5. Dual-SQLite Backup & Restoration (WAL-Safe)

Never copy live `.db` files directly with `cp` while the service is running; doing so ignores pending WAL/SHM journal state (`-wal`, `-shm`) and can produce corrupt backups. Always use SQLite's online `.backup` command or Python's `sqlite3.Connection.backup` API for **both** databases.

### Online Backup (Safe While Running)

```bash
mkdir -p backups
TS=$(date +%Y%m%d_%H%M%S)
sqlite3 data/labbuddy.db ".backup 'backups/labbuddy_${TS}.db'"
if [ -f data/labbuddy_chat_sessions.db ]; then
  sqlite3 data/labbuddy_chat_sessions.db ".backup 'backups/labbuddy_chat_sessions_${TS}.db'"
fi
```

### Restoration & Verification

1. Stop the running `uvicorn` process before replacing database files.
2. Remove stale sidecar WAL/SHM files cleanly and restore both backups using SQLite `.backup` (or `cp` only while `uvicorn` is stopped and after removing any leftover `-wal`/`-shm` files):
   ```bash
   rm -f data/labbuddy.db-wal data/labbuddy.db-shm \
         data/labbuddy_chat_sessions.db-wal data/labbuddy_chat_sessions.db-shm
   cp backups/labbuddy_YYYYMMDD_HHMMSS.db data/labbuddy.db
   if [ -f backups/labbuddy_chat_sessions_YYYYMMDD_HHMMSS.db ]; then
     cp backups/labbuddy_chat_sessions_YYYYMMDD_HHMMSS.db data/labbuddy_chat_sessions.db
   fi
   ```
3. Verify SQLite integrity and schema version before starting the server:
   ```bash
   sqlite3 data/labbuddy.db "PRAGMA integrity_check; PRAGMA user_version; PRAGMA foreign_key_check;"
   if [ -f data/labbuddy_chat_sessions.db ]; then
     sqlite3 data/labbuddy_chat_sessions.db "PRAGMA integrity_check; PRAGMA foreign_key_check;"
   fi
   ```
4. Start `uvicorn` and verify `GET /api/v1/health` returns HTTP `200` with `"status": "healthy"`, `"database": "ok"`, and `"chat_database"` equal to `"ok"` or `"uninitialized"`.

## 6. User-Data Deletion Behavior (`DELETE /api/v1/user/data`)

Authenticated users who confirm deletion (`confirm: true` and `confirmation_phrase: "DELETE MY DATA"`) trigger a two-step deletion sequence scoped strictly to `current_user.id`:

1. **Step 1 — Chat session DB**: Lists and deletes all ADK chat sessions (cascading `events`) for the user via `SqliteSessionService`. If this step fails, clinical data is left untouched and an error is returned for safe retry.
2. **Step 2 — Clinical DB**: Atomically deletes the user's `report_explanations`, `reports` (cascading `results`, `change_log`, `analysis_notes`, `result_review_events`), and `test_profiles`, and revokes other login sessions while keeping the caller's account and active session intact. Retrying after an interrupted Step 2 tolerates empty chat history cleanly.

## 7. Live Groq Smoke-Test Instructions

CI and offline test runs skip live Groq calls when `GROQ_API_KEY` is unset. Before releasing with a live API key, run:

```bash
GROQ_API_KEY="<your-key>" .venv/bin/pytest -v -rs \
  tests/test_adk_groq_integration.py \
  tests/test_day3c_chat_agent.py -k groq
```

## 8. Pre-Deployment Checklist

- [ ] `.env` is excluded from git and sets a unique `SECRET_KEY` (>= 32 random chars).
- [ ] `ENVIRONMENT=production` and `CORS_ORIGINS` is restricted to the deployed origin.
- [ ] `data/` is on persistent storage with scheduled `.backup` snapshots of both `labbuddy.db` and `labbuddy_chat_sessions.db`.
- [ ] `.venv/bin/pytest -rs` and `cd frontend && npm test -- --run && npm run build` pass.
- [ ] `GET /api/v1/health` returns HTTP `200` without exposing secrets.
