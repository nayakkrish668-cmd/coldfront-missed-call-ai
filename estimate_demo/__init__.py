"""An opt-in WSGI adapter for one limited, invitation-only fictional test."""
from contextlib import closing
from hashlib import sha256
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit
import hmac
import json
import re
import sqlite3
import time
from . import provider, rules

ROUTE = '/try/'
PAGE = Path(__file__).with_name('owner.html')
TURNS = 8

def initialize(filename, fingerprint, now):
    """Provision once, outside the web process. Never replace an existing allowance."""
    if not re.fullmatch('[a-f0-9]{64}', fingerprint):
        raise ValueError('Invalid digest')
    path = Path(filename)
    path.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(str(path))) as db, db:
        db.execute('CREATE TABLE invitation (id INTEGER PRIMARY KEY CHECK(id=1), digest TEXT, expires INTEGER, used INTEGER, busy INTEGER, microdollars INTEGER)')
        db.execute('INSERT INTO invitation VALUES(1, ?, ?, 0, 0, 0)', (fingerprint, int(now)+86400))

def respond(start, status, data):
    html = isinstance(data,bytes)
    body = data if html else json.dumps(data).encode('utf8')
    start(str(status)+' '+HTTPStatus(status).phrase, [
        ('Content-Type', ('text/html' if html else 'application/json')+'; charset=utf-8'),
        ('Content-Length',str(len(body))), ('Cache-Control','no-store'),('Referrer-Policy','no-referrer'),
        ('X-Robots-Tag','noindex, nofollow, noarchive'), ('X-Content-Type-Options','nosniff'),
        ('X-Frame-Options','DENY'), ('Cross-Origin-Resource-Policy','same-origin'),
        ('Content-Security-Policy',"default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; img-src data:")])
    return [body]

def make_app(origin, filename, post, clock=time.time):
    """One persistent file, shared between workers. Missing state always disables generation."""
    host = urlsplit(origin).netloc
    uri = Path(filename).resolve().as_uri()+'?mode=rw'
    def connect():
        return sqlite3.connect(uri, uri=True, timeout=2)

    def dispatch(e, start):
        def fail(status, reason, **extras):
            return respond(start, status, dict(error=reason, ready=False, detail=reason, **extras))
        method, path = e['REQUEST_METHOD'], e['PATH_INFO']
        if e.get('HTTP_HOST')!=host or e.get('QUERY_STRING') or e.get('HTTP_ORIGIN',origin)!=origin:
            return fail(403,'Open the original invitation.')
        if path==ROUTE and method=='GET':
            return respond(start,200,PAGE.read_bytes())
        chat = path==ROUTE+'chat' and method=='POST'
        if not chat and (path!=ROUTE+'status' or method!='GET'):
            return fail(404,'Unknown page.')
        invite = e.get('HTTP_X_COLDFRONT_INVITE','')
        if (e.get('HTTP_X_COLDFRONT_DEMO')!='1' or not re.fullmatch(r'[a-zA-Z0-9_-]{43}',invite)
            or (chat and e.get('HTTP_ORIGIN')!=origin)):
            return fail(403,'Open the original invitation.')
        if chat:
            try:
                length = int(e.get('CONTENT_LENGTH','0'))
                if not 0 < length <= 48000 or e.get('CONTENT_TYPE','').split(';')[0]!='application/json':
                    raise ValueError
                body = json.loads(e['wsgi.input'].read(length).decode('utf8'))
                if not rules.validate(body):
                    raise ValueError
                labor, history = body['labor'], body['messages']
            except (ValueError,TypeError,RecursionError):
                return fail(400,'Check the message length or reset the chat.')
        with closing(connect()) as db, db:
            db.execute('BEGIN IMMEDIATE' if chat else 'BEGIN')
            digest, expiry, used, busy, cost = db.execute('SELECT digest,expires,used,busy,microdollars FROM invitation WHERE id=1').fetchone()
            if not hmac.compare_digest(digest, sha256(invite.encode('ascii')).hexdigest()) or clock()>=expiry:
                return fail(403,'This invitation is invalid or has expired.')
            if not chat:
                info = dict(edition='adaptive-2', remaining=TURNS-used, estimated_microdollars=cost, expires=expiry, model='Claude Sonnet 5')
                if busy:
                    return fail(409,'Another draft is pending or a check is needed.', **info)
                if used>=TURNS:
                    return fail(429,'This invitation has no messages left.', **info)
                return respond(start,200,dict(ready=True, **info))
            if used>=TURNS or cost+12500>100000:
                return fail(429,'This invitation has no messages left.',remaining=0)
            left = TURNS-used
            if busy:
                return fail(409,'Another draft is pending or a check is needed.', remaining=left)
            db.execute('UPDATE invitation SET used=used+1, busy=1 WHERE id=1')
        # Reservation is durable before any network activity. Never retry automatically.
        pause = provider.review(labor, history)
        if pause:
            result, amount = dict(status=pause[0],action=pause[1],reply=''), 0
            # Already-open pages know only draft, hold and stop.
            if pause[0]=='quiet' and e.get('HTTP_X_COLDFRONT_QUIET')!='1':
                result.update(status='stop', action='No reply needed. You can start another fictional chat.')
        else:
            try:
                reply, amount = provider.generate(labor, history, post)
            except provider.Rejected as rejected:
                code, phase = rejected.args
                return fail(503,'Demo paused. The provider rejected the request.', stage=phase, code=code, remaining=left-1)
            result = provider.outcome(labor,history,reply)
        with closing(connect()) as db, db:
            db.execute('UPDATE invitation SET busy=0, microdollars=microdollars+? WHERE id=1',(amount,))
        return respond(start,200,dict(result, model='Claude Sonnet 5',remaining=left-1,estimated_microdollars=cost+amount))

    def app(e,start):
        try:
            return dispatch(e,start)
        except Exception:
            # A missing receipt leaves the test paused until the reservation can be checked.
            message='Demo paused. The office needs to check availability.'
            return respond(start,503,dict(error=message,ready=False,detail=message))
    return app

def mount(parent, *, enabled=False, origin='', filename='', key=''):
    """No deployment, environment reads or network activity on import."""
    if not enabled:
        return parent
    if not (re.fullmatch(r'https://[a-zA-Z0-9.-]+',origin) and Path(filename).is_absolute() and key):
        raise ValueError('Missing protected demo configuration')
    demo = make_app(origin,filename,provider.transport(key))
    def wrapped(e,start):
        return (demo if e['PATH_INFO'].startswith(ROUTE) else parent)(e,start)
    return wrapped
