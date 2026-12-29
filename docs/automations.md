# Automations

Everything here ships **off**. Each switch is a Render environment variable;
set it to `1` to turn that piece on. `/admin/automations` shows every switch
and where each client stands.

## 1. Self-serve onboarding (forwarding + texting registration)

`AUTO_FORWARDING_ENABLED=1`

After a payment, the onboarding texts already buy the client a number. With
this on:

1. The client replies with their phone company and gets the exact code:
   Verizon family `*71` + number, AT&T/T-Mobile family `**61*1` + number + `#`,
   business VoIP (RingCentral, Grasshopper, Ooma...) gets settings steps.
2. They reply **DONE**. The app calls their business line from the main
   ColdFront number. They let it ring; their carrier forwards it to the
   ColdFront number, and the app recognises its own test call.
3. Pass: client is marked live, both of you get a text.
   Fail (no forwarded call within ~2.5 minutes): they're asked to re-check and
   reply DONE again, and you get an alert. **HELP** at any point texts you.

`AUTO_REGISTRATION_ENABLED=1` (Twilio charges brand and campaign fees per client)

Needs `TWILIO_PRIMARY_CUSTOMER_PROFILE_SID` (ColdFront's approved primary
profile, starts with BU) and optionally `ISV_EMAIL`.

The client gets a one-time link to a 3-minute form (legal name, EIN, address,
their name and title). They tick the authorization box themselves. The app
then files their secondary customer profile, A2P trust product, brand, and a
LOW_VOLUME campaign whose opt-in text matches the real "press 1" call flow,
and moves their number onto their own messaging service once it's verified.
The EIN goes straight to Twilio and is never saved in the database or logs.

## 2. Secret-shopper hook

The VA logs every call at `/va` (separate login: `VA_USERNAME` /
`VA_PASSWORD`). From the **first** call to each shop, made on a weekday
between 8 AM and 5 PM shop time, that didn't reach a person, the app writes
an honest opener:

> We called your line Tuesday at 2:14 PM and it went to voicemail.

If a person answered, the line is blank, so the email uses its normal opener.

- Merge field: `{{secret_shopper_line}}`. Put it on its own first line of each
  template, above the normal opener, so a blank value just drops out.
- Download for Instantly or `send_campaign.py`: `/admin/secret-shopper.csv`
  (columns `phone, business, email, first_call_result, secret_shopper_line`).
- Full log: `/admin/va-calls` and `/admin/va-calls.csv`.

The VA says who they are on every call and never poses as a customer.

## 3. Reply bot

`REPLY_BOT_ENABLED=1`, plus `INSTANTLY_WEBHOOK_TOKEN` (any long random
string), `INSTANTLY_API_KEY`, `CALENDLY_URL`, `LAUNCH_OFFER_URL`.

In Instantly, add a webhook for **reply received** pointing to
`https://<your Render URL>/webhooks/instantly?token=<INSTANTLY_WEBHOOK_TOKEN>`.

Each reply is sorted by Claude. Interested replies get a drafted answer with
the launch-offer and Calendly links and you get a text; questions get a
drafted answer; unsubscribes and "not interested" go on the email
unsubscribe list. Review and send drafts at `/admin/replies`.
`REPLY_BOT_AUTOSEND=1` also sends the interested reply straight away
(questions are never sent without you).

## 4. Lead pulls and daily sends on the server

`OUTREACH_LEAD_PULL_ENABLED=1` (needs `GOOGLE_PLACES_API_KEY`; Places bills
past its free tier): weekdays at 7 AM Eastern, pulls up to
`OUTREACH_PULL_PER_DAY` (default 60) new shops across `OUTREACH_METROS`
(default `Atlanta, GA; Jacksonville, FL; Tampa, FL; Orlando, FL; Charlotte, NC`)
and finds the contact email published on each shop's own site. Trades come
from `OUTREACH_TRADES` as `tag=Places search` pairs (default
`hvac=HVAC contractor; plumbing=plumber`); the day's pull is split evenly
between them and every lead is tagged with its trade. The VA's list
of shops to call is at `/va/call-list`.

`OUTREACH_SEND_ENABLED=1` (needs `INSTANTLY_API_KEY`, `INSTANTLY_CAMPAIGN_ID`):
weekdays at 8 AM Eastern, adds up to `OUTREACH_DAILY_CAP` (default 30) leads to
the Instantly campaign, which does the actual sending, follow-ups and
unsubscribe link. Each trade sends from its own campaign so the wording fits:
`INSTANTLY_CAMPAIGN_ID` is HVAC, `INSTANTLY_CAMPAIGN_ID_PLUMBING` is plumbing
(any trade: `INSTANTLY_CAMPAIGN_ID_<TRADE>`). A trade with no campaign set
just waits; its leads are never put in another trade's campaign. The daily cap
is split evenly between trades that have a campaign. Each lead carries
`secret_shopper_line`, `city` and `trade`. A lead
waits up to `OUTREACH_VA_WAIT_DAYS` (default 3) for the VA's call, and at least
an hour after it. Unsubscribed, do-not-call and wrong-number leads are skipped.
Import leads from the Mac scripts as a CSV at `/admin/outreach` (optional `trade` column, default `hvac`).

## 5. Proof engine

`/admin/proof` (always on, read-only) shows each client's missed calls caught,
callers texted back, leads and jobs booked since they went live, with a
**Draft case study** button that writes one from those numbers only.

`PROOF_REVIEW_ASK_ENABLED=1` (needs `COLDFRONT_REVIEW_LINK`): once, between
day 30 and day 60, on a weekday 10 AM to 5 PM their time, every client gets a
text with their first-month numbers asking for a Google review. Every client
is asked, not only happy ones, which is what Google's review rules require.

## 6. Forwarding watchdog

`WATCHDOG_ENABLED=1`: if a call-forwarding client who had at least 2 forwarded
calls in the previous two weeks gets none for 3 days, you get one text. It
re-arms once calls come back.

## 7. Referral text

`REFERRAL_TEXT_ENABLED=1` (needs `REFERRAL_LINK_BASE`, or falls back to
`LAUNCH_OFFER_URL`; `REFERRAL_CREDIT` defaults to 100): after a client's first
booked job they get one text with their own link (the payment link plus
`?client_reference_id=ref_...`). When someone pays through it you get a text
saying which client to credit. Apply the credit in Stripe yourself, then press
**Mark credited** on `/admin/proof`.

## 8. VA pay

`/admin/va-pay` shows each week (Monday to Sunday, Eastern):
hours × `VA_HOURLY_RATE` (default 6) + `VA_DEMO_BONUS` (default 2) per demo
try that Twilio's call log confirms reached `DEMO_LINE_NUMBER` + 
`VA_CLIENT_BONUS` (default 25) per lead the VA called who paid within 60 days.
`VA_PAY_SUMMARY_ENABLED=1` texts you the summary Monday at 9 AM.
Nothing is paid automatically.

## 9. Demo line answers as the caller's shop

With `DEMO_NAME_MATCH_ENABLED=1`, a call to the shared demo line (any number
with no client row) plays as the caller's own business, in three layers:

1. **Caller ID match.** A registered or preloaded demo caller wins first. Then
   the caller's number is matched on its last 10 digits against the scored
   lead list, then the outreach lead list. A match greets them by that shop's
   name and texts right away after they press 1 (no ringing your cell).
2. **Ask.** No match: "Thanks for calling the ColdFront Studio demo. To hear it
   as your own shop, say your business name now." A usable name is saved for
   that caller, so the greeting, the missed-call text and the AI text chat all
   use it.
3. **Fallback.** Silence, a key press, or an unclear answer ("I don't know")
   plays the sample name in `BUSINESS_NAME`. A key press at the name question
   is never taken as the opt-in, because the opt-in wording hasn't been read yet.

`DEMO_LEAD_TRADE` (default "HVAC repair and installation") is the trade used
for matched and spoken names. With the flag off, the demo line behaves exactly
as before.

## Tests

```
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest
```

## Scored lead pull

`/admin/leads/scored` (no switch: it only runs when you press **Run scored pull**, and it never sends anything).

Pick a metro and press the button. Metros: Atlanta, Jacksonville, Tampa,
Orlando, Charlotte, Nashville, Birmingham, Raleigh, Columbia SC, Savannah,
Charleston, Greenville SC, Knoxville, Chattanooga, Huntsville, Greensboro,
Augusta, Macon, Montgomery, Wilmington NC, Asheville, Myrtle Beach, Columbus GA,
Mobile, Fayetteville NC, Athens GA and Florence SC.
Google Places searches HVAC contractors in the metro and its towns, then every
shop is scored 0 to 100:

| Signal | Points |
|---|---|
| Google reviews about phone trouble (never called back, voicemail, nobody answers, couldn't get through). 5-star reviews ignored, 4-star count half | up to 45 |
| 30 to 150 reviews (20-29 or 151-300 get 8) | 15 |
| Website has no live chat / no online booking / no answering service | 10 / 10 / 5 |
| Family or locally owned, or owner named | 5 |
| Email found (owner or staff address 15, info@ style 10) | 15 |
| Rating 4.0+ | 5 |

Dropped before scoring: under 20 or over 300 reviews, franchises and national
brands (One Hour, ARS, Service Experts, Aire Serv...), supply houses, closed
shops, no phone, other states.

Owner name comes from the shop's about/contact/team pages, or a Google review
that names the owner (first name only). Email comes from the same pages,
including Cloudflare-hidden addresses; an address on the shop's own domain
that matches the owner wins.

Each lead gets a `first_line` for the email from its own strongest signal, and
`review_quote` shows the review it came from so you can check it.

**Download:** `CSV` link on each run. **Use:** open a run and press **Add** to
copy the top leads (with email, above a score) into the outreach list, best
first. That sends nothing; emails only go when `OUTREACH_SEND_ENABLED=1`.

**Cost:** reviews make each search Google's "Text Search Enterprise +
Atmosphere" type: 1,000 free a month, then $40 per 1,000. Each page of 20
results is one search. A metro takes about 120. The page refuses to start a
run that would pass `LEAD_SCORE_MONTHLY_SEARCHES` (default 900) this month.

**Memory:** website checks run 3 sites at a time and keep at most 300 KB of a
page, because 8 at a time pushed the Render instance past its memory limit and
restarted the app (missed-call line included). Run one metro at a time.

Command line, same thing without saving (needs `GOOGLE_PLACES_API_KEY`):
`python -m automations.lead_score "Atlanta, GA" atlanta.csv 120`
