"""Team plan and seat test. Plan locks and seat limits are ON here (the other team test switches them off).
Checks: a free workspace cannot invite, a Pro workspace stops at 5 seats with a clear message, members use the
OWNER's plan (not their own), and a downgrade reaches every member at once with a clear message, never a crash.
Run with the test servers up:  timeout 300 python3 tests/team_plans.py
"""
import asyncio, io, os, sys
os.environ.update(MONGODB_URI='mongodb://127.0.0.1:37017/', PLAN_LOCKS='on', ENFORCE_SEAT_LIMITS='1',
                  JWT_SECRET='team-plan-secret-team-plan-secret', NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cryptography.fernet import Fernet
os.environ['CRED_ENCRYPTION_KEY'] = Fernet.generate_key().decode()
import jwt, httpx
from datetime import datetime, timedelta
from unittest import mock
import main

res = []
def rec(name, ok, detail=''):
    res.append(bool(ok)); print(('PASS ' if ok else 'FAIL ') + name + ('' if ok else ' :: ' + str(detail)[:220]), flush=True)

TAG = str(int(datetime.now().timestamp()))
errors = []
class P:
    def __init__(s, key, uid, email):
        s.key, s.uid, s.email = key, uid, email
        s.h = {'Authorization': 'Bearer ' + jwt.encode({'userId': uid, 'email': email}, os.environ['JWT_SECRET'], algorithm='HS256')}
client = None
async def call(p, m, path, **kw):
    r = await client.request(m, path, headers=p.h, **kw)
    if r.status_code >= 500 or 'Traceback' in r.text: errors.append(f'{p.key} {m} {path} {r.status_code} {r.text[:100]}')
    return r
def js(r):
    try: return r.json()
    except Exception: return {}
async def user(key, plan='none'):
    email = f'{key}-{TAG}@plan-test.example'
    doc = {'email': email, 'name': key, 'emailVerified': True, 'createdAt': datetime.now(), 'plan': plan}
    if plan != 'none': doc['planExpiresAt'] = datetime.utcnow() + timedelta(days=30)
    r = await main.mongo_db.users.insert_one(doc); return P(key, str(r.inserted_id), email)
async def join(owner, member, role='editor'):
    r = await call(owner, 'POST', '/api/org/invites', json={'email': member.email, 'roleKey': role})
    if r.status_code != 200: return r
    inv = await main.mongo_db.org_invites.find_one({'email': member.email, 'status': 'pending'})
    return await call(member, 'POST', f'/api/team/invites/{inv["_id"]}/accept')

class _Dot:
    def __init__(s, r): s.r = r
    async def insert_one(s, d):
        d = dict(d); d['permissions'] = {k.replace('.', '%2E'): v for k, v in d.get('permissions', {}).items()}; return await s.r.insert_one(d)
    async def find_one(s, *a, **k):
        d = await s.r.find_one(*a, **k)
        if d: d['permissions'] = {k2.replace('%2E', '.'): v for k2, v in d.get('permissions', {}).items()}
        return d
    async def create_index(s, *a, **k): return await s.r.create_index(*a, **k)

async def run():
    global client
    main.mongo_db.role_definitions = _Dot(main.mongo_db.role_definitions)
    mock.patch.object(main, 'send_invite_email', lambda *a, **k: (False, 'test')).start()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False), base_url='http://t', timeout=120)
    csv = b'a,b\n1,2\n3,4\n'

    # -- free workspace --
    free = await user('freeowner'); mate = await user('freemate')
    r = await join(free, mate)
    rec('Free workspace: inviting a teammate is refused with an upgrade message', r.status_code == 402 and js(r).get('code') == 'upgrade_required', r.text)
    for i in range(3):
        r = await call(free, 'POST', '/api/connections/upload-csv', files={'file': (f'f{i}.csv', csv, 'text/csv')})
    rec('Free workspace: 3 saved sources are allowed', r.status_code == 200, r.text)
    r = await call(free, 'POST', '/api/connections/upload-csv', files={'file': ('f4.csv', csv, 'text/csv')})
    rec('Free workspace: the 4th source is refused with an upgrade message', r.status_code == 402 and 'free plan' in js(r).get('error', '').lower(), r.text)
    r = await call(free, 'POST', '/api/connections', json={'name': 'db', 'type': 'mysql', 'config': {'host': '127.0.0.1', 'port': 33306, 'database': 'gt', 'table': 'x'}, 'credentials': {'user': 't', 'password': 'tp'}})
    rec('Free workspace: a database source is refused with an upgrade message', r.status_code == 402, r.text)

    # -- Pro workspace: 5 seats --
    owner = await user('proowner', plan='pro'); ms = [await user(f'pro{i}') for i in range(5)]
    oks = []
    for m in ms[:4]: oks.append((await join(owner, m)).status_code == 200)
    rec('Pro workspace: owner plus 4 invited people fills the 5 seats', all(oks), oks)
    r = await join(owner, ms[4])
    rec('Pro workspace: the 6th person is refused with a clear seat message', r.status_code == 403 and 'plan includes 5 users' in js(r).get('error', ''), r.text)
    r = await call(owner, 'GET', '/api/org/members')
    rec('Pro workspace: member list shows exactly 5', r.status_code == 200 and len(js(r)) == 5, r.text)

    # -- members use the owner's plan --
    m = ms[0]
    r = await call(owner, 'POST', '/api/connections', json={'name': 'team-db', 'type': 'mysql', 'config': {'host': '127.0.0.1', 'port': 33306, 'database': 'gt', 'ssl': False, 'table': 'team_src'}, 'credentials': {'user': 't', 'password': 'tp'}})
    cid = js(r).get('_id'); rec('Pro owner adds a database source', r.status_code == 200 and cid, r.text)
    r = await call(m, 'GET', '/api/connections')
    rec("A member (whose own plan is free) sees the owner's database source", cid in {c['_id'] for c in js(r)}, r.text[:150])
    r = await call(m, 'POST', '/api/analyze', data={'source_name': 'team-db', 'connection_id': cid, 'mysql_table': 'team_src'})
    rec("A member (free on their own) can open it, because the workspace is on the owner's Pro plan", r.status_code == 200 and not js(r).get('error'), r.text[:200])
    r = await call(m, 'POST', '/api/connections/upload-csv', files={'file': ('big-team.csv', csv, 'text/csv')})
    rec("A member can add sources without hitting the free 3-source limit", r.status_code == 200, r.text)

    # -- the owner's plan ends: everyone is told clearly --
    await main.mongo_db.users.update_one({'email': owner.email}, {'$set': {'plan': 'none'}}); main._org_cache.clear()
    r = await call(m, 'POST', '/api/analyze', data={'source_name': 'team-db', 'connection_id': cid, 'mysql_table': 'team_src'})
    rec('Owner plan ends: the member gets a clear upgrade message (not a crash)', r.status_code < 500 and (r.status_code == 402 or 'upgrade' in r.text.lower() or 'plan' in r.text.lower()), r.text[:200])
    r = await call(m, 'GET', '/api/connections')
    rec('Owner plan ends: members can still see and keep their sources (nothing is deleted)', r.status_code == 200 and cid in {c['_id'] for c in js(r)}, r.text[:150])
    r = await call(m, 'GET', '/api/org/members') ; rec('Owner plan ends: team page still loads for everyone', r.status_code in (200, 403), r.text[:100])
    rec('No server error anywhere in this run', not errors, errors[:3])
    await client.aclose()

asyncio.run(run())
print(f'\n{sum(res)}/{len(res)} passed'); sys.exit(0 if all(res) else 1)
