# Missed-Call AI Responder — starter template

A working demo of the "never miss a lead" offer: incoming calls get forwarded
to the real business phone; if unanswered, the caller gets an instant text;
replies are handled by an AI assistant that tries to capture their need and
get them to a booked appointment.

## What's in here
- `app.py` — the Flask server (3 webhooks: `/voice`, `/voice/status`, `/sms`)
- `requirements.txt` — Python dependencies
- `.env.example` — the environment variables you need to set
- `Procfile` — tells Render/Railway how to run it
- `events.log` — created automatically; every call/text gets logged here,
  useful for screenshotting proof when you demo this to a prospect

## 1. Get the accounts you need
- **Twilio**: sign up at twilio.com, buy a phone number with Voice + SMS.
  Free trial credit covers testing.
- **Anthropic API key**: console.anthropic.com → API Keys. (You can swap in
  OpenAI instead if you prefer — just change the `ai_reply` function.)

## 2. Run it locally first
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # then fill in real values
export $(cat .env | xargs)   # loads env vars into your shell (mac/linux)
python app.py
```
It'll start on `http://localhost:5000`. Twilio can't reach localhost
directly, so for local testing use a tunnel tool like `ngrok http 5000` and
use the ngrok URL as your `PUBLIC_BASE_URL` and in the Twilio webhook config
below.

## 3. Deploy it somewhere public (so Twilio can reach it)
Easiest free options: **Render.com** or **Railway.app**.
- Push this folder to a GitHub repo
- Create a new "Web Service" on Render, connect the repo
- Add all the variables from `.env.example` as environment variables in
  Render's dashboard (use your real values)
- Once deployed, copy the live URL (e.g. `https://missed-call-demo.onrender.com`)
  and set it as `PUBLIC_BASE_URL` in the environment variables too, then
  redeploy

## 4. Point your Twilio number at it
In the Twilio console → Phone Numbers → your number → **Voice & Fax**:
- "A call comes in" → Webhook → `https://your-app-url/voice` → HTTP POST

Under **Messaging**:
- "A message comes in" → Webhook → `https://your-app-url/sms` → HTTP POST

## 5. Test it
- Call your Twilio number from your own cell phone, let it ring out (don't
  answer on the `FORWARD_TO` phone) — you should get a text within seconds.
- Reply to that text — the AI should respond and start asking what you need.
- Check `events.log` on the server to see everything that happened.

## What to harden before using this on a real client's number
This is a demo-grade template — enough to prove the concept and get your
first pilot client, not a production system yet. Before relying on it:
- **Persistence**: conversation history is stored in memory (`CONVERSATIONS`
  dict) and resets if the server restarts — move to a real database
  (SQLite/Postgres) once you have a paying client.
- **Calendar booking**: the AI currently just *talks about* booking, it
  doesn't create a real calendar event. Add Google Calendar API (or a
  Zapier/Make webhook) in `ai_reply`/`sms` once the AI detects a confirmed
  time, to actually create the appointment.
- **Security**: verify Twilio's request signature on incoming webhooks
  (`twilio.request_validator`) so random people can't hit your endpoints
  and fake calls/texts.
- **Error handling**: wrap the Anthropic/Twilio calls in try/except so a
  single API hiccup doesn't break the flow for a real customer.
- **Opt-out handling**: add STOP/unsubscribe handling for SMS compliance
  before texting real customers at any volume.

## Customizing for a specific business
Change `BUSINESS_NAME`, `BUSINESS_TRADE`, and the `SYSTEM_PROMPT` text in
`app.py` to match whoever you're pitching — that's the whole "demo" step:
same code, different business framing.

## Per-client texting registration (A2P 10DLC)
US carriers block business texts from numbers that aren't registered. Each
client needs its own registration (a secondary customer profile, a brand and
a campaign under your ColdFront account), so the app can do it for them.
It is **off by default**; nothing changes until you turn it on.

How it works once on:
1. The client pays through Stripe. The app gives them their own number, puts
   their Stripe trial on hold, and texts them a link to a short form
   (legal business name, EIN, address, contact person).
2. When they submit it, the app files their profile, brand and campaign with
   Twilio in the background and checks back every few minutes.
3. While that's pending, the number answers calls but **sends no texts** and
   doesn't answer inbound texts. Scheduled texts wait.
4. When the campaign is approved, the number moves into its own Messaging
   Service, texting switches on, and the 7-day trial starts that day. You and
   the client both get a text.
5. Status for every client is at `/admin/registrations` (same login as
   `/admin/clients`). Anything that gets rejected or stuck shows there, and
   you get a text.

Settings (Render environment variables):
- `A2P_ISV_ENABLED=1` turns it on.
- `TWILIO_PRIMARY_CUSTOMER_PROFILE_SID` is your own approved Primary Customer
  Profile (starts with `BU`, Twilio Console > Trust Hub > Customer Profiles).
- `A2P_ISV_EMAIL` is the email Twilio uses for brand and profile notices.
- `PUBLIC_BASE_URL` must already be set (used for the form link and the
  per-client SMS privacy/terms pages carriers check).
- Optional: `A2P_BRAND_TIER` (`low_volume`, default, or `standard`),
  `A2P_CAMPAIGN_USECASE` (`LOW_VOLUME`, default), `A2P_TRIAL_HOLD_DAYS` (30),
  `A2P_STUCK_ALERT_DAYS` (10).

Twilio fees per client (charged to your Twilio account when the step runs):
- Brand: $4.50 one-time (low volume) or $46 (standard, includes vetting).
  Charged even if the brand is later rejected.
- Campaign: $15 vetting fee per submission, then $1.50/month (low volume
  mixed) or $10/month (standard).
