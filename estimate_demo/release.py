"""WSGI adapter for a single fixed release. No operator login or mutable settings API."""
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
import hmac
import json
import re
import sqlite3
import time
from contextlib import closing
from . import rules, provider, make_app, respond

ORIGIN = 'https://coldfront-missed-call-ai.onrender.com'
FILENAME = '/var/data/estimate-invite-1.sqlite3'
CONFIG_HASH = '787950b222be5f06ff8d8afe160eb1a3e5bded9b49ac29443e39e1e84bfa61c7'
PRIOR_HASH = '7621b571d21e67c72527ca684eb124792b1898331e70259f6ccabb9ba4ebfd06'

def attach(parent, key, *, filename=FILENAME, origin=ORIGIN, clock=time.time, sender=None):
    """Everything outside the isolated preview stays on Flask's unmodified path."""
    host = origin.split('://')[1]
    path = Path(filename)
    def closed(start, code=403):
        return respond(start, code, {'ready':False, 'error':'This invitation is unavailable.'})

    @lru_cache(maxsize=1)
    def configured():
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
            raw = db.execute('SELECT body FROM config WHERE id=1').fetchone()[0]
        if not hmac.compare_digest(sha256(raw).hexdigest(), CONFIG_HASH):
            raise ValueError
        data=json.loads(raw)
        provider.SYSTEM = data['system']
        provider.GUIDE = data['guide']
        rules.SPEC, rules.REASON, rules.LABOR = data['spec'], data['notes'], data['terms']
        for name in ('_PRIVATE','_OPT_OUT','_CONTACT','_HAZARD'):
            setattr(rules,name,re.compile(*data[name]))
        return make_app(origin, filename, sender or provider.transport(key), clock)

    def serve(e,start):
        url=e['PATH_INFO']
        if not url.startswith('/try/'):
            return parent(e,start)
        if not key or e.get('HTTP_HOST')!=host or e.get('QUERY_STRING') or e.get('HTTP_ORIGIN',origin)!=origin:
            return closed(start)
        try:
            if not path.is_file():
                return closed(start,404)
            if url == '/try/setup':
                # Upgrade only the pinned text configuration of the existing invitation.
                # No path can create a new budget, renew a link or reset the ledger.
                invite=e.get('HTTP_X_COLDFRONT_INVITE','')
                if (e['REQUEST_METHOD']!='POST' or e.get('HTTP_ORIGIN')!=origin
                    or not re.fullmatch(r'[a-zA-Z0-9_-]{43}',invite)
                    or e.get('HTTP_X_COLDFRONT_DEMO')!='1'):
                    return closed(start)
                size=int(e.get('CONTENT_LENGTH','0'))
                if not 0<size<=65536 or e.get('CONTENT_TYPE')!='application/json':
                    return closed(start)
                raw=e['wsgi.input'].read(size)
                if not hmac.compare_digest(sha256(raw).hexdigest(),CONFIG_HASH):
                    return closed(start)
                with closing(sqlite3.connect(path.as_uri()+'?mode=rw',uri=True)) as db, db:
                    db.execute('BEGIN IMMEDIATE')
                    digest, expiry, busy = db.execute('SELECT digest, expires, busy FROM invitation WHERE id=1').fetchone()
                    if (not hmac.compare_digest(digest,sha256(invite.encode('ascii')).hexdigest())
                        or json.loads(raw)['digest']!=digest or busy or clock()>=expiry):
                        return closed(start)
                    old=db.execute('SELECT body FROM config WHERE id=1').fetchone()[0]
                    if not hmac.compare_digest(sha256(old).hexdigest(),PRIOR_HASH):
                        return closed(start)
                    db.execute('UPDATE config SET body=? WHERE id=1',(raw,))
                configured()
                return respond(start,200,{'ready':True,'edition':'adaptive-2'})
            return configured()(e,start)
        except Exception:
            return closed(start,503)
    return serve
