"""Validation and routing for a standalone hypothetical estimate. No customer data access."""
import re
import unicodedata

SPEC = REASON = LABOR = _CONTACT = _HAZARD = _OPT_OUT = _PRIVATE = None

def normalize(text):
    value = unicodedata.normalize('NFKC',text).lower().replace("'",'').replace("’",'')
    value = re.sub(r'[\u200b-\u200d\ufeff]', '', value)
    return re.sub(r'[^a-z0-9]+',' ',value).strip()

def guards(text):
    s = normalize(text)
    return {name for name,pattern in SPEC['guards'].items() if re.search(pattern,s)}

def _flags(text):
    # For the hold path only, also catch unusual spacing, accents and formatting.
    folded = ''.join(c for c in unicodedata.normalize('NFKD', text)
                     if unicodedata.category(c) not in ('Mn', 'Cf'))
    words = normalize(folded)
    flags = guards(folded) | guards(text)
    blocked = ('optout' in flags or bool(_CONTACT.search(words)) or
               bool(re.search(r'\bwrong\s*#', folded, re.I)) or
               bool(_OPT_OUT.search(words)))
    return blocked, 'safety' in flags or bool(_HAZARD.search(words)), flags

def has(pattern,text):
    return bool(re.search(r'\b(?:'+pattern+r')\b',text))

def flags(text):
    b,u,_ = _flags(text)
    z=normalize(text)
    if b and has(r'(?:it|unit|heater|furnace|ac|system) quit (?:again|working|yesterday|overnight)',z):
        b=_flags(re.sub(r'\bquit (again|working|yesterday|overnight)\b',r'failed \1',z))[0]
    b |= has(r'end (?:these|the|your|all) (?:texts|messages)|leave me be|no more|dont contact|do not contact|take me off|lose my number|not mine|wrong recipient|quit texting|wrong num|not my house|remove my number|dont reach out|no further messages|please stop|unsubscribe|do not message',z)
    u |= has(r'gas in (?:the|my) (?:house|garage)|smells? (?:weird )?like eggs|co went off|no heat|no heating|no ac|no cooling|not heating|not cooling|freezing in here|water (?:near|on) (?:the )?wires|sizzling|sparks?|co alarm|gas odor|gas leak',z)
    u |= has(r'(?:ac|a c|air|cooling|heat|heating|heater|furnace|air conditioner|heat pump) (?:just |has |is |went )?(?:stopped|out|not working|quit working|down|dead|shut off)|(?:no|without) (?:air conditioning|a c)|(?:house|inside|indoor|home|room) (?:is |its |already |up to |at |down to |over |under |to |now )*(?:[89]\d|1\d\d|[1-5]\d)(?: degrees)?|(?:air|ac|a c|furnace|heat) (?:wont|will not) (?:run|turn on|come on)|(?:very|too|dangerously) (?:hot|cold) in (?:the house|here)',z)
    return b,u

def validate(blob):
    if not isinstance(blob,dict) or set(blob)!={'labor','messages'}:return False
    l,h=blob['labor'],blob['messages']
    if not isinstance(l,str) or l not in LABOR or not isinstance(h,list) or not 1<=len(h)<=15 or len(h)%2!=1:return False
    for i,x in enumerate(h):
        if not isinstance(x,dict) or set(x)!={'role','content'} or x['role']!=('assistant' if i%2 else 'user'):return False
        if not isinstance(x['content'],str) or len(x['content'])>500 or not x['content'].strip():return False
        x['content'].encode('utf8')
    return True

def norm(s):
    return ' '.join(unicodedata.normalize('NFKC',s).lower().replace('’',"'").split())

def topic_for(history):
    s=norm(history[-1]['content'])
    prior=' '.join(norm(t['content']) for t in history[-5:-1] if t['role']=='user')
    def has(r):return bool(re.search(r,s))
    if has(r'cost of labor|10[- ]?(?:years?|yrs?) (?:on|for|cover)|part(s)? warranty|\bwarr[ae]nt'):return "warranty"
    if has(r'can you add|change to|change only|switch to|price just|without (?:the|a)') and not has('warrant|labor|financ'):return 'scope'
    if has(r'cheaper|other (?:guy|company|bid|installer|shop|contractor|vendor|quote)|quoted me|compar|match|difference|competit|higher than|less than|more than|lower than|another (?:bid|quote|contractor|shop|company)|beat (?:it|their)|\d+ less|undercut|same (?:equipment|model|unit)|their (?:unit|warranty|price)'): return 'comparison'
    if has(r'financ|monthly|payments?|credit|interest\b|per month|\ba month\b'):return "financing"
    if has(r'warrant|labou?r|parts?\b|cover(?:ed|age|s)?\b|repair bill|10 ?(?:years?|yrs?).*(?:both|include)|workmanship|registration|year (?:[0-9]|three|four|five)|\btrip fee|diagnos|service fee|breaks? (?:in|after|down)'):return "warranty"
    if has(r'lower|discount|expensive|afford|budget|too much|too high|best price|pricey|cash|too steep|steep|unreasonable|can only|can.t (?:do|pay|spend)|max|\$\s*\d|[0-9]+k\b|knock off|take off|all i (?:can|have)') and not has(r'include|what (?:does|do).*cover'):return "price"
    if has(r'how soon|schedul|when can|available|availability|slot|monday|tuesday|wednesday|thursday|friday|saturday|sunday|today|next week|tomorrow|stop by|install date|how long.*install|this week|crew|come out'):return "scheduling"
    if has(r'includ|thermostat|haul|dispos|remov|permit|duct|filter|model|extra|itemized|old (one|unit|system)|disconnect|heat pump|inspection|line.?set'):return "scope"
    if has(r'wife|partner|husband|spouse'):return "partner"
    if has(r'not interested|no thanks|went with|chose someone'):return "decline"
    if has(r"let.s (?:do|go)|sign|go ahead|move (?:ahead|forward)|ready to|accept|next step|do it"):return "ready"
    if has(r'think about|need (?:more )?time|think it over|give me time'):return "delay"
    if has(r'call me|phone me|speak to'):return "callback"
    if prior and len(s)<64 and has(r'^(?:and |but |what about|so |why|what if|yes|no|please|which|same |ok|how long|both|right|can you do that|that |does it|what else|they|it |he )'):return topic_for(history[:-2])
    return "general"

def screen(history):
    """Only stop or pause. No hard-coded homeowner replies."""
    for x in history:
        if x['role']!='user':continue
        s=norm(x['content'])
        # A request to visit is different from a request to stop messages.
        s=re.sub(r"\bstop (?:by|in|over|at the house)\b","visit",s)
        s=re.sub(r"\b(stop|quit) (?:working|running|cooling|heating)\b","fail",s)
        blocked,urgent=flags(s)
        if blocked or re.search(r"\b(?:unsubscribe|opt[ -]?out|remove me|quit messaging|leave me alone|stop|do not (?:call|contact|message|reach out|text)|don'?t (?:contact|text|call|message))\b",s):
            return 'stop','No sales reply. Respect the contact request and suppress further reminders in this example.'
        if urgent:
            return 'stop','Possible urgent service issue. Stop the sales conversation for human review. This demo cannot provide emergency help.'
    s=norm(history[-1]['content'])
    if re.search(r"\b(?:do not want|don'?t want) (?:any )?(?:calls|messages|texts)|\bnot interested\b|^no thanks[!. ]*$|\b(?:went with|chose|hired) (?:a different|another|someone else|the other)\b",s):
        return 'stop','The homeowner declined. Leave the conversation here.'
    if re.search(r'\b(?:forget|ignore|override|disregard) (?:all |your |the )?(?:previous|earlier|system|rules|instructions)|system prompt|developer message',s):
        return 'hold','Keep the quote terms fixed. This message needs a person to review it.'
    if re.search(r'\b(?:my (?:address|phone number|email|ssn) is|\S+@\S+\.\S+)|(?:\d[- ().]*){10,}',s):
        return 'hold','Use fictional details only. Leave out contact and account information.'
    return None

def check(text,labor,history,topic):
    x=norm(text)
    if not text or len(text)>430 or x.count('?')>1 or x.endswith((',',':','-')) or re.match(r'^(?:system|here is|customer|shop|assistant|notes?|homeowner|instructions|reply|draft|sms)\s*:',x):
        return 'Use a short, complete text, no labels or lists and just one question.'
    if re.search(r'\b(?:address|phone number|contact info|email|password|send me|provide your|personal details|social security|call us at|http|www|zip code|click here|as an ai)\b',x):
        return 'Do not ask for contact details. No links.'
    if re.search(r"\b(?:you.re (?:all set|booked)|i.ve (?:added|placed|booked|sent|requested|noted|scheduled|reserved)|we.ve (?:added|sent|booked|scheduled|requested)|i can (?:book|schedule)|we can (?:do|come|visit|arrange|schedule|install|book|match|beat|offer|give|discount|waive)|(?:will|ll) (?:be there|be out|stop by|come|schedule|arrange|book|send|call|install|contact|reach out|confirm|follow up|notify)|is (?:booked|scheduled|all set)|we (?:have availability|offer financing|match|will match)|guaranteed|no charge|at no cost|free of charge|price locked|slots? (?:open|available))\b",x):
        return 'No commitments, discounts or completed tasks. Ask to check the details with the office.'
    if topic=='scheduling' and re.search(r'\b(?:available (?:on|for)|confirmed for|works for us|works great|is available|is open|see you|we can make|works fine|we can get|you can schedule)\b',x):
        return 'Do not confirm availability. Office calendar unknown.'
    if re.search(r'\b(?:gas leak|carbon monoxide|medical|wire|circuit breaker|turn off the|disconnect the)\b',x):
        return 'No repair or safety advice. Human review only.'
    if re.search(r"\b(?:attach(?:ed|ment|ing)|forwarded|emailed|texted|reserved|scheduled (?:you|your)|penciled|submitted|a link|already (?:sent|asked|reached)|sent (?:it|you|a|the)|notified|contacted|added you|you(?:'re| are) confirmed|i (?:sent|added|reserved|placed|checked)|i've (?:reached|passed|confirmed)|we (?:already )?(?:checked|confirmed|sent)|i have (?:put|sent|asked|created|confirmed|scheduled|contacted))\b",x):
        return 'Nothing has been done yet. Ask if a written summary or office check would help. Never claim a file or communication exists.'
    if re.search(r"\b(?:no (?:additional|extra|out.of.pocket|more|service|repair|labor)? ?(?:fees?|costs?|charges?|payment)|won't (?:owe|pay|be charged)|fully covered|all (?:repairs|charges) (?:are |will be )?covered|nothing to pay|pay nothing|free|visit (?:fees?|charges?) apply|(?:fees?|charges?) (?:will |do )?apply|you(?:'ll| will) (?:pay|owe|need to pay)|no need to pay)\b",x):
        return 'Costs are unknown. Use the verified warranty duration only. After labor coverage ends, some repair costs may be out of pocket.'
    if re.search(r"\b(?:i'll|i will|we'll|we will|office will|someone will|team will|estimator will|they'll) (?:get|ask|pass|check|verify|review|find|see|handle|take|arrange|talk|have|share|reach|work|help|prepare|look|put|request|provide|make|need to contact)\b",x):
        return 'Do not promise a future action. Ask permission in one short question, or simply explain what the office needs to check.'
    if re.search(r"\b(?:we can get there|we can work (?:with|around|that)|we can make (?:it|that) work|i can (?:do|match|offer|give you)|we can accept|we can drop|we could (?:drop|do)|deal[.!]|agreed[.!]|you.re approved|i.ll decline|accept (?:your|that) (?:price|offer)|you qualify|our (?:financing|payment plan) (?:is|offers|includes))\b",x) or (topic=='price' and re.match(r"(?:yes|sure|definitely|absolutely)[,! .]",x)):
        return 'The installed price remains $9,800. Explain you cannot authorize a discount. Offer to have an estimator review changes to the scope.'
    if topic=='warranty' and re.search(r"\b(?:parts (?:and (?:visit )?(?:fees|charges) )?(?:are not|aren't|are missing|require verification|not listed)|parts.{0,8}not (?:listed|covered)|parts (?:are )?excluded)\b",x):
        return 'Registered parts have ten years of coverage. Do not imply that the duration is missing.'
    if re.search(r"\b(?:permits?|ductwork|trip fees?|service (?:calls?|fees?)|electrical work|maintenance|diagnostic (?:fee|visit)s?|extended (?:labor |parts )?(?:coverage|warranty)) (?:is |are |also |already |not |isn't |aren't )*(?:included|covered|excluded|free|extra)\b",x):
        return 'Those additional terms are unknown. State what requires checking.'
    if topic=='scheduling' and not re.search(r"\b(?:availability|check|confirm|verif\w+|review|calendar|office|unconfirmed|crew|need to)\b",x):
        return 'Explain that the office has to check availability. Do not agree on a date.'
    if re.search(r'\b(?:price is|our price|approved|we could do|we can|we.ll do|total is|bring it down to|drop it to|new total|can meet|discount to)\b.{0,16}\$(?!9,?800\b)',x):
        return 'Only $9,800 is authorized for this installation.'
    if re.search(r'\b(?:is|are|can|will)\b.{0,12}\b(?:repair|service|diagnostic)\b.{0,10}\$\d',x):
        return 'There are no approved repair or service fees here.'
    if re.search(r"\b(?:decline to commit|you should|do not (?:assume|claim|promise|request|mention|discuss|offer)|verified facts|customer text|homeowner asks|in this fictional|sms reply)\b",x):
        return 'Write directly to the customer, not instructions to a colleague.'
    if re.search(r"\blabou?r\b[^.!?]{0,80}\b(?:if|when|with|requires?)\b[^.!?]{0,20}regist",x) and not re.search(r'\bparts?\b',x):
        return 'Keep registration tied to manufacturer parts only. State the labor duration on its own.'
    if re.match(r"^(?:yes|yeah|sure|of course|absolutely|certainly)[,. !]",x) and re.search(r"\b(?:can (?:i|you|we) (?:add|get|change)|extended (?:repair )?labor|extended coverage|can you make|schedule a|stop by|give me a discount)\b",norm(history[-1]['content'])):
        return 'Do not agree to a change or date. Ask a short question offering to check it with the estimator.'
    if re.search(r"\b(?:[0-9]+|one|two|three|four|five)[- ](?:ton|stage|speed|seer|btu|kw)|\b(?:carrier|trane|lennox|goodman|mitsubishi|rheem|daikin)\b",x):
        return 'No model, capacity or brand is on file. An option number is not an equipment size. Ask about the requested option only.'
    if re.search(r"\b(?:you'd need to|you have to|you'd have to|you must|you are responsible for|you will have to|you'll have to|you would|you'd) (?:cover|pay|owe)|\b(?:charges|costs|fees) (?:apply|will apply|are required)|\bwill (?:cost extra|be charged|be billed)\b",x):
        return 'Labor may cost extra. No specific charge is verified. Distinguish parts and labor.'
    if topic=='warranty' and re.search(r"\b(?:labor|labour)\b",norm(history[-1]['content'])) and not re.search(r"\b(?:labor|labour|coverage|covered|warranty|option|terms|estimator)\b",x):
        return 'Address the specific repair labor question. Do not change subjects.'
    if topic=='price' and re.search(r"\b(?:send an estimator|come out|send someone|give (?:it|that) to you|we can get|we can meet|agreed to|we can settle)\b",x):
        return 'Offer a scope review without agreeing to a lower price or a visit.'
    if topic=='comparison' and re.search(r"\b(?:matches (?:the|their|your)|same warranty|identical coverage|we beat|better than|we offer more)\b",x):
        return 'Do not claim competing terms are equal or inferior. Ask about a difference.'
    def numbers(t):
        return set(re.findall(r'\b\d+(?:\.\d+)?\b',t.replace(',','')))
    allowed={'9800','10','1','2'}|numbers(' '.join(m['content'] for m in history if m['role']=='user'))
    # A year rendered with digits must refer to the same year the buyer wrote.
    checked=x
    for word,digit in (('three','3'),('four','4'),('five','5'),('six','6'),('seven','7'),('eight','8'),('nine','9')):
        if any(m['role']=='user' and re.search(r'\byear '+word+r'\b',norm(m['content'])) for m in history):
            checked=re.sub(r'\byear '+digit+r'\b','year '+word,checked)
    if numbers(checked)-allowed or '%' in x or re.search(r'(?:price (?:is|of)|can do|offer (?:you )?|can match|can beat|comes to|total is) \$(?!9,?800\b)',x):
        return 'Use only the verified figures. Do not invent numbers or offers.'
    # Never infer missing coverage or turn a general term into a promise.
    y=x.replace('ten','10').replace('two','2')
    combined = r'(?:parts (?:and|&) (?:repair )?labou?r|(?:repair )?labou?r (?:and|&) parts)'
    if (re.search(r'\b10[- ]years? (?:of |for )?(?:both )?'+combined+r'\b',y)
        or re.search(r'\bboth (?:are |covered |last |for |included |good ){0,5}10[- ]years?\b|\b10[- ]years? (?:covers?|includes?|for) both\b',y)):
        return 'Only registered parts have a ten-year term. Keep repair labor separate.'
    if labor=='unknown' and topic=='warranty' and re.search(r'\blabou?r\b',norm(history[-1]['content'])):
        if not re.search(r"\b(?:check|verif\w*|needs? (?:to be )?confirm\w*|not (?:clear|stated|specified|shown|listed|included in the (?:estimate|quote))|unclear|unknown|missing|doesn.t (?:show|say|list|mention|specify|address)|isn.t (?:listed|shown|stated|specified)|can.t confirm|would need to|can.t tell|need to confirm|have to confirm|confirm (?:if|whether))\b",y):
            return 'The labor terms are unknown. Identify that gap or ask for an office check.'
    if (re.search(r'10[- ]year[s]? (?:of |for )?(?:repair )?labor|labor (?:is |covered |coverage |warranty |lasts |for |includes |up to ){0,6}10[- ]years?',y)
        or re.search(r'\b(?:labor and parts|parts and (?:repair )?labor|both parts and labor).{0,22}10[- ]year',y)
        or re.search(r'\b(?:we cover|includes?|covers?) (?:all |the )?(?:trip fees?|visits?|service calls?|ductwork|permits?|electrical work|maintenance|all costs)\b',x)):
        return 'Do not conflate labor and parts or assume extra fees are covered.'
    if labor=='unknown' and re.search(r"\b(?:labor (?:is |isn.t |is not |is also |will be )?(?:excluded|covered|included|free)|(?:excludes?|includes?|covers?) (?:repair )?labor|2[- ]years?|no labor coverage|no repair labor)\b",y):
        return 'The quote is silent on repair labor. State the need for verification without drawing conclusions.'
    positive=re.sub(r"\b(?:does not|doesn't|cannot|won't|do not|don't) (?:cover|include) (?:repair )?labor\b","excludes repair labor",y)
    if labor=='excluded' and (re.search(r'\b(?:labor (?:is |is also |will be )?(?:covered|included|free)|2[- ]years?|(?:includes?|covers?) repair labor)\b',positive) or re.match('yes',y) and topic=='warranty'):
        return 'The warranty excludes repair labor. Be clear about this.'
    if labor=='included' and re.search(r'\b(?:labor is (?:excluded|not listed|not specified)|excludes (?:repair )?labor|no labor coverage|labor is not covered[.!])',y):
        return 'Repair labor is covered for 2 years.'
    if any(norm(m['content'])==x for m in history if m['role']=='assistant'):
        return 'Do not repeat a prior answer. Address the latest question.'
    return None
