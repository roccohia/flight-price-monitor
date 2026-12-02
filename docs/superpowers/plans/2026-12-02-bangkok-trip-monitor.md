# Bangkok Trip Monitor Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build, validate, and schedule a real-data Bangkok airfare monitor that ranks mixed one-way combinations by estimated total cost.

**Architecture:** A new focused module consumes exact-date quotes from the existing Google Flights source, persists cache/rank/notification state in SQLite, and exposes scan/summary CLI modes. GitHub Actions invokes those modes and persists the database on a state branch.

**Tech Stack:** Python 3.12, SQLite, PyYAML, fast-flights, Telegram Bot API, GitHub Actions.

**Spec:** `docs/superpowers/specs/2026-12-02-bangkok-trip-monitor-design.md`

## Global Constraints

- Never use fake data as a live result or buy tickets.
- Search economy for one adult in SGD; allow at most one stop.
- Preserve source/query timestamps and label estimates/unavailable baggage honestly.
- Secrets may only enter through environment variables or GitHub Secrets.
- Stop scheduled trip work after 2027-01-04 Singapore time.

## Review Focus

- A first-day departure before 18:30 must be rejected.
- Return dates outside 4–14 nights or after 2027-01-04 must not combine.
- Stale/failed cached results must not appear as current live prices.
- A sub-S$250 candidate must be independently confirmed before notification.
- Missing Telegram credentials must not make dry-run acceptance unsafe.

---

### Task 1: Quote fidelity and query errors

**Files:** Modify `src/monitor/models.py`, `src/monitor/sources/base.py`, `src/monitor/sources/fastflights.py`; test `tests/test_fastflights_parse.py` and `tests/test_fastflights_leg.py`.

**Interfaces:** Produce structured segment local timestamps/aircraft and `SourceQueryError`; preserve existing `Offer` callers.

- [ ] Write tests for segment metadata, max-one-stop query, and terminal source errors.
- [ ] Run focused tests and verify RED.
- [ ] Implement the minimal compatible model/source changes.
- [ ] Run focused and full tests and verify GREEN.

### Task 2: Trip configuration, cache, combinations, and ranking

**Files:** Create `config/bangkok-trip.yaml`, `src/monitor/trip_monitor.py`, `tests/test_trip_monitor.py`.

**Interfaces:** Produce `TripConfig`, `CachedQuote`, `TripCombination`, query batching, SQLite cache, `combine_quotes()`, and `top_combinations()`.

- [ ] Write tests for time/date boundaries, one-stop filtering, mixed airlines/airports, transport estimates, stale/error exclusion, Top10, and price bands.
- [ ] Run focused tests and verify RED.
- [ ] Implement the minimal scanner/storage/ranking behavior.
- [ ] Run focused and full tests and verify GREEN.

### Task 3: Chinese alerts, confirmation, summaries, and CLI

**Files:** Modify `src/monitor/trip_monitor.py`; create `tests/test_trip_monitor_cli.py`.

**Interfaces:** Produce `scan`, `summary`, `acceptance` CLI modes; Chinese Top5/instant messages; confirmation and event dedupe.

- [ ] Write tests for Chinese fields, query timestamp/link, baggage disclaimer, low-price confirmation, new-low/drop/threshold triggers, and dry-run without secrets.
- [ ] Run focused tests and verify RED.
- [ ] Implement CLI, notification, confirmation, and dedupe.
- [ ] Run focused and full tests and verify GREEN.

### Task 4: GitHub Actions and operational docs

**Files:** Create `.github/workflows/monitor.yml`; modify `.env.example`, `README.md`; test workflow syntax plus CLI cutoff behavior.

**Interfaces:** Hourly staggered scan, 08:00/20:00 SGT summary, manual dispatch, serialized state persistence, failure notification, hard cutoff.

- [ ] Write executable cutoff/workflow contract tests where behavior is code-driven.
- [ ] Run tests and verify RED.
- [ ] Add workflow and documentation.
- [ ] Run YAML validation, full tests, a real acceptance scan, and verify GREEN.
