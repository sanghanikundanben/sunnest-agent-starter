# AI Usage Log

This log documents how AI tools were used while diagnosing, fixing, testing, and reviewing the SunNest Solar WhatsApp AI Agent assessment.

## 1. AI Tools Used

- **ChatGPT:** Used to break the assessment into focused milestones, structure task specifications and acceptance criteria, review edge cases (idempotency race conditions, lease behavior, qualification boundaries), and review live integration test outputs.
- **Antigravity:** Used directly inside the workspace to inspect the starter codebase, trace root causes across files, implement fixes in `app/db.py`, `app/main.py`, `app/tools.py`, `app/agent.py`, `app/config.py`, and `app/prompts.py`, write pytest regression suites, update `FIXES.md`, and run verification commands (`pytest`, `git diff`, `git status`).

## 2. Representative Prompts & Workflows

1. **Initial codebase analysis & step-by-step plan:**
   - Analyzed `README.md` and all starter files (`app/*.py`, `data/slots.json`, `data/faq.md`, `Dockerfile`, `tests/test_tools.py`) to map all seven sales-team complaints and latent bugs before making changes, preserving the starter commit (`e1d70fe`) first.
2. **Debugging & implementing persistent message idempotency (`7fee978`, `e75065f`):**
   - Replaced in-memory `_seen_message_ids` in `app/main.py` with SQLite `processed_messages`, then reviewed and upgraded the design to use renewable leases (`PROCESSING_LEASE_SECONDS`, `_LeaseRenewer`) and `processing_token` fencing so slow requests are not reclaimed mid-flight and stale workers cannot overwrite newer results.
3. **Site-visit booking persistence, concurrency, and IST handling (`e75065f`):**
   - Migrated slot state from in-memory `SLOTS` to SQLite (`slots` table seeded via `INSERT OR IGNORE` from `data/slots.json`), added `BEGIN IMMEDIATE` atomic booking with Python eligibility validation, and switched `format_slot()` and `get_available_slots()` to timezone-aware `ZoneInfo("Asia/Kolkata")`.
4. **Bill parsing, system sizing & Python qualification rules (`9cad953`):**
   - Fixed `parse_bill()` for `₹4,500`, `3k`, `2.5k`, commas, and invalid/ambiguous rejection; fixed `estimate_system()` to use `bill / 900` rounded to 1 decimal; fixed first-message lead creation in `db.update_lead()` and non-destructive updates in `save_lead_details()`; enforced roof ownership and 6-month timeline checks in Python.
5. **AI agent loop & context reliability (`cc8114d`):**
   - Fixed `build_messages()` so `SYSTEM_PROMPT` is never sliced off by `MAX_HISTORY` and lead details remain visible; updated `respond()` to execute all `tool_calls` with matched `tool_call_id`s, bound iterations (`MAX_AGENT_ITERATIONS`), and persist turns atomically via `db.add_conversation_turn()`.
6. **Live Groq integration review & prompt guardrails (`085a030`):**
   - After live testing against Groq surfaced unsupported booking confirmation claims, updated `SYSTEM_PROMPT` in `app/prompts.py` to forbid promising rescheduling or uncollected street-address visits.

## 3. Examples of AI Suggestions Checked or Corrected

1. **SQLite `PRAGMA journal_mode = WAL` and `executescript()` inside a transaction (`app/db.py`):**
   - An initial `init_db()` draft placed `PRAGMA journal_mode = WAL` and `conn.executescript(...)` inside the `_tx()` transaction wrapper. Code inspection before running caught that SQLite cannot change `journal_mode` inside an active transaction and `executescript()` issues an implicit commit (which would break `_tx()`'s `COMMIT`). This was corrected to run `init_db()` on a direct `get_conn()` connection closed in `finally`, followed by `seed_slots()` in its own `_tx(immediate=True)`.
2. **Unsafe fixed 120-second stale recovery (`app/db.py`, `app/main.py`):**
   - The first idempotency implementation reclaimed `'processing'` rows solely after a fixed 120-second `updated_at` timeout. Review identified that a legitimate slow LLM/tool sequence (>120s) could be reclaimed concurrently by a second request and have its result overwritten. This was replaced with a configurable 300-second lease, a background `_LeaseRenewer` heartbeat thread, and `processing_token` row-count checks on `complete_message()` and `mark_message_failed()`.
3. **Unprotected secondary database calls in exception handler (`app/main.py`):**
   - The initial webhook error handler called `db.mark_message_failed()` and `db.get_lead_status()` directly inside `except Exception`. Review wrapped both calls in separate `try/except` blocks so secondary database errors are logged without hiding the primary failure and the endpoint still returns a controlled HTTP `500` matching `{"reply", "lead_status"}`.
4. **Edge cases in bill parsing and 6-month timeline parsing (`app/tools.py`, `app/db.py`):**
   - Review caught that strings like `"3.5 kw"` or `"300 units"` could be misread as rupee bills without unit exclusions, and negative/open-ended timeline phrases like `"not within 6 months"`, `"after 6 months"`, and `"6+ months"` needed explicit rejection before matching `"6 months"`. Both were fixed and covered by parametrized tests in `tests/test_qualification.py`.
5. **Live Groq confirmation promises not caught by mocked unit tests (`app/prompts.py`):**
   - Mocked unit tests passed before live API testing, but live Groq responses added `"If you need to reschedule, just let me know."` and `"Our technician will meet you at your address."`—neither of which is supported by the backend tools or `data/faq.md`. Adding explicit rules in `SYSTEM_PROMPT` and regression tests in `tests/test_agent.py` closed this gap.

## 4. Verification Process

- **Automated tests (`pytest`):** Isolated unit and integration tests using temporary SQLite databases (`tmp_path`) and mocked `agent.respond` / OpenAI client calls across:
  - `tests/test_tools.py` (4 tests)
  - `tests/test_webhook.py` (14 tests: deduplication, restart persistence, concurrency, lease renewal, stale-worker fencing, secondary DB failure)
  - `tests/test_booking.py` (10 tests: persistence across restarts, `init_db` non-overwrite, concurrent double-booking, eligibility validation, IST formatting & clock comparison)
  - `tests/test_qualification.py` (77 tests: bill formats, invalid/ambiguous rejection, kW rounding/bounds, first-message creation, preservation on invalid updates, all 4 qualification conditions and boundaries)
  - `tests/test_agent.py` (10 tests: `MAX_HISTORY` slicing, name retention, parallel tool calls, error isolation, iteration limits, history ordering, unsupported-claim guardrails)
  - Full suite status at commit `085a030`: `115 passed, 0 failed`.
- **Code inspection & Git diff review:** Reviewed `git diff`, `git status`, and `git diff --check` before every commit to verify minimal scoped changes, unchanged API contracts, and clean formatting with no leaked secrets.
- **Live API testing:** Tested end-to-end conversations against the Groq OpenAI-compatible endpoint via `uvicorn` and `POST /webhook/message` / `scripts/chat.py`, which directly uncovered the booking confirmation claims fixed in `085a030`.
