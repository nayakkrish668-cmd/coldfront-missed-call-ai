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
from . import rules, provider, make_app, initialize, respond

ORIGIN = 'https://coldfront-missed-call-ai.onrender.com'
FILENAME = '/var/data/estimate-invite-1.sqlite3'
CONFIG_HASH = '41b10cc662202fc0b8dd1ab8be7f24e6e21cb8e4acba475960a1cb10efa1d3de'
PROVISION_UNTIL = 1798334254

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
            if url == '/try/setup':
                # Only the exact precommitted, non-executable data file can initialize this test.
                if e['REQUEST_METHOD']!='POST' or path.exists() or clock()>=PROVISION_UNTIL:
                    return closed(start)
                size=int(e.get('CONTENT_LENGTH','0'))
                if not 0<size<=65536 or e.get('CONTENT_TYPE')!='application/json':
                    return closed(start)
                raw=e['wsgi.input'].read(size)
                if not hmac.compare_digest(sha256(raw).hexdigest(), CONFIG_HASH):
                    return closed(start)
                initialize(filename,json.loads(raw)['digest'],clock())
                with closing(sqlite3.connect(str(path))) as db, db:
                    db.execute('CREATE TABLE config (id INTEGER PRIMARY KEY CHECK(id=1), body BLOB NOT NULL)')
                    db.execute('INSERT INTO config VALUES(1,?)',(raw,))
                configured()
                return respond(start,201,{'ready':True})
            if not path.is_file():
                return closed(start,404)
            return configured()(e,start)
        except Exception:
            return closed(start,503)
    return serve
