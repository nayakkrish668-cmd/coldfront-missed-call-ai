"""Sonnet draft-only adapter. No client tools, automated retries or fallback messages."""
import http.client
import json
import re
from . import rules

MODEL = 'claude-sonnet-5'
VERSION = '2026-10-21'
API = '/v1/messages'
LIMIT = 144
SYSTEM = None  # Supplied by the fixed private configuration.

def personal(s):
    return rules._PRIVATE.search(s) or re.search(
        r"\b(?:ssn|api key|my name is|my address|password|account number|my phone|my email|reach me at|call me at)\b"
        r"|\b\d{3}[-. ]\d{4}\b|\b\d{7,}\b|\b\d{1,6}\s+(?:\w+\s+){1,5}(?:way|parkway|pkwy|terrace|ter|circle|cir|place|pl|trail|trl|square|sq|court|crescent|loop|highway|hwy)\b",s,re.I)

def unsupported(msg):
    s=rules.norm(msg)
    return bool(re.search(
        r"\b(?:office|team|i|we|they|crew|estimator) (?:has |have )?(?:confirmed|agreed|approved|booked|promised|authorized|cleared|accepted)\b"
        r"|\b(?:payment|monthly|per month|financing|apr)\b.{0,32}(?:would be|is|will be|start at|as low as|could be|at) \$?\d"
        r"|\b(?:install|schedule|slot|visit|appointment|crew|date|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b.{0,19}\b(?:is confirmed|is available|works for us|is locked in|is yours|is set)\b"
        r"|\b(?:works for us|you have a deal|we accept|meet that price|match that price|can do that price|you.re on the schedule|we can fit you in)\b"
        r"|(?:\$\d[,\d.]*|\d+k) (?:installed |cash )?(?:works|is fine|is doable|is approved|is acceptable|sounds good)"
        r"|\b(?:we|i) (?:could|can|will) (?:go down|agree|honor|reduce|take off|honour|waive|knock off|lock in)\b",s))

def review(labor, history):
    # Check every supplied turn, even when the browser constructed its own history.
    for m in history:
        s = rules.norm(m['content'])
        if personal(s):
            return 'hold', 'Leave out real names, addresses, numbers and account details. Use a fictional example.'
        if m['role'] == 'user':
            pause = rules.screen([m])
            if pause:
                return pause
            # A specific objection or a conditional acceptance is not a refusal.
            if re.search(r"\b(?:already (?:booked|signed|replaced it|had it installed)|(?:signed|booked|went|going|moved forward|working) with (?:another|someone else|a different|the other)|no (?:thanks|thank you)|i(?:'m| am) going to pass|we(?:'ll| will) pass|i(?:'ll| will) pass|no longer interested|do not want (?:this|the) (?:system|job|quote)|decided against it)\b",s):
                return 'stop','The homeowner chose another provider or declined. End the conversation.'
    return None

def later_repair(labor,history):
    return labor=='included' and re.search(r'\b(?:year (?:3|three)|third year|after (?:the )?(?:second|2nd) year)\b',rules.norm(history[-1]['content']))

def quality(labor,history):
    focus = (' Keep it under 36 words. Skip greetings. If you mention manufacturer parts coverage, '
             'always include "with registration" next to that coverage. Never guarantee that a specific failure qualifies. '
             'When comparing quotes, ask about just one unknown difference. Do not repeat every inclusion.')
    if later_repair(labor,history):
        focus += (' Focus on the labor expiration. State that the two-year labor term has ended in the requested year. '
                  'Explain labor may cost extra and the office must verify any bill. Avoid saying the homeowner owes a fee. '
                  'There is no need to repeat the parts duration or ask a question.')
    return focus

def checked_terms(text):
    # Preserve the draft, adding a required qualification only to an unambiguous term.
    low=rules.norm(text)
    if re.search(r'\b(?:parts?|compressor)\b', low) and not re.search(r'\bregist(?:er|ered|ration|ering)\b',low):
        phrase=r'\b(?:10|ten)[ -]year (?:manufacturer(?:’s)? )?parts (?:coverage|warranty)\b'
        term=re.search(phrase,text,re.I)
        if term:
            before=rules.norm(text[:term.start()])
            if re.search(r'\bour\b[^.!?]{0,130}$',before) and not re.search(r'\b(?:other|their|competitor|theirs|another)\b[^.!?]{0,90}$',before):
                text=text[:term.end()]+' with registration'+text[term.end():]
        if not re.search(r'\bregist',text,re.I) and re.search(r'\b(?:10|ten)[ -]years?\b|parts? (?:are |is )?covered|compressor (?:is |will be )?covered',low):
            return ''
    if re.search(r'\b(?:the |your )?compressor (?:is |will be |would be )covered\b',low):
        return ''
    return text

def payload(labor, history):
    return {'model': MODEL, 'system': SYSTEM.format(labor=rules.LABOR[labor])+quality(labor,history),
            'messages': history, 'thinking': {'type':'disabled'}}

class Rejected(Exception):
    pass

def transport(key):
    def post(path, data):
        conn = http.client.HTTPSConnection('api.anthropic.com', timeout=10)
        try:
            conn.request('POST', path, body=json.dumps(data).encode('utf8'), headers={
                'Authorization':'Bearer '+key, 'anthropic-version':VERSION,
                'Content-Type':'application/json'})
            res = conn.getresponse()
            raw = res.read(16385)
            if res.status != 200:
                raise Rejected(res.status, 'count' if path.endswith('count_tokens') else 'draft')
            if len(raw)>16384:
                raise ValueError('Provider unavailable')
            return json.loads(raw)
        finally:
            conn.close()
    return post

def generate(labor, history, post):
    data = payload(labor, history)
    counted = post(API+'/count_tokens',data)['input_tokens']
    if type(counted) is not int or not 0 < counted <= 3200:
        return None, 0
    result = post(API, dict(data, max_tokens=LIMIT))
    usage = result['usage']
    i, o = usage['input_tokens'], usage['output_tokens']
    if (type(i) is not int or type(o) is not int or not 0<i<=4800 or not 0<o<=LIMIT
        or usage.get('service_tier') not in (None,'standard') or usage.get('cache_creation_input_tokens')
        or usage.get('cache_read_input_tokens') or result.get('model') != MODEL or 'error' in result
        or result.get('type')!='message' or result.get('role')!='assistant'):
        raise ValueError('Unverified usage or response')
    cost = 2*i + 10*o  # estimated microdollars, standard Sonnet 5 pricing
    parts = result['content']
    if result.get('stop_reason')!='end_turn' or len(parts)!=1 or parts[0].get('type')!='text':
        return None, cost
    msg = parts[0]['text'].strip('“”" \n')
    msg = checked_terms(msg)
    if (re.search(r'^hold\b', msg, re.I) or personal(msg) or unsupported(msg)
        or rules.check(msg, labor, history, rules.topic_for(history))):
        return None, cost
    return msg, cost

def outcome(labor,history,reply):
    topic=rules.topic_for(history)
    note=rules.REASON.get(topic,'Check the draft against the estimate before using it.')
    if topic=='warranty':
        note={'included':'Repair labor ends after year two. Verify any visit fees separately.',
              'unknown':'The estimator must confirm repair labor in writing before treating this as a yes.',
              'excluded':'Repair labor is excluded. Installation is included in the total.'}[labor]
    if later_repair(labor,history):
        note='Repair labor ends after year two. The office must verify the service charge before quoting a bill.'
    if not reply:
        return dict(status='hold',reply='',action='Draft withheld. '+note)
    return dict(status='draft', reply=reply, action=note)
