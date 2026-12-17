# LabBuddy — Day 5 Backend Readiness Assessment (Read-Only Architectural Audit)

**Date:** 2026-12-17  
**Mode:** Read-Only Architectural & Production Readiness Audit  
**Scope:** `app/`, `api/`, `database/`, `services/`, `memory/`, `agents/`, `config/`, `data/`, `tests/`, `docs/`, `requirements*.txt`

### Verification Legend
- **[Verified: Source]** — Confirmed directly by reading repository source/configuration files.
- **[Verified: Test Suite]** — Confirmed by executing `.venv/bin/pytest -rs` during this audit (`379 passed, 4 skipped in 8.76s`).
- **[Verified: DB Read-Only]** — Confirmed via read-only SQLite URI (`?mode=ro`) inspection of `data/labbuddy.db`.
- **[Reported: Prior Milestone]** — Reported in prior milestone documentation (`docs/adk_spike_findings.md`, Day 4 summary).
- **[Unverified: Missing Credentials]** — Could not be verified live because `GROQ_API_KEY` is not set in the runtime environment.

---

## 1. Executive Summary

LabBuddy's core domain architecture—deterministic SQLite storage (`schema_version = 3`), immutable raw observations enforced by SQLite triggers, registry-governed parameter resolution, Day 3A human review with append-only audit events, Day 3B deterministic longitudinal math, and dual-database user-data isolation—is **solidly engineered and independently validated by 379 passing offline tests**.

However, **LabBuddy is NOT yet ready for production deployment** until **6 P1 blockers** are resolved in Day 5:
1. **`config/settings.py` (`Settings`) crashes with `ValidationError` (`extra_forbidden`) when `.env` follows `.env.example`**, breaking PDF upload, explanations, and chat endpoints.
2. **Live Groq + Google ADK integration remains unverified** for the production chat agent (all 8 tools, multi-turn) and explanation workflow (`GROQ_API_KEY` unset in shell; all 4 live Groq tests skipped).
3. **Configured `FALLBACK_MODEL_NAME`, retries, 429 rate-limit handling, and `LiteLlm` timeouts are unimplemented** in `agents/longitudinal_chat_agent.py` and `agents/explanation_agent.py`.
4. **Ungrounded chat replies corrected by `safe_overrides` remain in ADK's `events` table** (`services/application/chat_service.py`), allowing `Runner` to feed unverified numbers back into the LLM prompt on subsequent turns.
5. **Structural persistence & code defects:** `ReportRepository` (`database/repository.py`) contains 3 triplicated/shadowed query methods, and `ReportAppService.upload_report` commits `save_report` outside the `rebuild_user_memory` transaction.
6. **Packaging defects:** `requirements-dev.txt` contains stray shell commands (lines 3–4), and `requirements.txt` omits explicit `fastapi`/`uvicorn` pins.

**Verdict:** **CONDITIONAL NO-GO for production; READY for Day 5 hardening and live Groq validation.**

---

## 2. Verified Current Backend Architecture

- **Application Factory & Lifecycle (`app/main.py:create_app`):** **[Verified: Source]**  
  Instantiates `AppSettings`, validates `SECRET_KEY` (production mode), initializes `ReportRepository(Path(settings.database_path))` (running `ensure_schema_and_migrate`), initializes ADK `SqliteSessionService` at `<db_parent>/labbuddy_chat_sessions.db`, attaches `AuthRateLimiter`, registers `RequestLoggingMiddleware`, `CORSMiddleware`, centralized exception handlers (`app/exceptions.py`), 7 API routers (`health`, `auth`, `reports`, `explanations`, `analytics`, `user`, `chat`), and serves `app/static/` with cache-busting SHA-256 query params. Lifespan shutdown awaits `chat_session_service.close()`.  
  *Note:* `app = create_app()` executes at module import time (`app/main.py:120`).
- **Dependency Injection (`app/dependencies.py`):** **[Verified: Source]**  
  Injects `AppSettings`, `Settings` (`get_ai_settings` -> `config/settings.py:get_settings()`), `app.state.repository`, `app.state.chat_session_service`, `AuthService`, `ReportAppService`, `ExplanationAppService`, `AnalyticsService`, and `LongitudinalChatService`. `get_current_user` enforces bearer token validation on all protected routes.
- **Dual-Database Split:** **[Verified: Source, DB Read-Only]**
  1. `data/labbuddy.db`: Users, bearer sessions (`user_sessions`), parameter registry (`parameter_registry`, `parameter_aliases`, `unit_conversions`, `legacy_parameter_mapping`), `reports`, `results`, `result_review_events`, `test_profiles`, `change_log`, `analysis_notes`, `report_explanations`.
  2. `data/labbuddy_chat_sessions.db`: Managed natively by Google ADK `SqliteSessionService` (`sessions`, `events`). Lazily created on first chat session creation; currently absent from `data/` (which is expected before first chat session creation).

---

## 3. Live Groq and ADK Integration Assessment

### Observed Implementation (`[Verified: Source]`)
- **LiteLLM + Groq Config (`config/settings.py:5-6`, `agents/longitudinal_chat_agent.py:72-87`, `agents/explanation_agent.py:80-92`):**  
  Primary model is `groq/openai/gpt-oss-20b`; `FALLBACK_MODEL_NAME` (`groq/openai/gpt-oss-120b`) is defined in `Settings` and `.env.example`, **but never referenced anywhere in `agents/` or `services/`**.
- **Root `LlmAgent` & 8 Conversational Tools (`agents/longitudinal_chat_agent.py`, `agents/longitudinal_tools.py`):**  
  `build_longitudinal_tools` binds all 8 deterministic read-only functions via closure to authenticated `user_id` (none accept `user_id` as an LLM argument):
  1. `search_parameters` -> `repository.search_parameters(..., active_only=False)`
  2. `get_parameter_history` -> `query_service.get_parameter_history`
  3. `get_latest_observations` -> `query_service.get_latest_observations`
  4. `compare_parameter_observations` -> `query_service.compare_parameter_observations`
  5. `get_user_snapshot` -> `query_service.get_user_snapshot`
  6. `get_parameter_profile` -> `query_service.get_parameter_profile`
  7. `get_parameter_transitions` -> `query_service.get_parameter_transitions`
  8. `get_latest_abnormal_parameters` -> `query_service.get_latest_abnormal_parameters`
- **Tool Argument Validation & Error Handling (`agents/longitudinal_tools.py:11-285`):**  
  `_parse_optional_date` enforces ISO `YYYY-MM-DD`; invalid dates/limits return structured `limitations` rather than crashing ADK tool execution. Every tool call appends to per-turn `tool_trace`.
- **Execution Limits & Timeouts:**  
  - `longitudinal_chat_agent.py:127`: Caps LLM calls per turn via `RunConfig(max_llm_calls=8)`.  
  - `chat_service.py:197-209`: Wraps `run_chat_turn` in `asyncio.wait_for(..., timeout=45.0)`, catching `ChatAgentConfigurationError`, `StaleSessionError` (409), `asyncio.TimeoutError` (422), and generic `Exception` (422).  
  - **Gap:** Neither `longitudinal_chat_agent.py:84` nor `explanation_agent.py:88` passes HTTP `timeout`, retry, or `429` rate-limit backoff parameters to `LiteLlm(...)`, and `explanation_agent.py:202` runs `asyncio.run(...)` with no timeout at all.

### Live Verification Status (`[Unverified: Missing Credentials]` / `[Reported: Prior Milestone]`)
- `docs/adk_spike_findings.md` reported live Groq success for the `spikes/adk_groq_spike.py` prototype (`groq/openai/gpt-oss-20b`), **not** the production 8-tool chat agent or `explanation_agent`.
- During this audit, `GROQ_API_KEY` was unset in the shell environment; **all 4 live Groq tests skipped** (`tests/test_adk_groq_integration.py` x3, `tests/test_day3c_chat_agent.py::test_live_groq_longitudinal_chat_optional` x1). Multi-turn tool calling, rate-limit handling, and explanation JSON schema adherence under live Groq inference remain **unverified**.

### Safe Live Verification Procedure (For Day 5)
Run from repo root against isolated `tmp_path` test databases with an explicit `GROQ_API_KEY`:
```bash
GROQ_API_KEY="<key>" .venv/bin/pytest -v -rs \
  tests/test_adk_groq_integration.py \
  tests/test_day3c_chat_agent.py -k groq
```
(Add dedicated live smoke tests for `explanation_agent` + multi-turn `LongitudinalChatService` before running.)

---

## 4. PDF Ingestion Pipeline Assessment

### Observed Pipeline (`[Verified: Source, Test Suite]`)
`UploadFile` (`report_service.py:71-192`) -> `ingest_report` (`services/ingestion.py`) -> `parse_report` (`services/report_parser.py`) -> `repository.save_report` -> `rebuild_user_memory`.

- **Digital vs. Scanned PDFs (`services/pdf_extractor.py:24-70`):** Checks `.pdf` extension, non-zero size, `max_pdf_size_mb`, `%PDF` magic bytes, extracts text via `pdfplumber`, and rejects `< 50` non-whitespace chars with `ScannedPdfError` (422). Corrupt/encrypted PDFs raise `UnreadablePdfError` (422).
- **Extraction & Parsing (`services/table_row_parser.py`, `services/text_line_parser.py`, `services/result_validator.py`):** Attempts table extraction first per page, falling back to `lines_to_candidates` if 0 table candidates exist. Maps parameters via `find_catalog_matches` (with unit disambiguation for ambiguous names), computes `value_canonical = round((number * factor) + offset_value, 10)` (`result_validator.py:90-94`), classifies against printed reference ranges, flags implausible values/disagreeing lab flags, and deduplicates per `test_id` within a report (`_deduplicate_group`).
- **Immutability & Status:** `prevent_immutable_result_updates` SQLite trigger (`database/schema.py:160-183`) blocks `UPDATE` on raw extracted columns (`original_name`, `value`, `value_text`, `unit`, `ref_*`, `status`, `lab_flag`, `source_*`). Reports with any `NEEDS_REVIEW`, `unparsed_rows`, or 0 results are marked `needs_review`.

### Gaps Identified
1. **Non-atomic upload + memory rebuild (`services/application/report_service.py:151-177`):** `save_report` commits first, then `rebuild_user_memory` runs in a second transaction. On failure, `except Exception` attempts `delete_report(report_id)` inside a bare `try/except Exception: pass`—if that cleanup fails, an orphan report remains without derived memory.
2. **Mixed page layout limitation (`services/report_parser.py:23-35`):** If a page has 1 table candidate plus borderless text lines outside the table, `lines_to_candidates` is skipped for that page (`if candidates: return candidates, unparsed`).
3. **Header-less tables (`table_row_parser.py:85-93`):** Without a detected header row, only 4-column tables use `DEFAULT_FOUR_COLUMN_MAP`; 5-column header-less tables (e.g., with Flag column) fall into `unparsed_rows` if `non_empty_count >= 3`.

---

## 5. Human Review Workflow Assessment (Day 3A)

### Verified Behavior (`[Verified: Source, Test Suite]`)
- **Ownership & Search (`services/application/report_service.py:380-446`):** `get_review_queue` and `get_report_review_detail` enforce `user_id` ownership via `_get_owned_report`. `search_registry_parameters` queries active registry parameters only (`active_only=True`).
- **Atomic Resolution (`database/repository.py:2091-2281`):** `resolve_result_parameter` opens `BEGIN IMMEDIATE;`, verifies report ownership and result membership, rejects unknown or `is_active = 0` parameters (`InvalidParameterError` -> 422), checks `_can_confirm_parameter` (`ResultResolutionConflictError` -> 409), runs `revalidate_with_confirmed_parameter`, updates only mapping/canonical/status columns (respecting the immutability trigger), inserts an append-only row into `result_review_events` (protected by `BEFORE UPDATE`/`BEFORE DELETE` abort triggers), recomputes `reports.processing_status` (preserving `needs_review` if `unparsed_rows` exist), and invokes `_rebuild_derived_memory_in_tx` inside the same transaction.
- **Note:** Currently `data/labbuddy.db` has `result_review_events: 0` (`[Verified: DB Read-Only]`), and `tests/test_day3a_review_workflow.py` tests single-user and IDOR checks cleanly; concurrent multi-user review contention on SQLite `BEGIN IMMEDIATE` is only protected by `busy_timeout = 5000` (not explicitly stress-tested).

---

## 6. Longitudinal Query Engine Assessment (Day 3B)

### Verified Behavior (`[Verified: Source, Test Suite]`)
All 7 operations in `memory/query_service.py` (`LongitudinalQueryService`) were inspected:
1. `get_parameter_history` — User-scoped (`rp.user_id = ?`), excludes excluded reports by default (`rp.is_excluded = 0`), enforces `verified_only=True` (`rs.parse_status = 'VERIFIED'`), allows inactive historical parameters (does not filter `pr.is_active`), separates unverified rows, validates `start_date <= end_date` and `1 <= limit <= 500`.
2. `get_latest_observations` — Uses `query_parameter_history(..., limit=1)` which fetches `ORDER BY rp.report_date DESC, rp.id DESC, rs.source_page DESC, rs.source_position DESC LIMIT ?` and reverses rows (`database/repository.py:2336-2342`), returning the deterministic latest observation (`points[-1]`).
3. `compare_parameter_observations` — Uses `memory/comparability.py:are_results_comparable`, enforcing equal `parameter_id`, non-null `unit_normalized` and `value_canonical` (never falls back to raw `value`), equal normalized units, and usable statuses (`LOW`/`HIGH`/`NORMAL`). Zero-denominator `prev_val` safely returns `percent_change = None` with an explicit limitation (`query_service.py:143-147`).
4. `get_user_snapshot` — Aggregates latest + prior diff across tracked parameters.
5. `get_parameter_profile` — Reads `test_profiles` summary for `(user_id, parameter_id)`.
6. `get_parameter_transitions` — Queries `change_log` joined to `reports` and `prev` reports, filtering `is_excluded = 0` on both endpoints (`database/repository.py:2412-2414`).
7. `get_latest_abnormal_parameters` — Scans `get_user_test_ids(user_id)` and filters latest verified observation in `{HIGH, LOW}`.

### Defects & Inconsistencies Found
- **Shadowed Duplicate Methods (`database/repository.py`):** `query_parameter_history` (lines 755, 1426, 2285), `get_report_observation_for_parameter` (lines 823, 1494, 2353), and `get_filtered_change_log` (lines 869, 1540, 2399) are each defined **three times** inside `ReportRepository`. The first two copies are dead code shadowed by the third.
- **Negative-value percentage formula mismatch:** `query_service.py:149` computes `(abs_change / prev_val) * 100.0` while `transition_engine.py:31` computes `(absolute_change / abs(previous_value)) * 100.0` (consistent for non-negative lab values, divergent if negative values ever occurred).
- **Zero-value `abs_tol` asymmetry:** `query_service.py:143` uses `math.isclose(prev_val, 0.0, abs_tol=1e-12)` while `transition_engine.py:29` uses exact `previous_value == 0.0`.

---

## 7. Grounding and Medical Safety Assessment

### Verified Behavior (`[Verified: Source, Test Suite]`)
- **Chat Grounding (`agents/chat_grounding.py:validate_chat_response`):**
  1. **Medical safety first (lines 732–747):** Runs `extract_finding_claims(...).safety_claims` even when `tool_trace` is empty; replaces disallowed diagnostic/prescriptive phrasing with a safe refusal.
  2. **Empty tool-trace enforcement (lines 750–777):** Calls `is_retrieval_required(user_message, registry_entries)` (checking historical cue words and registry parameter/alias names). Historical queries or responses containing factual claims without any tool trace fail safely with `status="WARNING"`.
  3. **Per-parameter, observation-aware validation (lines 779–874):** Splits responses into parameter-isolated segments (`_split_into_segments`, `_split_multi_param_segment`), blocks claims on unretrieved registry parameters (`unret_pids`), checks dates against `ev.allowed_dates`, checks ranges against `ev.allowed_ranges`, checks status/trend claims against retrieved evidence, verifies value+unit pairs against same-observation `ObservationFact` (date-scoped when a date is mentioned), and verifies percentages against `ev.pct_changes` or `%`-unit observations. On any warning, discards LLM text and returns `_build_deterministic_fallback(...)`.
- **Explanation Validation (`agents/narrative_claim_validator.py`, `agents/explanation_pipeline.py`):** Per-`test_id` claim isolation with 1 corrective retry (`RETRY_GENERATION`) and deterministic Python fallback (`DETERMINISTIC_FALLBACK`).

### Findings
- **P1 — Multi-turn contamination via `safe_overrides` (`services/application/chat_service.py:245-277`):** When `grounding.status == "WARNING"`, the raw ungrounded `model` event stays in ADK's `events` table while `safe_response` is stored in `session.state["safe_overrides"]`. `_extract_messages` applies `safe_overrides` for API callers, **but ADK `Runner` sends raw `session.events` back into the LLM conversation history on the next turn**.
- **P2 — Hardcoded `day_first=True` in `chat_grounding.py:508`:** `parse_date_text(raw_d, day_first=True)` does not read `settings.date_day_first`, though ISO `YYYY-MM-DD` and named months are unaffected.

---

## 8. Authentication, Privacy and Multi-User Isolation

### Verified Behavior (`[Verified: Source, Test Suite]`)
- **Password & Token Security (`services/application/auth_service.py:29-71`):** Scrypt (`n=16384, r=8, p=1`, 16-byte random salt) with `hmac.compare_digest`. Login/register issue `secrets.token_urlsafe(32)` stored as SHA-256 hex digest in `user_sessions` with `expires_at` and `revoked_at`.
- **IDOR & Tenant Isolation:** Every route uses `Depends(get_current_user)`; schemas enforce `extra="forbid"` (`api/schemas/common.py`); ADK chat tools bind `user_id` via closure; ADK sessions pass `user_id=current_user.id` on `create_session`, `list_sessions`, `get_session`, `delete_session`.
- **Dual-DB User-Data Reset (`auth_service.py:153-210`, `database/repository.py:722-751`):** Deletes ADK chat sessions first and verifies `remaining.sessions` is empty before running `delete_all_user_data` (clinical DB `BEGIN IMMEDIATE`), preserving the caller's account and active token while revoking other sessions. Partial-failure tests in `tests/test_day4_hardening.py` pass.

### Findings
- **P2 — `AuthRateLimiter` proxy & unbounded dict (`auth_service.py:225-246`, `api/routes/auth.py:41,67`):** Keyed by `request.client.host` (behind a reverse proxy without `--proxy-headers`, all clients collide on `127.0.0.1`), and expired IP keys are never evicted from `self._attempts`.
- **P2 — Unused `SECRET_KEY` & unpruned `user_sessions`:** `SECRET_KEY` is validated in production (`app/config.py:50-69`) but unused because sessions use opaque DB-backed tokens; expired/revoked `user_sessions` rows are never cleaned up.

---

## 9. Database Reliability and Recovery

### Verified State (`[Verified: DB Read-Only, Source]`)
- **`data/labbuddy.db`:** `PRAGMA user_version = 3`, `journal_mode = wal`, `integrity_check = ok`, `foreign_key_check = []` (0 violations). Row counts: `users=5`, `user_sessions=18`, `reports=8`, `results=273`, `parameter_registry=45`, `result_review_events=0`, `report_explanations=1`, `test_profiles=81`, `change_log=20`.
- **`data/labbuddy_chat_sessions.db`:** Not present in `data/` (expected lazy initialization by ADK `SqliteSessionService`; `GET /api/v1/health` reports `"uninitialized"` and HTTP 200 when parent dir is writable).
- **Connections & Transactions (`database/connection.py`):** Every connection enables `PRAGMA foreign_keys = ON` and `PRAGMA busy_timeout = 5000`.
- **Backup & Recovery (`docs/DEPLOYMENT.md:45-80`):** Documents WAL-safe `sqlite3 ... ".backup ..."` for both DBs, clean removal of `-wal`/`-shm` before restore, and post-restore `integrity_check` / `foreign_key_check`.
- **Gap:** No automated backup script/cron is shipped, and `SqliteSessionService` WAL configuration is left to ADK defaults rather than explicitly verified/enforced at startup.

---

## 10. Production Readiness Assessment

| Area | Status | Evidence & Notes |
|---|---|---|
| `SECRET_KEY` Enforcement | **Pass** | `app/config.py:50-69` rejects missing/short/placeholder values in `production`. |
| Env Loading (`Settings` vs `AppSettings`) | **FAIL (P1)** | `config/settings.py:16` lacks `extra="ignore"`; crashes when `.env` includes `.env.example` app keys. |
| CORS Configuration | **Pass** | `app/main.py:71-77` restricts `allow_origins` to `settings.cors_origins` (not `*`). |
| Rate Limiting | **Partial (P2)** | Process-local `AuthRateLimiter` on login/register only; no proxy IP support; no rate limit on AI/upload endpoints. |
| Error Sanitization | **Pass** | `app/exceptions.py:91-158` hides tracebacks and returns `ApiResponse` JSON. |
| Request Logging | **Pass** | `app/middleware.py:14-33` logs request ID, method, path, status, duration without body/header secrets. |
| Health / Readiness | **Pass** | `api/routes/health.py` performs read-only `?mode=ro` checks on both DBs; returns `503` if unavailable. |
| Graceful Shutdown | **Pass** | `app/main.py:49-53` closes `chat_session_service` on FastAPI lifespan exit. |
| Dependency Packaging | **FAIL (P1)** | `requirements.txt` omits `fastapi`/`uvicorn`; `requirements-dev.txt` lines 3–4 contain shell commands. |
| Deployment Docs | **Pass (with P1 env caveat)** | `docs/DEPLOYMENT.md` documents `--workers 1`, WAL backups, dual-DB reset, and live Groq smoke test. |

---

## 11. Existing Test Suite Results

Executed cleanly in isolated read-only mode (no DB/env mutations; `GROQ_API_KEY` unset):

```text
cd /Users/kabirbhardwaj/Documents/LabBuddy && .venv/bin/pytest -rs
======================== 379 passed, 4 skipped in 8.76s ========================
```

- **Passed:** 379 backend tests across 50 test modules (all using `tmp_path` SQLite DBs and mocked/scripted LLMs). **[Verified: Test Suite]**
- **Failed:** 0. **[Verified: Test Suite]**
- **Skipped:** 4 (`GROQ_API_KEY is not set`):
  - `tests/test_adk_groq_integration.py`: `test_live_groq_plain_reply`, `test_live_groq_structured_reply`, `test_live_groq_tool_call`
  - `tests/test_day3c_chat_agent.py`: `test_live_groq_longitudinal_chat_optional`
- **Frontend tests/build:** Reported by Day 4 (15 frontend tests passing, 737 KB `app/static/app.js` present on disk); not re-run in this backend-only audit. **[Reported: Prior Milestone]**

---

## 12. Missing Test Coverage

1. **Integration test loading real `.env` / `.env.example` into `get_settings()` + `ReportAppService` / `LongitudinalChatService` / `ExplanationAppService`** (current tests bypass `.env` via `_env_file=None`).
2. **Live Groq tests for production AI modules:**
   - `agents/explanation_agent.py` (`generate_explanation` + `run_explanation_pipeline`) with live Groq structured output (`ExplanationResponse`).
   - `agents/longitudinal_chat_agent.py` exercising all 8 tools, multi-turn context retention, ambiguous parameter clarification, and `chat_grounding.py` validation against live Groq responses.
   - `FALLBACK_MODEL_NAME` failover and 429 rate-limit / timeout recovery.
3. **Multi-turn grounding override persistence test:** Verify whether an ungrounded Turn 1 response influences Turn 2 LLM output when replayed from `SqliteSessionService`.
4. **PDF edge cases:** Mixed-layout page (both a structured table AND borderless text lines on the same page), header-less 5-column tables, and atomic rollback when `rebuild_user_memory` fails during `upload_report`.
5. **Multi-user concurrent SQLite WAL contention tests:** Concurrent upload + human review resolution across multiple users under `--workers 1` async threads.

---

## 13. P0 / P1 / P2 / P3 Findings

### P0 — Critical
*None confirmed in offline source/test verification*, contingent on completing live Groq validation (P1 #2) and fixing `.env` loading (P1 #1).

### P1 — Required Before Production
| ID | File / Function | Observed Behavior & Evidence | Impact | Recommended Action |
|---|---|---|---|---|
| **P1-1** | `config/settings.py:Settings` | `Settings(_env_file=".env.example")` raises `ValidationError: Extra inputs are not permitted` (8 extra keys). | Crashes upload, explanations, and chat whenever `.env` matches `.env.example`. | Add `extra="ignore"` to `Settings.model_config` and test loading `.env.example`. |
| **P1-2** | `agents/longitudinal_chat_agent.py`, `agents/explanation_agent.py` | Live Groq tests for production chat (8 tools, multi-turn) and explanation workflow have not run (`GROQ_API_KEY` unset; spike-only live tests in `test_adk_groq_integration.py`). | Unverified live tool calling, structured output, and grounding behavior under Groq. | Execute and expand live Groq smoke tests in a staging environment with `GROQ_API_KEY`. |
| **P1-3** | `agents/longitudinal_chat_agent.py:84`, `agents/explanation_agent.py:88,202` | `fallback_model_name` (`groq/openai/gpt-oss-120b`) is unused; no retry/429 backoff; `explanation_agent` has no timeout on `asyncio.run`/`LiteLlm`. | Single Groq 429/transient error or hung socket fails chat or stalls threadpool workers. | Add bounded `timeout`, retry/backoff on transient LiteLLM errors, and `fallback_model_name` failover. |
| **P1-4** | `services/application/chat_service.py:245-277` (`send_message`) | When `grounding.status == "WARNING"`, ungrounded `model` event remains in `SqliteSessionService.events` (`safe_overrides` only masks `_extract_messages`). | ADK `Runner` feeds ungrounded Turn N text into Turn N+1 LLM context. | Exclude/replace or clearly mark overridden events before LLM context assembly (or rebuild session history cleanly). |
| **P1-5** | `database/repository.py`, `services/application/report_service.py:151-177` | `query_parameter_history`, `get_report_observation_for_parameter`, `get_filtered_change_log` are triplicated in `ReportRepository`; `upload_report` commits before `rebuild_user_memory`. | Maintenance hazard (editing shadowed copy has no effect) and partial-write risk if `delete_report` cleanup fails. | Remove shadowed duplicate methods in `ReportRepository` and unify `save_report` + memory rebuild in one transaction. |
| **P1-6** | `requirements.txt`, `requirements-dev.txt` | `requirements.txt` omits explicit `fastapi`/`uvicorn` pins; `requirements-dev.txt:3-4` has raw shell commands. | `pip install -r requirements-dev.txt` fails; framework versions float transitively. | Clean `requirements-dev.txt` and pin `fastapi` / `uvicorn` explicitly in `requirements.txt`. |

### P2 — Recommended Hardening
| ID | File / Function | Observed Behavior & Evidence | Recommended Action |
|---|---|---|---|
| **P2-1** | `services/application/auth_service.py:AuthRateLimiter`, `api/routes/auth.py:41,67` | Process-local rate limiter uses `request.client.host` directly and never prunes stale IP buckets; no rate limit on `/api/v1/chat` or `/upload`. | Prune stale buckets, document `--proxy-headers` / trusted proxy `X-Forwarded-For` handling, and consider per-user AI/upload rate limits. |
| **P2-2** | `app/config.py`, `database/repository.py` | `SECRET_KEY` is validated in production (`>=32` chars) but unused; expired/revoked rows in `user_sessions` are never purged. | Add periodic/opportunistic expired-session cleanup and document `SECRET_KEY` role accurately. |
| **P2-3** | `memory/query_service.py:143,149` vs `memory/transition_engine.py:29,31` | Minor difference in `percent_change` denominator (`prev_val` vs `abs(previous_value)`) and zero `abs_tol`. | Align both modules to one shared helper. |
| **P2-4** | `services/report_parser.py:23-35`, `agents/chat_grounding.py:508` | Mixed table+text pages skip text-line fallback; `chat_grounding.py` hardcodes `day_first=True`. | Add mixed-page test coverage and pass `settings.date_day_first` to grounding. |
| **P2-5** | `app/main.py:120` | `app = create_app()` executes at module import time. | Keep `create_app()` factory clean or use lifespan/lazy ASGI factory (`uvicorn --factory app.main:create_app`) in production docs if desired. |

### P3 — Deferred
- Frontend production bundle splitting (`app/static/app.js` 737 KB; covered in `docs/REACT_BITS_FRONTEND_AUDIT.md`).
- Full user-data archive export ("Download My Data" UI button currently disabled).
- Interactive UI editing/resolution of `unparsed_rows`.
- Multi-worker external state migration (explicitly out of scope for SQLite single-instance deployment).

---

## 14. Recommended Day 5 Implementation Scope

Execute in this exact order:
1. **Fix Configuration & Packaging (P1-1, P1-6):** Add `extra="ignore"` to `config/settings.py`, fix `requirements-dev.txt`, pin `fastapi`/`uvicorn`, and add an integration test using `.env.example`.
2. **Clean Repository & Upload Atomicity (P1-5):** Remove duplicate shadowed methods in `database/repository.py` and run upload persistence + memory rebuild atomically in one `BEGIN IMMEDIATE` transaction.
3. **Harden ADK/Groq Reliability & Multi-Turn Safety (P1-3, P1-4):** Wire `fallback_model_name`, explicit timeouts, and bounded retries into `longitudinal_chat_agent.py` and `explanation_agent.py`, and prevent overridden ungrounded `model` events from leaking into subsequent ADK turns.
4. **Execute Live Groq & End-to-End Validation (P1-2):** Add and run live Groq tests for both `explanation_agent` and `LongitudinalChatService` (all 8 tools + multi-turn + grounding), verify `git status` and DB integrity (`PRAGMA integrity_check; PRAGMA foreign_key_check;`), and run the full backend + frontend build/test suites.
5. **Apply Selected P2 Hardening (P2-1..P2-4):** Rate-limiter pruning, session cleanup, shared percentage helper, and `date_day_first` propagation.

---

## 15. Explicitly Deferred Work
- RAG, vector embeddings, or multi-agent orchestration (excluded by architecture principles).
- Replacing SQLite with PostgreSQL or Redis (explicitly out of scope; single-node `--workers 1` with WAL backups).
- React Bits frontend UI enhancements (audited separately; wait until backend Day 5 passes).

---

## 16. Final Production Readiness Verdict

**Current Status: NOT READY FOR PRODUCTION (6 P1 items open).**  
**Day 5 Readiness: READY TO EXECUTE.** The deterministic core (SQLite schema v3, immutability triggers, Day 3A review auditability, Day 3B query engine, dual-DB privacy isolation, and 379 passing offline tests) provides a high-confidence foundation. Resolving P1-1 through P1-6 and completing live Groq verification will bring LabBuddy to production readiness.
