# SunNest Solar: WhatsApp lead agent (take-home test)

## The situation

SunNest Solar (a fictional company) installs rooftop solar for homes in Gujarat. A developer who has since left built this WhatsApp agent. It qualifies leads and books free site visits. It is live, and the sales team is unhappy with it.

You are taking it over. Your job is to make it reliable and deploy it. You have 4 hours from when you receive this.

This is not a "build from scratch" test. Read the code, run it, reproduce the problems, and fix their real causes.

## What the sales team reported

These are copied from their messages. They describe symptoms, not causes. Some reports may come from more than one cause, and one cause may explain more than one report.

1. "A few customers got the same WhatsApp reply twice. On Monday two different customers were both booked into the Wednesday 10 AM visit."
2. "After the server was restarted yesterday, slots that were already booked were offered to new customers again."
3. "A customer was told her visit is at 3:30 PM, but our calendar says 10 AM."
4. "People who write their bill like '3k' or '₹4,500' are being rejected as low-bill customers."
5. "Sales says the kW numbers the agent quotes look a bit off for some bills."
6. "When a customer sends all their details in one message, the agent often replies 'Sorry, something went wrong'. Sometimes details from a customer's very first message are not saved at all."
7. "In long chats the agent forgets the customer's name, and once it agreed to a discount."

The existing tests in `tests/` all pass. That should tell you something about the tests.

## Business rules (these are correct)

- Service area: Ahmedabad, Gandhinagar, Vadodara, Surat, Rajkot.
- Qualified = owns the roof AND is in the service area AND monthly bill is Rs 1,500 or more AND wants to install within 6 months.
- System size in kW = monthly bill / 900, rounded to 1 decimal, minimum 1 kW, maximum 10 kW.
- Price = Rs 55,000 to Rs 65,000 per kW before subsidy.
- Site visit slot times in `data/slots.json` are Indian Standard Time.
- The agent may only state facts from `data/faq.md`. No invented discounts, subsidy amounts or slots.

## Run it locally

```bash
cp .env.example .env        # add any OpenAI-compatible key (Groq and Gemini have free tiers, or use Ollama locally)
pip install -r requirements.txt
uvicorn app.main:app --reload
python scripts/chat.py +919800000001   # chat with it in your terminal
```

Or with Docker: `docker build -t sunnest . && docker run --env-file .env -p 10000:10000 sunnest`

## API contract (do not change it, we test against it)

- `POST /webhook/message` with `{"message_id", "from", "text", "timestamp"}` returns `{"reply", "lead_status"}`. The same `message_id` can be delivered more than once and must be handled only once.
- `GET /leads` returns all leads.
- `GET /leads/{phone}` returns `{"lead": {...}, "messages": [{"role", "content"}, ...]}`.

You may add endpoints.

## What to do

### Part 1: Fix it (required)

Fix the real causes of every report above. Do not rewrite the project from scratch.

Write `FIXES.md` with one short section per problem you found:
- the root cause, in one or two lines, pointing to the file and line
- how you reproduced it (the exact command, request or test)
- what you changed and why that is the right fix, not just a patch over the symptom
- a test that fails before your fix and passes after it

If you find problems that are not in the reports, fix them too and say how you found them.

### Part 2: Deploy (required)

Deploy the service to a public HTTPS URL. Render, Railway, Fly.io, a small cloud instance, or a tunnel from your own machine (ngrok, Cloudflare Tunnel) are all fine. Keep it running for 24 hours after you submit. We will run our own tests against it.

### Bonus: Voice channel (optional, only if you have time left)

Customers should also be able to talk to the same agent by voice. If you finish Parts 1 and 2 early, add a voice channel that reuses the same agent logic, tools and database (a lead qualified on voice shows up in `GET /leads`, and a slot booked on WhatsApp is not offered again on a call). Any stack is fine: VAPI, Retell, LiveKit, Pipecat, or your own STT, LLM and TTS. A browser call link is fine. If you skip it, be ready to explain in the next round how you would build it and where the latency would go.

## How to submit

Within 4 hours of receiving this, send:
1. A Git repo link. Start with this code as your first commit and commit as you go, so we can see how your work progressed.
2. Your deployed base URL (and your voice call link if you did the bonus).
3. `FIXES.md` (and a short `VOICE.md` if you did the bonus).
4. An AI usage log: which AI tools you used, a few of the prompts you gave them, and the places where the AI was wrong and how you caught it.

Use AI coding tools as much as you like; we use them every day. In the next round you will walk us through your fixes without them, then extend your system live while sharing your screen.
