# AI Usage Log

This log documents how AI tools were used while diagnosing, fixing, testing, and reviewing the SunNest Solar WhatsApp AI Agent assessment.

## 1. AI Tools Used

- **ChatGPT:** Used to break the assessment into focused milestones, write structured task specifications and acceptance criteria, review edge cases (idempotency race conditions, lease renewal, qualification boundaries, and deployment readiness), and review live integration test outputs.
- **Antigravity:** Used directly inside the workspace to inspect the starter codebase, trace root causes across files, implement fixes in `app/db.py`, `app/main.py`, `app/tools.py`, `app/agent.py`, `app/config.py`, `app/prompts.py`, `Dockerfile`, and `README.md`, write pytest regression suites, update `FIXES.md`, and run verification commands (`pytest`, `git diff`, `git status`).

## 2. Representative Prompts & Workflows

*(Prompts below are paraphrased summaries of the instructions used during development rather than verbatim transcripts.)*

1. **Initial codebase inspection and planning:**
   - Asked the assistant to read `README.md` and the starter files, map each of the seven sales complaints to its root cause in the code, and produce a step-by-step plan starting with an untouched initial commit (`e1d70fe`).
2. **Webhook idempotency and lease hardening (`7fee978`, `e75065f`):**
   - Asked the assistant to replace the in-memory `_seen_message_ids` set in `app/main.py` with SQLite-backed idempotency returning the original `reply` and `lead_status`, then asked for a review that replaced the fixed 120-second timeout with renewable leases (`PROCESSING_LEASE_SECONDS`, `_LeaseRenewer`) and `processing_token` ownership fencing.
3. **Site-visit booking persistence, concurrency, and IST handling (`e75065f`):**
   - Directed the assistant to migrate `SLOTS` from memory to SQLite (`slots` table seeded via `INSERT OR IGNORE`), enforce lead eligibility and single-booking constraints inside `BEGIN IMMEDIATE`, and fix IST formatting (`ZoneInfo("Asia/Kolkata")`).
4. **Bill parsing, sizing, and qualification (`9cad953`):**
   - Asked the assistant to support `₹4,500`, `3k`, `2.5k`, and commas while rejecting invalid/ambiguous inputs, fix `bill // 900` integer division to `bill / 900`, fix first-message `update_lead()` row creation and invalid-update preservation, and enforce all four qualification rules in Python.
5. **AI agent loop & context reliability (`cc8114d`):**
   - Directed the assistant to fix `build_messages()` so `SYSTEM_PROMPT` is preserved past `MAX_HISTORY`, execute all `tool_calls` with matched `tool_call_id`s, cap iterations via `MAX_AGENT_ITERATIONS`, and persist turns atomically via `db.add_conversation_turn()`.
6. **Live Groq integration guardrails (`085a030`):**
   - Shared two misleading statements observed during live Groq testing (promising rescheduling and claiming a technician would visit the customer's address) and asked for minimal prompt guardrails in `app/prompts.py` plus regression tests without adding new backend features.
7. **Render Docker preparation (`e771ed2`) & final compliance audit:**
   - Asked the assistant to update `Dockerfile` for Render (`EXPOSE 10000`, `sh -c` expanding `${PORT:-10000}`, `--workers 1` for SQLite), audit the entire repository against `README.md`, replace the 180-day/26-week approximation with a six-calendar-month boundary + target-date parsing, fix `README.md` port mapping, and refresh `FIXES.md` line references.

## 3. Examples of AI Suggestions Checked or Corrected

1. **SQLite `PRAGMA journal_mode = WAL` and `executescript()` inside a transaction (`app/db.py`):**
   - An initial `init_db()` draft placed `PRAGMA journal_mode = WAL` and `conn.executescript(...)` inside the `_tx()` transaction wrapper. Code inspection caught that SQLite cannot change `journal_mode` inside an active transaction and `executescript()` issues an implicit commit (which would break `_tx()`'s `COMMIT`). This was corrected to run `init_db()` on a direct `get_conn()` connection closed in `finally`, followed by `seed_slots()` in its own `_tx(immediate=True)`.
2. **Unsafe fixed 120-second stale recovery (`app/db.py`, `app/main.py`):**
   - The first idempotency implementation reclaimed `'processing'` rows solely after a fixed 120-second `updated_at` timeout. Review identified that a legitimate slow LLM/tool sequence (>120s) could be reclaimed concurrently by a second request and have its result overwritten. This was replaced with a configurable 300-second lease, a background `_LeaseRenewer` heartbeat thread, and `processing_token` row-count checks on `complete_message()` and `mark_message_failed()`.
3. **Unprotected secondary database calls in exception handler (`app/main.py`):**
   - The initial webhook error handler called `db.mark_message_failed()` and `db.get_lead_status()` directly inside `except Exception`. Review wrapped both calls in separate `try/except` blocks so secondary database errors are logged without hiding the primary failure and the endpoint still returns a controlled HTTP `500` matching `{"reply", "lead_status"}`.
4. **Edge cases in bill parsing & six-calendar-month timeline (`app/tools.py`, `app/db.py`):**
   - Review caught that strings like `"3.5 kw"` or `"300 units"` could be misread as rupee bills without unit exclusions, and negative/open-ended timeline phrases like `"not within 6 months"`, `"after 6 months"`, and `"6+ months"` needed explicit rejection before matching `"6 months"`.
   - Final audit also caught that the initial timeline helper used a fixed `180 days` / `26 weeks` approximation (rejecting valid 6-calendar-month durations such as `182 days` from `2026-12-18` → `2027-06-18`) and lacked target-date parsing (`"by May 2027"`, `"July 2027"`), which was corrected using `calendar.monthrange` and `datetime.date`.
5. **Live Groq confirmation promises not caught by mocked unit tests (`app/prompts.py`):**
   - Mocked unit tests passed before live API testing, but live Groq responses added `"If you need to reschedule, just let me know."` and `"Our technician will meet you at your address."`—neither of which is supported by the backend tools or `data/faq.md`. Adding explicit rules in `SYSTEM_PROMPT` and regression tests in `tests/test_agent.py` closed this gap.
6. **`README.md` Docker port mismatch caught in audit (`README.md` vs `Dockerfile`):**
   - After updating `Dockerfile` in `e771ed2` to default to port `10000` for Render, the final audit flagged that `README.md` still instructed `-p 8000:8000`, which was updated to `-p 10000:10000`.

## 4. Verification Process

- **Automated tests (`pytest`):** Isolated unit and integration tests using temporary SQLite databases (`tmp_path`) and mocked `agent.respond` / OpenAI client calls across:
  - `tests/test_tools.py` (4 tests)
  - `tests/test_webhook.py` (14 tests: deduplication, restart persistence, concurrency, lease renewal, stale-worker fencing, secondary DB failure)
  - `tests/test_booking.py` (10 tests: persistence across restarts, `init_db` non-overwrite, concurrent double-booking, eligibility validation, IST formatting & clock comparison)
  - `tests/test_qualification.py` (95 tests: bill formats, invalid/ambiguous rejection, kW rounding/bounds, first-message creation, preservation on invalid updates, all 4 qualification conditions, 6-calendar-month boundary, and target-date/past/ambiguous timeline cases)
  - `tests/test_agent.py` (10 tests: `MAX_HISTORY` slicing, name retention, parallel tool calls, error isolation, iteration limits, history ordering, unsupported-claim guardrails)
  - Final suite verification: `133 passed, 0 failed`.
- **Code inspection & Git diff review:** Reviewed `git diff`, `git status`, and `git diff --check` across commits (`e1d70fe` through `e771ed2` and the final audit corrections) to verify minimal scoped changes, unchanged API contracts, and clean formatting with no leaked secrets.
- **Live API testing:** Tested end-to-end conversations against the Groq OpenAI-compatible endpoint via `uvicorn` and `POST /webhook/message` / `scripts/chat.py`, which directly uncovered the booking confirmation claims fixed in `085a030`.
