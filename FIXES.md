# Fixes

## 1. Duplicate WhatsApp Message Processing & Non-Persistent Idempotency

### Root Cause
1. **In-memory deduplication:** Initially, `app/main.py` tracked seen `message_id` values in an in-memory Python `set()` (`_seen_message_ids`), which did not survive restarts or share state across multiple workers, returned `{"reply": None, "duplicate": True}` instead of the saved reply and `lead_status`, and added `message_id` after `agent.respond()` finished (leaving a concurrency race window).
2. **Unsafe fixed 120s timeout recovery:** Using a fixed `PROCESSING_TIMEOUT_SECONDS = 120` without lease renewal or ownership fencing meant a slow AI request taking longer than 120 seconds could be reclaimed by a second request while the first worker was still running—allowing concurrent duplicate execution and letting the older worker overwrite a newer worker's state.
3. **Unfenced state transitions & unguarded failure cleanup:** `complete_message` and `mark_message_failed` updated rows by `message_id` without checking an attempt-specific fencing token (`processing_token`), and the exception handler in `app/main.py` did not guard against secondary database failures when calling `mark_message_failed` or `get_lead_status`.

### Original Behavior & Reproduction
- Sending the same `message_id` to `POST /webhook/message` returned `{"reply": null, "duplicate": true}` on the same worker and re-ran `agent.respond` after restarts or across workers.
- A slow request taking longer than a fixed timeout without active lease renewal could be reclaimed mid-flight, and an un-fenced stale worker could overwrite a newer worker's result.
- Automated reproduction: in `tests/test_webhook.py`, `test_active_processing_after_120s_not_reclaimed`, `test_slow_ai_response_renews_lease_and_blocks_duplicate`, `test_stale_worker_cannot_overwrite_or_fail_newer_attempt`, `test_slow_stale_webhook_does_not_overwrite_newer_worker`, and `test_db_failure_during_mark_message_failed_logs_both_and_returns_500`.

### Files Modified
- `app/db.py`
- `app/main.py`
- `tests/test_webhook.py`
- `FIXES.md`

### Technical Solution
- **Persistent fenced lease schema (`app/db.py`, `init_db`, lines 43–91):**
  - Added `processed_messages` with `message_id TEXT PRIMARY KEY`, `phone`, `reply`, `lead_status`, `status` (`'processing' | 'completed' | 'failed'`), `processing_token`, `lease_expires_at`, `created_at`, and `updated_at` (plus `ALTER TABLE` migration for existing DBs lacking the lease columns).
  - Enabled SQLite WAL mode (`PRAGMA journal_mode = WAL`) and `PRAGMA busy_timeout = 10000`.
- **Atomic claim & renewable lease (`app/db.py`, `claim_message` lines 135–181, `renew_message_lease` lines 184–200; `app/main.py`, `_LeaseRenewer` lines 15–57):**
  - `claim_message` uses a short `BEGIN IMMEDIATE` transaction (committed and closed before calling `agent.respond`) to generate a unique `processing_token` (`uuid.uuid4().hex`) and set `lease_expires_at` using `PROCESSING_LEASE_SECONDS` (default `300` seconds, configurable via env).
  - Active `'processing'` rows with `lease_expires_at > now` return `{"action": "in_progress"}` so `POST /webhook/message` responds with HTTP `503` and `{"reply", "lead_status"}`.
  - While `agent.respond` executes, `_LeaseRenewer` periodically renews `lease_expires_at` on a daemon thread (`LEASE_RENEWAL_INTERVAL_SECONDS`, default `30` seconds) so slow active requests (>120s) are never reclaimed prematurely, while abandoned records from crashed workers expire safely once renewal stops.
- **Token-fenced state transitions (`app/db.py`, `complete_message` lines 203–226, `mark_message_failed` lines 229–250):**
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

### Test Results
Ran `venv/bin/python -m pytest -v`:
- `18 passed` (`4` in `tests/test_tools.py`, `14` in `tests/test_webhook.py`).

---

## 2. Non-Persistent Site Visit Bookings, Double-Booking Race, Missing Eligibility Checks & IST Offset Bug

### Root Cause
1. **In-memory slot state & double bookings:** Previously, `app/tools.py` loaded `SLOTS` into a per-process in-memory list (`SLOTS = json.loads(SLOTS_FILE.read_text())`) at startup and `book_site_visit` only mutated `s["booked"] = True` in memory. Bookings vanished on restart, and concurrent requests or multiple workers (`--workers 2`) could both book the same slot.
2. **Missing Python-side booking eligibility validation:** `book_site_visit` did not check whether the lead existed, whether the lead was `qualified` under the business rules, or whether the customer already had a booked visit.
3. **UTC vs IST timezone bugs:** `format_slot` in `app/tools.py` treated naive IST slot times from `data/slots.json` as UTC (`dt.replace(tzinfo=timezone.utc).astimezone(IST)`), shifting `10:00 AM` to `03:30 PM`, and `get_available_slots` compared naive IST slot times against deprecated `datetime.utcnow()`.

### Original Behavior & Reproduction
- Booking slot `S1` returned `"Monday 21 December, 03:30 PM"` instead of `"Monday 21 December, 10:00 AM"`.
- Re-initializing/restarting the app reset `S1` back to unbooked in `get_available_slots()`.
- Two concurrent calls to `book_site_visit` or calls from an unqualified/unknown lead could succeed without DB locking or Python validation.
- Automated reproduction: `tests/test_booking.py` covers all 10 scenarios (`test_book_slot_successfully`, `test_booking_persists_across_restart_and_db_reinit`, `test_existing_bookings_not_overwritten_during_init_db`, `test_concurrent_double_booking_allows_only_one_customer`, `test_booked_slot_is_not_returned_as_available`, `test_unqualified_and_already_booked_leads_cannot_book`, `test_invalid_slot_id_rejected_safely`, `test_ist_slot_formatting_shows_exact_ist_time`, `test_past_slots_excluded_using_ist_clock`, `test_webhook_booking_persists_across_restart_without_real_llm`).

### Files Modified
- `app/db.py`
- `app/tools.py`
- `tests/test_booking.py` (new)
- `FIXES.md`

### Technical Solution
- **Persistent SQLite `slots` table & safe seeding (`app/db.py`, `init_db` lines 45–104, `seed_slots` lines 107–118, `_ensure_slots_initialized` lines 121–130):**
  - Added `slots` (`slot_id TEXT PRIMARY KEY`, `datetime TEXT NOT NULL`, `booked INTEGER NOT NULL DEFAULT 0 CHECK (booked IN (0, 1))`, `booked_by TEXT`, `booked_at TEXT`) plus unique partial index `idx_slots_booked_by` on `booked_by WHERE booked_by IS NOT NULL`.
  - `seed_slots()` seeds from `data/slots.json` using `INSERT OR IGNORE`, ensuring restarts or re-initialization never overwrite existing bookings.
- **Atomic booking & Python eligibility validation (`app/db.py`, `_check_booking_eligibility` lines 363–377, `book_slot` lines 380–430; `app/tools.py`, `book_site_visit` lines 60–68):**
  - Removed the in-memory `SLOTS` list from `app/tools.py`.
  - `db.book_slot()` runs a short `BEGIN IMMEDIATE` transaction that verifies: (1) lead exists, (2) lead is not already booked, (3) lead `status == "qualified"` with no violating `city`, `roof_ownership`, or `monthly_bill` values, and (4) the requested `slot_id` exists and has `booked = 0`.
  - Executes `UPDATE slots SET booked = 1, booked_by = ?, booked_at = ? WHERE slot_id = ? AND booked = 0` (`cur.rowcount == 1`) and updates `leads` (`visit_slot`, `status = 'booked'`) in the same atomic transaction.
- **Timezone-aware IST handling (`app/tools.py`, lines 8, 36–57):**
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

### Complete Test Suite Results
Ran `venv/bin/python -m pytest -v`:
- `28 passed` (`10` in `tests/test_booking.py`, `4` in `tests/test_tools.py`, `14` in `tests/test_webhook.py`).

---

## 3. Solar Bill Parsing, System Sizing, Lead Preservation & Lead Qualification Rules

### Root Cause
1. **Broken bill parsing (`app/tools.py`, `parse_bill`, previously lines 11–14):** `re.search(r"\d+", str(text))` stopped at commas and ignored `k` suffixes, turning `'3k'` into `3` and `'₹4,500'` into `4` (causing false disqualifications under `MIN_BILL = 1500`).
2. **Truncated system size math (`app/tools.py`, `estimate_system`, previously line 26):** Used integer floor division `bill // 900` instead of `bill / 900` rounded to 1 decimal place (e.g. `3500 // 900 = 3` instead of `3.9` kW).
3. **First-message data loss & invalid overwrites (`app/db.py`, `update_lead` previously lines 312–318; `app/tools.py`, `save_lead_details` previously lines 71–87):**
   - Calling `db.update_lead(phone, **fields)` before `db.get_lead(phone)` on a brand-new customer executed `UPDATE leads ... WHERE phone = ?` against 0 rows, silently dropping first-message details.
   - Passing an unparseable `monthly_bill` (e.g. `"not sure"`) to `save_lead_details` assigned `fields["monthly_bill"] = None`, overwriting an existing valid bill in SQLite with `NULL`.
4. **Incomplete Python qualification checks (`app/tools.py`, `evaluate_lead`, previously lines 90–102):** Only checked `all(lead.get(k) for k in needed)` for `timeline` and only checked 3 negative words for `roof_ownership`, allowing leads with timelines beyond 6 months (e.g., `"next year"`, `"12 months"`) or non-owner terms (e.g., `"tenant"`) to be marked `"qualified"`.

### Original Behavior & Reproduction
- `tools.parse_bill("3k")` returned `3`; `tools.parse_bill("₹4,500")` returned `4`.
- `tools.estimate_system("3500")["system_kw"]` returned `3` instead of `3.9`.
- `tools.save_lead_details("+919800000101", name="Kiran", ...)` on a new phone left fields unsaved when `update_lead` ran before row creation, and a subsequent `monthly_bill="not sure"` erased an existing `4500` bill.
- `tools.save_lead_details(..., timeline="next year")` returned `"qualified"` instead of `"disqualified"`.
- Automated reproduction: `tests/test_qualification.py` reproduces and tests all bill formats, invalid/ambiguous inputs, system sizing rounding/bounds, first-message persistence, invalid update preservation, and all 4 qualification rules + boundary cases.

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
- **Atomic lead creation & non-destructive updates (`app/db.py`, `get_lead` lines 301–310, `update_lead` lines 326–338; `app/tools.py`, `save_lead_details` lines 130–184):**
  - `db.update_lead` runs inside `_tx(immediate=True)` and ensures the row exists (`INSERT OR IGNORE INTO leads ...`) before running `UPDATE`.
  - `save_lead_details` ignores invalid/empty updates (such as `monthly_bill="not sure"` or blank `name`/`city` or unclear `roof_ownership`/`timeline` when valid data already exists) so valid lead details are preserved, and updates `system_kw` alongside valid `monthly_bill` values.
- **Python-enforced qualification (`app/db.py`, `is_roof_owned` lines 399–414, `is_timeline_within_6_months` lines 417–463, `_check_booking_eligibility` lines 466–483; `app/tools.py`, `evaluate_lead` lines 187–217):**
  - `evaluate_lead` enforces all 4 rules in Python: roof owned (`is_roof_owned(...) is True`), city in `SERVICE_AREA`, `monthly_bill >= 1500`, and timeline within 6 months (`is_timeline_within_6_months(...) is True`, accepting `<= 6 months` / `<= 26 weeks` / `<= 180 days` and rejecting `> 6 months`, `6+ months`, `next year`, `1 year`, etc.), plus `name`.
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

### Complete Test Suite Results
Ran `venv/bin/python -m pytest -q`:
- `105 passed` (`10` in `tests/test_booking.py`, `77` in `tests/test_qualification.py`, `4` in `tests/test_tools.py`, `14` in `tests/test_webhook.py`).

---

## 4. AI Agent Reliability (System Prompt Slicing, Multi-Tool Execution, Loop Guard & History Consistency)

### Root Cause
1. **System prompt dropped in long conversations (`app/agent.py`, `build_messages`, previously lines 14–18):**
   - `messages = [{"role": "system", "content": SYSTEM_PROMPT}] + history` followed by `return messages[-MAX_HISTORY:]` sliced off `messages[0]` (`SYSTEM_PROMPT`) once conversation history reached `MAX_HISTORY` (`12`), causing the agent to forget business rules (e.g., never offering discounts) and earlier customer details such as their name.
2. **Partial tool-call execution (`app/agent.py`, `respond`, previously lines 34–48):**
   - When the model returned multiple `msg.tool_calls` in a single response (e.g., when a customer sent all details at once), `respond()` only executed `msg.tool_calls[0]` and appended one `tool` response while appending *all* `msg.tool_calls` to the assistant message, causing the next LLM API call to fail with HTTP 400 (`"Sorry, something went wrong, please try again."`).
   - Malformed tool JSON arguments or exceptions raised inside a tool were unhandled, crashing the turn instead of returning an error tool payload to the model.
3. **History corruption / duplicate user turns on failure (`app/agent.py`, previously line 22):**
   - `db.add_message(phone, "user", user_text)` ran *before* calling the LLM. If the LLM request failed and the webhook retried, the user message was inserted again, and failed turns left unpaired messages in `messages`.
   - `build_messages()` also did not filter out non-conversational / orphaned `tool` rows if present in SQLite.

### Original Behavior & Reproduction
- When `len(history) >= MAX_HISTORY`, `build_messages(phone)[0]` was a `user`/`assistant` message instead of `SYSTEM_PROMPT`.
- Sending a message that triggered 2+ parallel tool calls raised an API error because `tool_calls[1:]` lacked corresponding `role: "tool"` messages.
- Automated reproduction: `tests/test_agent.py` reproduces long-chat prompt retention, parallel tool calls, unknown/failing/malformed tool calls, iteration limits, orphaned tool-row filtering, and failed-LLM retry history consistency.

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
- **Atomic conversation turn persistence (`app/db.py`, `get_existing_lead` lines 301–305, `add_conversation_turn` lines 362–379; `app/agent.py`, lines 152–162):**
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

### Complete Test Suite Results
Ran `venv/bin/python -m pytest -v`:
- `113 passed`, `0 failed` (`8` in `tests/test_agent.py`, `10` in `tests/test_booking.py`, `77` in `tests/test_qualification.py`, `4` in `tests/test_tools.py`, `14` in `tests/test_webhook.py`).

---

## 5. Unsupported Booking Confirmation Claims (Rescheduling & Uncollected Address)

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
   - **Expected failure before the fix:** Both tests fail on assertions checking that `SYSTEM_PROMPT` (and the system messages sent during `agent.respond()`) explicitly forbid rescheduling offers and address-visit claims, because those rules were absent from `app/prompts.py`.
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

### Complete Test Suite Results
Ran `venv/bin/python -m pytest -v`:
- `115 passed`, `0 failed` (`10` in `tests/test_agent.py`, `10` in `tests/test_booking.py`, `77` in `tests/test_qualification.py`, `4` in `tests/test_tools.py`, `14` in `tests/test_webhook.py`).
