# LabBuddy Deployment & Operations Guide

## 1. Environment Configuration

Copy `.env.example` to `.env` and populate secrets outside version control:

- `GROQ_API_KEY`: Groq API key for AI explanation generation (optional; deterministic fallback runs if unset).
- `ENVIRONMENT`: `development` or `production`.
- `SECRET_KEY`: High-entropy random string in production (`python -c "import secrets; print(secrets.token_urlsafe(48))"`).
- `DATABASE_PATH`: Path to the SQLite database file (default: `data/labbuddy.db`).
- `MAX_UPLOAD_SIZE_MB`: Maximum allowed PDF upload size in megabytes (default: `20`).
- `SESSION_TTL_HOURS`: Bearer session expiration window in hours (default: `24`).
- `AUTH_RATE_LIMIT_MAX_ATTEMPTS` / `AUTH_RATE_LIMIT_WINDOW_SECONDS`: Sliding-window rate limit for `/api/v1/auth/login` and `/api/v1/auth/register`.
- `LOG_LEVEL`: `INFO`, `WARNING`, or `ERROR` (never log raw PDF text or tokens).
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

> Note: Keep `--workers 1` when using SQLite + in-memory auth rate limiting, or place behind a TLS-terminating reverse proxy (Nginx / Caddy).

## 4. SQLite Backup & Restoration

### Online Backup (Safe while running)

```bash
sqlite3 data/labbuddy.db ".backup 'backups/labbuddy_$(date +%Y%m%d_%H%M%S).db'"
```

### Restoration

1. Stop the running `uvicorn` process.
2. Restore the backup file:
   ```bash
   cp backups/labbuddy_YYYYMMDD_HHMMSS.db data/labbuddy.db
   ```
3. Start `uvicorn` and verify `GET /api/v1/health` returns `{"success": true, "data": {"status": "healthy", "database": "ok"}}`.

## 5. Pre-Deployment Checklist

- [ ] `.env` is excluded from git and contains a unique `SECRET_KEY`.
- [ ] `ENVIRONMENT=production` and `CORS_ORIGINS` is restricted to the deployed origin.
- [ ] `data/` directory is on persistent storage with regular `.backup` snapshots.
- [ ] `.venv/bin/pytest -v` passes with zero failures.
- [ ] `GET /api/v1/health` returns HTTP 200 without exposing secrets.
