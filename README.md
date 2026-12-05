# LabBuddy

Longitudinal blood-report analysis system built on Google ADK, Groq LLMs, and SQLite.

## Setup

Python version used: **Python 3.13** (3.13.12).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -r requirements-dev.txt
cp .env.example .env
```

## Project Layout

- `config/` — runtime settings and `test_catalog.json`
- `services/` — PDF extraction, metadata, deterministic parsing, validation, and classification
- `database/` — SQLite connection, schema, Pydantic models, and `ReportRepository`
- `spikes/` — ADK + Groq compatibility spike
- `tests/` — synthetic PDF fixtures and pytest suite

## Test

```bash
.venv/bin/pytest
```
