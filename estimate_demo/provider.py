"""Sonnet draft-only adapter. No client tools, automated retries or fallback messages."""
import http.client
import json
import re
from . import rules, advisor
from pathlib import Path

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
            s = advisor.screening_text(s)
            pause = rules.screen([dict(role='user',content=s)])
            if pause:
                return pause
            if re.search(r"\b(?:don'?t|do not|never) (?:want (?:any |more |any more )?|send (?:any |me )*|keep )?(?:follow[ -]?ups?|reminders?|contacts?|contacting|reach out|texting|calling)\b",s):
                return 'stop','Respect the request to end follow-up. No sales reply.'
            if re.search(r"\b(?:hired|chose|selected|picked|went with|gone with|booked with|signed with) (?:someone else|somebody else|another|a different|a competitor|the other)\b",s):
                return 'stop','The homeowner chose another provider. No follow-up.'
            if re.search(r"\b(?:(?:have to|going to|gonna|decided to|need to) pass(?: on (?:it|this|the quote))?(?=[.! ]*$| for now)|(?:we are|we're|i'm|i am) all set(?=[.! ]*$|[. ,]+thanks)|not (?:looking for|wanting) (?:any )?(?:more )?(?:calls|texts|messages|follow.ups))\b",s):
                return 'stop','The homeowner declined this follow-up. Leave the decision with them.'
            # A specific objection or a conditional acceptance is not a refusal.
            if re.search(r"\b(?:already (?:replaced it|had it installed)|(?:signed|booked|went|going|moved forward|working) with (?:another|someone else|a different|the other)|no (?:thanks|thank you)|i(?:'m| am) going to pass|we(?:'ll| will) pass|i(?:'ll| will) pass|no longer interested|do not want (?:this|the) (?:system|job|quote)|decided against it)\b",s):
                return 'stop','The homeowner chose another provider or declined. End the conversation.'
    if advisor.quiet(history):
        return 'quiet','Leave the next move with the homeowner.'
    return None

def coaching(labor, history):
    tag=advisor.choice(labor,history)
    instruction, note=GUIDE['routes'][tag]
    if tag=='labor':
        note={'included':'Repair labor ends after year two. Verify any visit fees separately.',
              'unknown':'The estimator must confirm missing terms in writing.',
              'excluded':'Repair labor is excluded. Installation is included in the total.'}[labor]
    return tag,instruction,note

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
    tag,instruction,_=coaching(labor,history)
    if tag=='greeting':
        # Give the model no prices, old drafts or instructions to sell on a hello.
        return {'model': MODEL,'system':instruction,'messages':history[-1:],'thinking':{'type':'disabled'}}
    base=SYSTEM.format(labor=rules.LABOR[labor])
    system='\n'.join((base, GUIDE['principles'], instruction,
        'For manufacturer parts always say with registration. Only the current written facts govern. '
        'Do not diagnose a repair, guarantee a specific failure, assume the bill or give a price concession. '
        'If unsafe or off-topic respond HOLD. Return only the homeowner-facing text.'))
    return {'model': MODEL, 'system': system,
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
        or disallow(msg,labor,history)):
        return None, cost
    return msg, cost

def disallow(msg,labor,history):
    tag=advisor.choice(labor,history)
    topic=rules.topic_for(history)
    if advisor.weak(msg,labor,history,tag):
        return True
    if tag=='greeting':
        return bool(rules.check(msg,labor,history[-1:],'general'))
    # "Yes" to a parts-only question can be correct even when labor is excluded.
    check_msg=msg
    if (labor=='excluded' and re.search(r'\bparts?\b',rules.norm(history[-1]['content']))
        and not re.search(r'\blabou?r\b',rules.norm(history[-1]['content']))
        and re.search(r'\blabou?r (?:is )?(?:excluded|not included|not covered)\b', rules.norm(msg))):
        check_msg=re.sub(r'^yes\b[,.! ]*','',msg,flags=re.I)
    return bool(rules.check(check_msg, labor, history, topic))

def outcome(labor,history,reply):
    tag,_,note=coaching(labor,history)
    if not reply:
        if tag in ('general','greeting'):
            note='No usable reply was generated. Review the homeowner’s last message before responding.'
        return dict(status='hold',reply='',action='Draft withheld. '+note)
    return dict(status='draft', reply=reply, action=note)
