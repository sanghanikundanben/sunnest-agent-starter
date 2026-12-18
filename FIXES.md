# Fixes

## 1. Duplicate WhatsApp Message Processing & Non-Persistent Idempotency

### Root Cause
- Previously, `app/main.py` (line 11) tracked seen `message_id` values in an in-memory Python `set()` (`_seen_message_ids = set()`).
- Because it lived in memory per worker process:
  1. Server restarts or multi-worker deployments (e.g., `Dockerfile` `--workers 2`) did not share `_seen_message_ids`, causing the same `message_id` to be processed multiple times.
  2. `_seen_message_ids.add(msg.message_id)` ran *after* `agent.respond(...)` (previously line 41 of `app/main.py`), leaving a race window for concurrent duplicate requests and marking failed requests as seen.
  3. Duplicate hits on the same worker returned `{"reply": None, "duplicate": True}` (previously line 34 of `app/main.py`), violating the API contract `{"reply", "lead_status"}` instead of returning the original saved reply and lead status.

### Original Behavior & Reproduction
- Sending `POST /webhook/message` with a `message_id` returned `{"reply": "...", "lead_status": "..."}`.
- Sending the same `message_id` again to the same worker returned `{"reply": null, "duplicate": true}`.
- After a process restart (or on another worker), sending the same `message_id` invoked `agent.respond` again and produced a second reply.
- Automated reproduction: in `tests/test_webhook.py`, `test_duplicate_message_returns_original_reply_and_status`, `test_duplicate_request_does_not_call_agent_again`, `test_duplicate_tracking_survives_restart_and_db_reinit`, and `test_concurrent_same_message_id_processed_once` assert the required contract, persistence across restarts, and single execution under concurrency.

### Files Modified
- `app/db.py`
- `app/main.py`
- `tests/test_webhook.py` (new)
- `FIXES.md` (new)

### Technical Solution
- **Persistent SQLite table (`app/db.py`, `init_db`, lines 35–72):** Added the `processed_messages` table with `message_id TEXT PRIMARY KEY`, `phone`, `reply`, `lead_status`, `status` (`'processing' | 'completed' | 'failed'`), `created_at`, and `updated_at`, and enabled SQLite WAL mode (`PRAGMA journal_mode = WAL`) and `PRAGMA busy_timeout = 10000`.
- **Atomic claim without holding locks across LLM calls (`app/db.py`, `_tx` lines 19–32, `claim_message` lines 102–140):**
  - `claim_message` uses a short `BEGIN IMMEDIATE` transaction to atomically check and insert/update `processed_messages`, then commits and closes the connection before `agent.respond` runs.
  - New `message_id` values are inserted with `status = 'processing'`.
  - Already `'completed'` rows return `{"action": "duplicate", "reply": ..., "lead_status": ...}` without invoking `agent.respond`.
  - Rows actively in `'processing'` return `{"action": "in_progress"}` so `POST /webhook/message` returns HTTP `503` with `{"reply": ..., "lead_status": ...}` instead of running the AI agent a second time.
  - Rows in `'failed'` state or stale `'processing'` rows older than `PROCESSING_TIMEOUT_SECONDS` (`120` seconds) can be atomically reclaimed so messages are never permanently stuck.
- **Completion & failure state transitions (`app/db.py`, `complete_message` lines 143–151, `mark_message_failed` lines 154–162, `get_lead_status` lines 165–169):**
  - Successful processing in `app/main.py` (lines 48–50) saves the final `reply` and `lead["status"]` via `db.complete_message` and returns `{"reply": reply, "lead_status": lead["status"]}`.
  - Exceptions during processing in `app/main.py` (lines 51–61) log the exception, mark the message `'failed'` via `db.mark_message_failed`, and return HTTP `500` with `{"reply": ..., "lead_status": ...}` so the message is neither marked `'completed'` nor left stuck in `'processing'`.

### Regression Tests Added (`tests/test_webhook.py`)
Using a temporary SQLite database and mocked `agent.respond` via FastAPI `TestClient`:
1. `test_first_message_processed_and_saved` — verifies first delivery processes, returns `{"reply", "lead_status"}`, and persists `'completed'` state.
2. `test_duplicate_message_returns_original_reply_and_status` — verifies duplicate `message_id` returns the original saved `reply` and `lead_status` without `"duplicate": true`.
3. `test_duplicate_request_does_not_call_agent_again` — verifies `agent.respond` is only invoked once across repeated deliveries.
4. `test_duplicate_tracking_survives_restart_and_db_reinit` — verifies deduplication survives `db.init_db()` and new `TestClient(app)` instances.
5. `test_concurrent_same_message_id_processed_once` — verifies two simultaneous requests with the same `message_id` only call `agent.respond` once (one returns `200`, the concurrent one returns `503`, and subsequent retries return the saved `200` response).
6. `test_different_message_ids_processed_independently` — verifies distinct `message_id` values process normally.
7. `test_failed_processing_is_not_marked_completed_and_can_retry` — verifies failed processing sets `status = 'failed'` and succeeds on retry.
8. `test_existing_endpoints_and_response_contract` — verifies `/health`, `/webhook/message`, `/leads`, and `/leads/{phone}` maintain their contract.
9. `test_stale_processing_message_is_reclaimed` — verifies stale `'processing'` records older than `PROCESSING_TIMEOUT_SECONDS` are reclaimed on retry.

### Test Results
Ran `venv/bin/python -m pytest -v`:
- `13 passed` (`4` in `tests/test_tools.py`, `9` in `tests/test_webhook.py`).
