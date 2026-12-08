# VA call log (for the VA playbook)

Log every call at `https://<ColdFront app>/va` with your VA login. The list of
shops to call next is at `/va/call-list`.

Call each shop **once**, Monday to Friday, 8 AM to 5 PM **their** time. Say who
you are and that you're calling for ColdFront Studio. Never pretend to be a
customer.

| Field | What to put |
|---|---|
| Business | Shop name as listed |
| Phone you dialed | The number you called |
| Metro | Atlanta, Jacksonville, Tampa, Orlando or Charlotte |
| Shop's time zone | Eastern for all five launch metros |
| When you called | Leave as "now" if you're logging right after the call |
| Who answered? | A person / Voicemail / Rang out / Phone menu, no person / Busy / Disconnected |
| Outcome | No conversation / Spoke to staff, not owner / Not interested / Call back later / Called the demo line while I was on / Interested / Do not call / Wrong number |
| Demo caller number | Only if they called the demo line from a different number than the one you dialed |
| Email they gave | If they gave one |
| Notes | Anything Krish should know |

"Who answered?" is what the cold email uses: if it went to voicemail, the
email opens with "We called your line Tuesday at 2:14 PM and it went to
voicemail." Be exact, and log the call right away so the time is right.

Log your hours each day in the "Log hours" box. Pay is worked out weekly:
hours × $6, plus $2 for each demo-line call Twilio confirms, plus $25 for each
shop you talked to that becomes a client within 60 days.
