# Fixes

## Assessment Complaint Mapping

- **Complaint 1** (duplicate WhatsApp replies & two customers booked into Wednesday 10 AM) → **Sections 1 and 2**
- **Complaint 2** (booked slots offered again after server restart) → **Section 2**
- **Complaint 3** (customer told 3:30 PM when calendar says 10 AM) → **Section 2**
- **Complaint 4** (`'3k'` and `'₹4,500'` rejected as low-bill customers) → **Section 3**
- **Complaint 5** (kW estimates off for some bills) → **Section 3**
- **Complaint 6** (`'Sorry, something went wrong'` on multi-detail message & first-message details lost) → **Sections 3 and 4**
- **Complaint 7** (long chats forget customer's name & once agreed to a discount) → **Section 4**
- **Additional issue discovered during live Groq testing** (unsupported rescheduling and uncollected street-address promises) → **Section 5**

> **Note on test totals:** Each section below records the suite count at the time that milestone was completed (`18`, `28`, `105`, `113`). After all corrections, the final complete suite runs **133 tests** (`133 passed, 0 failed`).

---

## 1. Duplicate WhatsApp Message Processing & Non-Persistent Idempotency

*Addresses README Complaint #1 (duplicate WhatsApp replies).*

### Root Cause
1. **In-memory deduplication (`app/main.py`, starter line 11):** `_seen_message_ids = set()` lived in memory per worker process, did not survive restarts or share state across multiple workers (`Dockerfile` `--workers 2`), returned `{"reply": None, "duplicate": True}` instead of the saved reply and `lead_status`, and recorded `message_id` only after `agent.respond()` completed (leaving a concurrency race window).
2. **Unsafe fixed 120s timeout recovery:** Reclaiming `'processing'` rows solely after 120 seconds without lease renewal or ownership fencing would allow a second request to reclaim a slow active AI request mid-flight and let the older worker overwrite a newer worker's state.
3. **Unfenced state transitions & unguarded failure cleanup:** Calling `complete_message` and `mark_message_failed` without a per-attempt fencing token (`processing_token`), or calling DB cleanup without guarding against secondary DB failures, risked state corruption or unhandled 500s.

### Original Behavior & Reproduction
- **HTTP reproduction:** With the starter code running (`uvicorn app.main:app`), sending the same `message_id` twice to `POST /webhook/message`:
  ```bash
  curl -s -X POST http://localhost:8000/webhook/message \
    -H "Content-Type: application/json" \
    -d '{"message_id":"wamid.dup1","from":"+919800000001","text":"Hi","timestamp":"2026-12-18T10:00:00Z"}'
  ```
  returned `{"reply": null, "duplicate": true}` on the second call on the same worker, and re-processed the message after a server restart or when hitting a second worker.
- **Automated regression tests (`tests/test_webhook.py`):** Cover single-worker deduplication, restart persistence, concurrent same-`message_id` requests, active >120s lease renewal, stale-worker fencing, and secondary DB failure handling.

### Files Modified
- `app/db.py`
- `app/main.py`
- `tests/test_webhook.py`
- `FIXES.md`

### Technical Solution
- **Persistent fenced lease schema (`app/db.py`, `init_db`, lines 48–107):**
  - Added `processed_messages` with `message_id TEXT PRIMARY KEY`, `phone`, `reply`, `lead_status`, `status` (`'processing' | 'completed' | 'failed'`), `processing_token`, `lease_expires_at`, `created_at`, and `updated_at` (plus `ALTER TABLE` migration for existing DBs lacking lease columns).
  - Enabled SQLite WAL mode (`PRAGMA journal_mode = WAL`) and `PRAGMA busy_timeout = 10000`.
- **Atomic claim & renewable lease (`app/db.py`, `claim_message` lines 177–223, `renew_message_lease` lines 226–242; `app/main.py`, `_LeaseRenewer` lines 15–57):**
  - `claim_message` uses a short `BEGIN IMMEDIATE` transaction (committed and closed before calling `agent.respond`) to generate a unique `processing_token` (`uuid.uuid4().hex`) and set `lease_expires_at` using `PROCESSING_LEASE_SECONDS` (default `300` seconds, configurable via env).
  - Active `'processing'` rows with `lease_expires_at > now` return `{"action": "in_progress"}` so `POST /webhook/message` responds with HTTP `503` and `{"reply", "lead_status"}`.
  - While `agent.respond` executes, `_LeaseRenewer` periodically renews `lease_expires_at` on a daemon thread (`LEASE_RENEWAL_INTERVAL_SECONDS`, default `30` seconds) so slow active requests (>120s) are never reclaimed prematurely, while abandoned records from crashed workers expire safely once renewal stops.
- **Token-fenced state transitions (`app/db.py`, `complete_message` lines 245–268, `mark_message_failed` lines 271–293):**
  - `complete_message` and `mark_message_failed` require `processing_token` and update `WHERE message_id = ? AND status = 'processing' AND processing_token = ?`, checking `cur.rowcount == 1`.
  - If ownership was lost (`False`), `app/main.py` (lines 111–125) refuses to overwrite the newer state, logs a warning, and returns either the newer worker's completed result or HTTP `409` with `{"reply", "lead_status"}`.
- **Resilient exception handling (`app/main.py`, `_safe_lead_status` lines 77–85, `webhook` lines 126–141):**
  - Logs the primary processing exception with traceback, guards `db.mark_message_failed(...)` and `db.get_lead_status(...)` in separate `try/except` blocks so secondary database errors are logged without hiding the original exception, and returns HTTP `500` preserving `{"reply", "lead_status"}`.

### Regression Tests Added (`tests/test_webhook.py`)
Using temporary SQLite databases and mocked `agent.respond` via FastAPI `TestClient`:
1. `test_first_message_processed_and_saved`
2. `test_duplicate_message_returns_original_reply_and_status`
3. `test_duplicate_request_does_not_call_agent_again`
4. `test_duplicate_tracking_survives_restart_and_db_reinit`
5. `test_concurrent_same_message_id_processed_once`
6. `test_different_message_ids_processed_independently`
7. `test_failed_processing_is_not_marked_completed_and_can_retry`
8. `test_existing_endpoints_and_response_contract`
9. `test_expired_lease_processing_message_is_reclaimed`
10. `test_active_processing_after_120s_not_reclaimed`
11. `test_slow_ai_response_renews_lease_and_blocks_duplicate`
12. `test_stale_worker_cannot_overwrite_or_fail_newer_attempt`
13. `test_slow_stale_webhook_does_not_overwrite_newer_worker`
14. `test_db_failure_during_mark_message_failed_logs_both_and_returns_500`

### Milestone Test Results
Ran `venv/bin/python -m pytest -v` at milestone completion:
- `18 passed` (`4` in `tests/test_tools.py`, `14` in `tests/test_webhook.py`).

---

## 2. Non-Persistent Site Visit Bookings, Double-Booking Race, Missing Eligibility Checks & IST Offset Bug

*Addresses README Complaints #1 (double-booked Wednesday 10 AM visit), #2 (booked slots lost on restart), and #3 (3:30 PM shown instead of 10 AM).*

### Root Cause
1. **In-memory slot state & double bookings (`app/tools.py`, starter lines 13, 57–65):** `SLOTS = json.loads(SLOTS_FILE.read_text())` lived in per-process memory and `book_site_visit` only set `s["booked"] = True` in memory. Bookings disappeared on restart, and concurrent requests or multiple workers (`--workers 2`) could both book the same slot.
2. **Missing Python-side booking eligibility validation (`app/tools.py`, starter lines 57–65):** `book_site_visit` did not verify whether the lead existed, was `qualified`, or already held a booked visit.
3. **UTC vs IST timezone bugs (`app/tools.py`, starter lines 41–54):** `format_slot` attached `timezone.utc` to naive IST slot times from `data/slots.json` and converted `.astimezone(IST)` (shifting `10:00 AM` to `03:30 PM`), and `get_available_slots` compared naive IST slot times against `datetime.utcnow()`.

### Original Behavior & Reproduction
- **Python reproduction against starter `tools.py`:** Calling `tools.format_slot({"datetime": "2026-12-21 10:00"})` returned `"Monday 21 December, 03:30 PM"` instead of `"Monday 21 December, 10:00 AM"`.
- **Restart/concurrency behavior:** Booking a slot only updated the in-memory `SLOTS` list, so calling `get_available_slots()` in a fresh Python process or after restarting `uvicorn` offered the booked slot again, and two workers could book the same `slot_id`.
- **Automated regression tests (`tests/test_booking.py`):** Cover all 10 persistence, concurrency, eligibility, and IST scenarios.

### Files Modified
- `app/db.py`
- `app/tools.py`
- `tests/test_booking.py` (new)
- `FIXES.md`

### Technical Solution
- **Persistent SQLite `slots` table & safe seeding (`app/db.py`, `init_db` lines 48–107, `seed_slots` lines 110–121, `_ensure_slots_initialized` lines 124–133):**
  - Added `slots` (`slot_id TEXT PRIMARY KEY`, `datetime TEXT NOT NULL`, `booked INTEGER NOT NULL DEFAULT 0 CHECK (booked IN (0, 1))`, `booked_by TEXT`, `booked_at TEXT`) plus unique partial index `idx_slots_booked_by` on `booked_by WHERE booked_by IS NOT NULL`.
  - `seed_slots()` seeds from `data/slots.json` using `INSERT OR IGNORE`, ensuring restarts or re-initialization never overwrite existing bookings.
- **Atomic booking & Python eligibility validation (`app/db.py`, `_check_booking_eligibility` lines 625–642, `book_slot` lines 645–695; `app/tools.py`, `book_site_visit` lines 119–127):**
  - Removed the in-memory `SLOTS` list from `app/tools.py`.
  - `db.book_slot()` runs a short `BEGIN IMMEDIATE` transaction that verifies: (1) lead exists, (2) lead is not already booked, (3) lead `status == "qualified"` with no violating `city`, `roof_ownership`, `monthly_bill`, or `timeline` values, and (4) the requested `slot_id` exists and has `booked = 0`.
  - Executes `UPDATE slots SET booked = 1, booked_by = ?, booked_at = ? WHERE slot_id = ? AND booked = 0` (`cur.rowcount == 1`) and updates `leads` (`visit_slot`, `status = 'booked'`) in the same atomic transaction.
- **Timezone-aware IST handling (`app/tools.py`, lines 8, 95–116):**
  - Switched `IST` to `ZoneInfo("Asia/Kolkata")`.
  - `_parse_slot_datetime` parses `data/slots.json` datetimes directly with `tzinfo=IST` (without `timezone.utc` conversion), so `10:00` formats as `10:00 AM`.
  - `get_available_slots()` reads from `db.list_slots()` and compares timezone-aware IST slot times against `_now_ist()` (`datetime.now(IST)`), removing `datetime.utcnow()`.

### Regression Tests Added (`tests/test_booking.py`)
Using temporary SQLite databases and mocked `agent.respond`:
1. `test_book_slot_successfully`
2. `test_booking_persists_across_restart_and_db_reinit`
3. `test_existing_bookings_not_overwritten_during_init_db`
4. `test_concurrent_double_booking_allows_only_one_customer`
5. `test_booked_slot_is_not_returned_as_available`
6. `test_unqualified_and_already_booked_leads_cannot_book`
7. `test_invalid_slot_id_rejected_safely`
8. `test_ist_slot_formatting_shows_exact_ist_time`
9. `test_past_slots_excluded_using_ist_clock`
10. `test_webhook_booking_persists_across_restart_without_real_llm`

### Milestone Test Results
Ran `venv/bin/python -m pytest -v` at milestone completion:
- `28 passed` (`10` in `tests/test_booking.py`, `4` in `tests/test_tools.py`, `14` in `tests/test_webhook.py`).

---

## 3. Solar Bill Parsing, System Sizing, Lead Preservation & Lead Qualification Rules

*Addresses README Complaints #4 (`'3k'` / `'₹4,500'` rejected), #5 (kW estimates off), and #6 (first-message details lost).*

### Root Cause
1. **Broken bill parsing (`app/tools.py`, `parse_bill`, starter lines 16–19):** `re.search(r"\d+", str(text))` stopped at commas and ignored `k` suffixes, turning `'3k'` into `3` and `'₹4,500'` into `4` (causing false disqualifications under `MIN_BILL = 1500`).
2. **Truncated system size math (`app/tools.py`, `estimate_system`, starter line 31):** Used integer floor division `bill // 900` instead of `bill / 900` rounded to 1 decimal place (e.g., `3500 // 900 = 3` instead of `3.9` kW).
3. **First-message data loss & invalid overwrites (`app/db.py`, `update_lead` starter lines 57–63; `app/tools.py`, `save_lead_details` starter lines 68–84):**
   - Calling `db.update_lead(phone, **fields)` before `db.get_lead(phone)` on a brand-new customer executed `UPDATE leads ... WHERE phone = ?` against 0 rows, silently dropping first-message details.
   - Passing an unparseable `monthly_bill` (e.g., `"not sure"`) to `save_lead_details` assigned `fields["monthly_bill"] = None`, overwriting an existing valid bill in SQLite with `NULL`.
4. **Incomplete Python qualification checks (`app/tools.py`, `evaluate_lead`, starter lines 87–99; later fixed-day approximation `180 days` / `26 weeks` in `is_timeline_within_6_months`):**
   - Starter `evaluate_lead` only checked `all(lead.get(k) for k in needed)` for `timeline` and only checked 3 negative words for `roof_ownership`, allowing leads with timelines beyond 6 months (e.g., `"next year"`, `"12 months"`) or non-owner terms (e.g., `"tenant"`) to be marked `"qualified"`.
   - Initial timeline helper used a fixed `180 days` / `26 weeks` approximation and lacked target-date parsing (e.g., `"by May 2027"`, `"July 2027"`), which could reject valid durations like `"182 days"` within 6 calendar months (`2026-12-18` → `2027-06-18`).

### Original Behavior & Reproduction
- **Python reproduction against starter `tools.py`:**
  - `tools.parse_bill("3k")` returned `3` and `tools.parse_bill("₹4,500")` returned `4`.
  - `tools.estimate_system("3500")["system_kw"]` returned `3` instead of `3.9`.
  - `tools.save_lead_details("+919800000101", name="Kiran", ...)` on an unseen phone dropped fields because `db.update_lead` ran before `db.get_lead`.
  - `tools.save_lead_details(..., timeline="next year")` returned `"qualified"`.
- **Automated regression tests (`tests/test_qualification.py`):** Cover all bill formats, invalid/ambiguous inputs, system sizing rounding/bounds, first-message persistence, invalid update preservation, all 4 qualification rules, 6-calendar-month boundaries (`182 days`, `26 weeks`), and target-date/ambiguous timeline cases.

### Files Modified
- `app/db.py`
- `app/tools.py`
- `tests/test_qualification.py` (new)
- `FIXES.md`

### Technical Solution
- **Strict bill parser (`app/tools.py`, `parse_bill`, lines 12–69):**
  - Supports `₹4,500`, `4500`, `3k`, `2.5k`, `₹2,500`, `Rs. 3,500`, `1,20,000`, numeric `int`/`float`, and optional space before `k` (`"2.5 k"`).
  - Rejects `None`, booleans, empty strings, `<= 0` / negative numbers, `NaN`/`inf`, non-rupee units (`kw`, `kwh`, `units`), malformed commas (`4,50`), multiple numbers (`3k-4k`, `2000 to 3000`), and unrecognized suffixes (`3m`), returning `None`.
- **Exact system sizing (`app/tools.py`, `calculate_system_kw` & `estimate_system`, lines 77–92):**
  - Computes `round(max(1.0, min(10.0, bill / 900)), 1)` and rounds `price_min` / `price_max` cleanly (`int(round(kw * 55000))`, `int(round(kw * 65000))`).
- **Atomic lead creation & non-destructive updates (`app/db.py`, `get_lead` lines 310–319, `update_lead` lines 335–347; `app/tools.py`, `save_lead_details` lines 130–184):**
  - `db.update_lead` runs inside `_tx(immediate=True)` and ensures the row exists (`INSERT OR IGNORE INTO leads ...`) before running `UPDATE`.
  - `save_lead_details` ignores invalid/empty updates (such as `monthly_bill="not sure"` or blank `name`/`city` or unclear `roof_ownership`/`timeline` when valid data already exists) so valid lead details are preserved, and updates `system_kw` alongside valid `monthly_bill` values.
- **Python-enforced qualification & six-calendar-month timeline (`app/db.py`, `is_roof_owned` lines 429–444, `_today_ist` / `_add_calendar_months` / `_evaluate_target_dates` / `is_timeline_within_6_months` lines 478–622, `_check_booking_eligibility` lines 625–642; `app/tools.py`, `evaluate_lead` lines 187–217):**
  - `evaluate_lead` enforces all 4 rules in Python: roof owned (`is_roof_owned(...) is True`), city in `SERVICE_AREA`, `monthly_bill >= 1500`, and timeline within 6 calendar months (`is_timeline_within_6_months(...) is True`), plus `name`.
  - `is_timeline_within_6_months()` computes an exact 6-calendar-month cutoff (`_add_calendar_months(today, 6)` in `Asia/Kolkata`, with month-end clamping), compares `days`/`weeks` against that cutoff (`182 days` qualifies on `2026-12-18`, `183 days` disqualifies), parses explicit target dates (`"by May 2027"`, `"July 2027"`, `"June 18, 2027"`, `"2027-06-18"`), returns `False` (`"disqualified"`) for valid dates in the past (`"2025-01-01"`, `"15 May 2025"`, `"January 2025"`), and conservatively returns `None` (`"qualifying"`) for invalid or ambiguous dates (such as `"2027-02-30"`, `"May"` without a year, or `"June 2027"` straddling `2027-06-18`).
  - `_check_booking_eligibility` in `app/db.py` enforces all 4 rules inside `book_slot()` as well, preventing booking even if an external write set `status = 'qualified'`.

### Regression Tests Added (`tests/test_qualification.py`)
Using temporary SQLite databases:
- `test_parse_bill_valid_formats` (15 parametrized cases)
- `test_parse_bill_rejects_invalid_and_ambiguous` (24 parametrized cases)
- `test_estimate_system_rounding_and_bounds`
- `test_first_message_creates_lead_and_saves_all_details`
- `test_invalid_updates_preserve_existing_valid_lead_info`
- `test_qualification_valid_service_area_cities` (6 parametrized cases)
- `test_qualification_rejects_outside_service_area`
- `test_qualification_rejects_non_owned_roof` (6 parametrized cases)
- `test_qualification_bill_boundary_1500`
- `test_qualification_timeline_rules_and_6_month_boundary` (20 parametrized cases)
- `test_ai_cannot_mark_unqualified_lead_as_qualified_or_book`
- `test_six_calendar_month_boundary_and_over_180_days`
- `test_target_date_and_ambiguous_timeline_qualification` (16 parametrized cases)
- `test_past_timeline_cannot_book_even_if_status_forced_qualified`

### Milestone Test Results
- At original Milestone 3 completion: `105 passed` (`10` in `tests/test_booking.py`, `77` in `tests/test_qualification.py`, `4` in `tests/test_tools.py`, `14` in `tests/test_webhook.py`).
- After the six-calendar-month timeline update: **133 passed, 0 failed** (`95` in `tests/test_qualification.py`).

---

## 4. AI Agent Reliability (System Prompt Slicing, Multi-Tool Execution, Loop Guard & History Consistency)

*Addresses README Complaints #6 (`'Sorry, something went wrong'` when sending all details in one message) and #7 (forgetting customer name & rules like no discounts in long chats).*

### Root Cause
1. **System prompt dropped in long conversations (`app/agent.py`, `build_messages`, starter lines 14–18):**
   - `messages = [{"role": "system", "content": SYSTEM_PROMPT}] + history` followed by `return messages[-MAX_HISTORY:]` sliced off `messages[0]` (`SYSTEM_PROMPT`) once conversation history reached `MAX_HISTORY` (`12`), causing the agent to forget business rules (e.g., never offering discounts) and earlier customer details such as their name.
2. **Partial tool-call execution (`app/agent.py`, `respond`, starter lines 34–48):**
   - When the model returned multiple `msg.tool_calls` in a single response (e.g., when a customer sent all details at once), `respond()` only executed `msg.tool_calls[0]` and appended one `tool` response while appending *all* `msg.tool_calls` to the assistant message, causing the next LLM API call to fail with HTTP 400 (`"Sorry, something went wrong, please try again."`).
   - Malformed tool JSON arguments or exceptions raised inside a tool were unhandled, crashing the turn instead of returning an error tool payload to the model.
3. **History corruption / duplicate user turns on failure (`app/agent.py`, starter line 22):**
   - `db.add_message(phone, "user", user_text)` ran *before* calling the LLM. If the LLM request failed and the webhook retried, the user message was inserted again, and failed turns left unpaired messages in `messages`.
   - `build_messages()` also did not filter out non-conversational / orphaned `tool` rows if present in SQLite.

### Original Behavior & Reproduction
- **Python reproduction against starter `agent.py`:** After inserting 12+ messages via `db.add_message`, `agent.build_messages(phone)[0]["role"]` was `"user"`/`"assistant"` instead of `"system"`. When a mocked LLM response returned 2+ parallel `tool_calls`, `agent.respond` only appended one `role: "tool"` message, causing the OpenAI/Groq API to reject the next turn with HTTP 400 and triggering `app/main.py`'s `"Sorry, something went wrong, please try again."` fallback.
- **Automated regression tests (`tests/test_agent.py`):** Cover long-chat prompt retention, name retention, parallel tool calls, unknown/failing/malformed tool calls, iteration limits, orphaned tool-row filtering, and failed-LLM retry history consistency.

### Files Modified
- `app/config.py`
- `app/db.py`
- `app/agent.py`
- `tests/test_agent.py` (new)
- `FIXES.md`

### Technical Solution
- **System prompt & lead memory preservation (`app/agent.py`, `_format_lead_context` lines 22–43, `build_messages` lines 46–57):**
  - `build_messages()` now filters `db.get_history(phone)` to valid `user`/`assistant` messages, slices `conv_history[-MAX_HISTORY:]` only, and always keeps the `system` prompt at index `0`.
  - Appends an authoritative `[Known customer record]` summary from `db.get_existing_lead(phone)` when lead fields exist so long conversations never forget the customer's name or current qualification state.
- **Complete multi-tool-call execution (`app/agent.py`, `_serialize_tool_call` lines 60–70, `_execute_tool_call` lines 73–104, `respond` lines 133–150):**
  - Appends the assistant message with all `tool_calls` first, then iterates over **every** `call` in `msg.tool_calls`, safely parses JSON arguments, executes `tools.run_tool(...)` inside `try/except`, and appends a matching `{"role": "tool", "tool_call_id": call.id, "content": json.dumps(result)}` message for every tool call (including unknown tools, malformed JSON, or tool exceptions).
- **Configurable iteration cap (`app/config.py`, `MAX_AGENT_ITERATIONS` line 15; `app/agent.py`, lines 111–162):**
  - Bounds the tool loop to `MAX_AGENT_ITERATIONS` (default `5`), logs a warning without exposing secrets if reached, and returns `FALLBACK_REPLY`.
- **Atomic conversation turn persistence (`app/db.py`, `get_existing_lead` lines 303–307, `add_conversation_turn` lines 364–381; `app/agent.py`, lines 152–162):**
  - Keeps `user_text` and intermediate `tool_calls`/`tool` messages in memory during the loop and persists the `(user, assistant)` pair atomically via `db.add_conversation_turn()` only when a final reply (or fallback) is produced—preventing duplicate user turns or orphaned tool calls if an LLM call fails.

### Regression Tests Added (`tests/test_agent.py`)
Using temporary SQLite databases and mocked LLM responses:
1. `test_build_messages_preserves_system_prompt_when_history_exceeds_max`
2. `test_build_messages_empty_history_and_long_chat_name_retention`
3. `test_multiple_tool_calls_all_executed_with_matching_ids`
4. `test_unknown_tool_and_tool_exceptions_handled_safely`
5. `test_max_iterations_limit_stops_loop_and_persists_clean_history`
6. `test_history_ordering_and_orphaned_tool_messages_filtered`
7. `test_failed_ai_response_does_not_corrupt_or_duplicate_history`
8. `test_agent_cannot_bypass_python_booking_and_qualification_rules`

### Milestone Test Results
Ran `venv/bin/python -m pytest -v` at milestone completion:
- `113 passed`, `0 failed` (`8` in `tests/test_agent.py`, `10` in `tests/test_booking.py`, `77` in `tests/test_qualification.py`, `4` in `tests/test_tools.py`, `14` in `tests/test_webhook.py`).

---

## 5. Unsupported Booking Confirmation Claims (Rescheduling & Uncollected Address)

*Additional issue discovered during live Groq API testing.*

### Root Cause
- `SYSTEM_PROMPT` in `app/prompts.py` (previously lines 11–18), which `app/agent.py` passes as the system message in `build_messages()` (lines 46–57), prohibited inventing prices, discounts, subsidy amounts, or slots, but did not forbid promising unsupported backend features (rescheduling a booked visit) or claiming a technician would visit a specific address.
- Because `app/tools.py` only collects `name`, `city`, `roof_ownership`, `monthly_bill`, and `timeline` (never a street address) and has no rescheduling tool, the live Groq model filled in generic confirmation phrases (`"If you need to reschedule, just let me know."` and `"Our technician will meet you at your address."`) that were unsupported by the backend and `data/faq.md`.

### Original Behavior & Reproduction
1. **Live API reproduction:**
   - Start the server (`uvicorn app.main:app`) with a valid `LLM_API_KEY` in `.env` and chat as a qualified customer via `python scripts/chat.py +919800000001` (or `POST /webhook/message`), provide all qualifying details, and request to book an available slot (e.g., `S1` or `S5`).
   - Before the fix, after `book_site_visit` succeeded, the model's confirmation reply included unsupported promises such as `"If you need to reschedule, just let me know."` and `"Our technician will meet you at your address."`.
2. **Automated reproduction (`tests/test_agent.py`):**
   - `test_system_prompt_forbids_rescheduling_and_uncollected_address_claims`
   - `test_booking_turn_passes_unsupported_claim_guardrails_and_preserves_tools`
   - **Expected failure before the fix (by inspection of pre-fix `app/prompts.py`):** Both tests assert strings in `SYSTEM_PROMPT` that were absent before the edit to `app/prompts.py`.
   - **Passing behavior after the fix:** `build_messages()` retains the new guardrails even across long conversations (`MAX_HISTORY` trimming), only `city` (never `address`) appears in the known customer record, `TOOL_SCHEMAS` remains unchanged without reschedule/address fields, and every LLM turn receives the explicit prohibition rules.

### Relevant Source Files
- `app/prompts.py` (modified — lines 15–17)
- `app/agent.py` (inspected — `build_messages`, lines 46–57; `_format_lead_context`, lines 22–43)
- `app/tools.py` (inspected — `TOOL_SCHEMAS`, `save_lead_details`, `book_site_visit`)
- `data/faq.md` (inspected — verified supported facts)
- `tests/test_agent.py` (modified — added regression tests)
- `FIXES.md` (modified)

### Technical Solution
- Updated `SYSTEM_PROMPT` in `app/prompts.py` (lines 15–17) to explicitly instruct the assistant:
  - Never promise or offer to reschedule an appointment (direct customers to `handoff_to_human` instead if they ask to change a booked visit).
  - Never claim a technician or team will visit or meet at a specific address (since street addresses are not collected or stored; only `city` is recorded).
  - Only state facts and make promises explicitly supported by the available tools and `data/faq.md`.
- Kept the API contract, backend tools, database schema, and `app/agent.py` orchestration unchanged without adding rescheduling or address-collection functionality.

### Regression Tests Added (`tests/test_agent.py`)
1. `test_system_prompt_forbids_rescheduling_and_uncollected_address_claims`
2. `test_booking_turn_passes_unsupported_claim_guardrails_and_preserves_tools`

### Final Complete Test Suite Results
Ran `venv/bin/python -m pytest -v`:
- **133 passed, 0 failed** (`10` in `tests/test_agent.py`, `10` in `tests/test_booking.py`, `95` in `tests/test_qualification.py`, `4` in `tests/test_tools.py`, `14` in `tests/test_webhook.py`).
