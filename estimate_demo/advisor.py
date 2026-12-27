"""Select one coaching objective using the latest buyer message and relevant context."""
import re
from . import rules

def screening_text(s):
    # Avoid treating a spending limit, or declining just financing, as an opt-out.
    s=re.sub(r'\bno more than(?= *[$£€]?\s*\d)', 'at most', s)
    s=re.sub(r"\b(?:not interested in|no thanks (?:on|to|for)|no thank you (?:on|to)) (?:the |your )?(?:financing|payment plans?|monthly payments?|a loan)\b", 'skip financing',s)
    return s

def choice(labor,history):
    s=rules.norm(history[-1]['content'])
    prior=rules.norm(history[-2]['content']) if len(history)>1 else ''
    context=' '.join(rules.norm(m['content']) for m in history[-7:] if m['role']=='user')
    def has(p):
        return bool(re.search(p,s))
    if not has(r"\b(?:haven't|have not|not|never) signed\b") and has(r'\b(?:signed|booked) (?:with (?:you|your)|your|the estimate|the proposal|it)|\balready signed\b'):
        return 'signed'
    if (has(r"^(?:yes|yeah|yep|sure|please|ok(?:ay)?|sounds good|go ahead|do that|that would help)\b.{0,40}$")
        and not has(r'\b(?:but|if|unless|only|provided|when|what|why|how|before|except|as long as)\b')
        and re.search(r'\b(?:check|verify|ask|confirm|review|compare|price out|look into|find out)\b',prior) and '?' in prior):
        return 'handoff'
    if has(r"\b(?:i(?:'ll| will)|we(?:'ll| will)) (?:call|text|let you know|reach out|get back)|\bleave it with me\b|\b(?:need|give me|want) (?:a few days|a week|until|till|some time|space)\b") and '?' not in s:
        return 'pause'
    if has(r"\b(?:sign|sold|book|deal|go ahead|go forward|move (?:ahead|forward)|ready|do it|yes|proceed|accept|i.m in|we.re in)\b") and has(r'\b(?:if|unless|provided|as long as|once|only if|on condition|assuming)\b'):
        if labor=='unknown' and has(r'labou?r|workmanship|technician'):
            return 'missing'
        return 'condition'
    if has(r"\b(?:no more than|at most|my limit is|my budget is|the most i can spend is) *[$]?\d") and not has('monthly|per month|a month'):
        return 'ceiling'
    if has(r"\bcash\b|\b(?:skip|no|without|not interested in|don't want|do not want) financing\b") and not has(r'cash (?:cap|limit)|\b(?:max|ceiling)\b'):
        return 'cash'
    if has(r'\b(?:monthly|financ\w*|per month|a month|apr|installments?|payment plan|credit)\b'):
        return 'financing'
    if has(r"\b(?:no more than|at most|cap(?:ped)?|ceiling|limit|absolute max|max(?:imum)?|all (?:i|we) (?:can|have)|can only|can'?t (?:go (?:over|past)|spend|exceed)|budget (?:is|of)|stretch to|highest (?:i|we)|won't go over|top out|stay under)\b|(?:^| )\$?[\d,.]+k? (?:is (?:my|our) (?:max|limit|budget)|and (?:we|i) (?:have a deal|sign))"):
        return 'ceiling'
    if has(r'\b(?:my|our) (?:wife|husband|spouse|partner)\b') and not has(r'\b(?:is|are|does|what|when|why|how)\b.*\?'):
        return 'partner'
    if labor=='included' and has(r'\b(?:year (?:[3-9]|three|four|five|six|seven|eight|nine)|(?:third|fourth|fifth) year|after (?:the )?(?:second|2nd) year)\b') and not has(r'\b(?:apr|finance)\b'):
        return 'later'
    compared = r"(?:identical|compet\w*|their |other (?:company|installer|quote|bid|guy|shop|contractor|estimate|offer)|they (?:cover|include|only|quoted|also|do|have|offer|give)|another (?:bid|shop|company|contractor|estimate|quote)|cheaper|\d[\d,]* (?:less|lower|higher|more)|pay (?:extra|more)|price (?:gap|difference)|same (?:unit|equipment|scope|work|terms|coverage|model)|compar\w*)"
    comparison=bool(re.search(compared,context))
    if (has(compared) or (comparison and has(r"^(?:yes|no|same|both|that too|only|everything|parts only|one year|two years|it does|they do|they don|they're|so why|is (?:that|it) worth)\b"))):
        if has(r'\b(?:identical|exact same (?:scope|work|coverage|everything|terms)|same (?:scope|work|everything|terms)|everything (?:is the same|matches|included)|same .{0,65}(?:labou?r|warranty|coverage).*(?:less|cheaper|same|match)|matches (?:line for line|exactly))\b'):
            return 'parity'
        if re.search(r'\b(?:parts only|only (?:cover|include|covers|includes) parts|(?:their|they|other|both|same)\b.{0,55}\b(?:labou?r|workmanship)|(?:one|two|\d+)[ -]years? (?:of |on )?(?:repair )?labou?r)\b',context) or (prior and 'labor' in prior and '?' in prior and has(r"^(?:yes|no|they do|they don|one year|two years|just parts|only parts)\b")):
            return 'compare_known'
        return 'compare'
    if has(r'\b(?:trust|scammed|burned|references?|proof|licensed|insurance|insured|reviews|credentials)\b'):
        return 'trust'
    if has(r"\b(?:labou?r|workmanship|technician|repair bill|parts?|warranty|warranties|trip fee|service fee|breaks down|coverage|covered)\b"):
        return 'missing' if labor=='unknown' and has(r'labou?r|workmanship|technician|repair bill|both') else 'labor'
    if has(r'\b(?:can you do|would you take|do it for|can you take|will you take|knock off|can you match|settle for)\b.{0,15}\$?\d'):
        return 'ceiling'
    if has(r"\b(?:expensive|more than (?:i|we)|too much|higher than expected|pric(?:e)?y|steep|out of (?:my|our) range|yikes|too high)\b"):
        return 'price'
    if has(r"\b(?:think (?:it|about)|sleep on|not sure|on the fence|undecided|think this)\b"):
        return 'think'
    if has(r'^(?:yes|okay|ok)[\s.!?]*$') and prior and '?' in prior:
        return 'general'
    tag=rules.topic_for(history)
    if tag=='warranty':
        return 'missing' if labor=='unknown' else 'labor'
    if tag=='comparison':
        return 'compare'
    if tag=='ready' or has(r"\b(?:where (?:do|can) (?:i|we) sign|ready to (?:sign|proceed)|take the next step)\b"):
        return 'accept'
    if tag=='delay':return 'think'
    if tag=='price' and has(r'\b(?:total|price|how much|cost)\b') and not has(r'discount|less|lower|too (?:much|high)'):
        return 'scope'
    return tag if tag in ('price','scope','partner','scheduling','financing') else 'general'

def weak(text,labor,history,tag):
    x=rules.norm(text)
    q=x.split('?')[0].split('.')[-1] if '?' in x else ''
    # Reject fabricated pressure, empty superlatives, repeated asks and unearned closes.
    if re.search(r"\b(?:act now|today only|only today|last chance|only (?:one|1) (?:spot|slot)|expires? (?:soon|today|tonight)|prices? (?:go|are going) up|most (?:homeowners|customers|people)|best (?:in town|in the business|on the market)|you get what you pay for|you (?:will|won't|can't) regret|trust me|risk.free|no.brainer|limited time|before it's too late|our customers love|lowest price|everyone chooses)\b",x):
        return True
    if re.search(r"\b(?:deal at|it's a deal|we have a deal|agreed at|price (?:drops|changes) to|(?:take|accept|do it for) \$\d|(?:we|i) can (?:get you|make it|come down to) \$|(?:booked|confirmed|scheduled) (?:you|for))\b",x):
        return True
    if re.search(r"\b(?:can i put you down|ready to (?:commit|buy|sign|book|proceed)|shall we (?:book|schedule|lock)|let's (?:lock|schedule|book|sign)|move forward today|sign today|just need your signature|secure your spot)\b",x):
        return True
    if tag in ('handoff','signed','pause','later') and '?' in x:return True
    if tag in ('compare_known','parity') and q and re.search(r"\b(?:does|do|is|are|how long|what).{0,35}\b(?:their|other|they|both)\b.{0,32}\b(?:include|cover|labor|same)\w*\b",q):
        return True
    if tag=='ceiling' and q and re.search(r"\b(?:what's|what is|how much|what would|what).{0,25}\b(?:spend|budget|afford|your max|your limit)\b",q):return True
    if q and any(q.strip()==rules.norm(m['content']).split('?')[0].split('.')[-1].strip() for m in history if m['role']=='assistant' and '?' in m['content']):return True
    if re.search(r'\b(?:pressure|quick decision|sign (?:now|right now)|book today or|going fast|spots? left|running out of time|only available today|just trust us|cheaper for a reason|cutting corners|they cut corners|you get what you pay for)\b',x) and not re.search(r'\bno pressure\b',x):return True
    if tag=='later' and not re.search(r'\b(?:labou?r|technician)\b',x):return True
    if tag in ('condition','missing') and re.search(r"^(?:yes|sure|deal|absolutely|agreed|definitely|perfect|of course)\b",x):return True
    if tag=='missing' and not re.search(r"\b(?:confirm|verif\w*|check|not listed|isn't listed|doesn.t (?:list|show|include|specify)|unspecified|not (?:specified|shown|included in the quote)|isn.t (?:specified|shown)|silent)\b",x):return True
    # A homeowner's suggested duration cannot become the shop's promise.
    duration = r'(?:[3-9]|1[0-9]|three|four|five|six|seven|eight|nine|ten|twelve)'
    if re.search(r'\b(?:(?:we (?:cover|include)|(?:our|the) (?:quote|warranty|estimate) (?:covers|includes)) (?:repair )?labor|(?:repair )?labor (?:is covered|lasts|runs|is included))\s+(?:for |through |in |until |up to )?(?:year )?'+duration+r'\b',x):
        return True
    if re.search(r"\b(?:our|we (?:include|cover|offer)|the quote (?:includes|covers))\b.{0,18}\b"+duration+r'[- ]years? (?:of )?(?:repair )?labou?r\b',x):
        return True
    return False
