"""Per-workspace keys and the tamper-evident audit log.
Run with the test servers up:  timeout 300 python3 tests/team_keys_audit.py
"""
import asyncio, json, os, sys
os.environ.update(MONGODB_URI='mongodb://127.0.0.1:37017/', PLAN_LOCKS='off', JWT_SECRET='keys-audit-secret-keys-audit-secret',
                  NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cryptography.fernet import Fernet
MASTER = Fernet.generate_key().decode()
os.environ['CRED_ENCRYPTION_KEY'] = MASTER
import jwt, httpx
from bson import ObjectId
from datetime import datetime
import main, keyring, auditchain

res = []
def rec(n, ok, d=''):
    res.append(bool(ok)); print(('PASS ' if ok else 'FAIL ') + n + ('' if ok else ' :: ' + str(d)[:300]), flush=True)
db = lambda: main.mongo_db
TAG = str(int(datetime.now().timestamp()))

async def keys_tests():
    A, B = ObjectId(), ObjectId()
    t = await keyring.encrypt_for_org(A, {'password': 'p1'})
    rec('new token has the workspace key version', t.startswith('k2.1.'), t[:12])
    rec('same workspace opens it', (await keyring.decrypt_for_org(A, t)) == {'password': 'p1'})
    try:
        await keyring.decrypt_for_org(B, t); other = True
    except Exception: other = False
    rec('another workspace cannot open it', not other)
    legacy = main.encrypt_credentials({'x': 1})
    rec('an old token (master key only) still opens', (await keyring.decrypt_for_org(A, legacy)) == {'x': 1})
    doc = await db().org_keys.find_one({'orgId': A, 'version': 1})
    master = Fernet(MASTER.encode())
    rec('the workspace key is stored locked, not in the clear', doc['wrapped'] and master.decrypt(doc['wrapped'].encode()) != doc['wrapped'].encode() and 'raw' not in doc)
    C = ObjectId()
    ts = await asyncio.gather(*[keyring.encrypt_for_org(C, {'n': i}) for i in range(12)])
    n = await db().org_keys.count_documents({'orgId': C})
    outs = [await keyring.decrypt_for_org(C, x) for x in ts]
    ok = all(o['n'] == i for i, o in enumerate(outs))
    rec('12 first saves at once make exactly one key, and all open', n == 1 and ok, n)
    t0 = await keyring.encrypt_for_org(None, {'old': True})
    rec('no workspace: falls back to the master key and opens', not t0.startswith('k2.') and (await keyring.decrypt_for_org(None, t0)) == {'old': True})
    # rotation
    R = ObjectId()
    toks = [await keyring.encrypt_for_org(R, {'i': i}) for i in range(3)] + [main.encrypt_credentials({'i': 3})]
    ids = []
    for i, tk in enumerate(toks):
        ids.append((await db().connections.insert_one({'orgId': R, 'name': f'c{i}', 'credentialsEncrypted': tk})).inserted_id)
    await db().connections.insert_one({'orgId': R, 'name': 'empty', 'credentialsEncrypted': ''})
    s0 = await keyring.status(R)
    rec('status: 4 logins, 3 on key 1, 1 on the master key only', s0['loginsSaved'] == 4 and s0['onActiveKey'] == 3 and s0['onMasterKeyOnly'] == 1, s0)
    old_tok = toks[0]
    out = await keyring.rotate(R)
    rec('rotate: new version 2, 4 logins re-locked, none failed', out['newVersion'] == 2 and out['reLocked'] == 4 and out['failed'] == [], out)
    rec('rotate: old key 1 destroyed', out['oldKeysDestroyed'] == [1], out)
    vals = []
    for i, cid in enumerate(ids):
        c = await db().connections.find_one({'_id': cid})
        vals.append(((await keyring.decrypt_for_org(R, c['credentialsEncrypted']))['i'], c['credentialsEncrypted'].startswith('k2.2.')))
    rec('rotate: every login still opens, all on key 2', vals == [(0, True), (1, True), (2, True), (3, True)], vals)
    k1 = await db().org_keys.find_one({'orgId': R, 'version': 1})
    rec('destroyed key has no key material left', k1['status'] == 'destroyed' and k1['wrapped'] is None)
    keyring._cache.clear()
    try:
        await keyring.decrypt_for_org(R, old_tok); still = True
    except Exception: still = False
    rec('a copy of an old token no longer opens', not still)
    s1 = await keyring.status(R)
    rec('status after: all 4 on key 2, none older', s1['activeVersion'] == 2 and s1['onActiveKey'] == 4 and s1['onOlderKey'] == 0 and s1['onMasterKeyOnly'] == 0, s1)
    # a login saved on the old key after rotation started must keep that key alive
    R2 = ObjectId()
    tk = await keyring.encrypt_for_org(R2, {'z': 1})
    cid = (await db().connections.insert_one({'orgId': R2, 'credentialsEncrypted': tk})).inserted_id
    orig_update = db().connections.update_one
    class Racy:
        def __getattr__(s, n): return getattr(db().connections, n)
        async def update_one(s, f, u, *a, **k):
            await db().connections.update_one({'_id': f['_id']}, {'$set': {'credentialsEncrypted': tk + 'x'}})   # changed under us
            return await orig_update(f, u, *a, **k)
    real = db().connections
    class DB2:
        connections = Racy(); org_keys = db().org_keys
    keyring._dbf = lambda: DB2
    out2 = await keyring.rotate(R2)
    keyring._dbf = lambda: main.mongo_db
    rec('rotate: a login changed during rotation is reported, old key kept', out2['failed'] == [str(cid)] and out2['oldKeysDestroyed'] == [], out2)
    n = await keyring.destroy_all(R)
    keyring._cache.clear()
    try:
        await keyring.decrypt_for_org(R, (await db().connections.find_one({'_id': ids[0]}))['credentialsEncrypted']); op = True
    except Exception: op = False
    rec('destroy_all: nothing of that workspace opens any more', n >= 2 and not op, n)

async def audit_tests():
    D = db()
    async def mk(org, n, **kw):
        for i in range(n):
            await auditchain.write(D, {'userId': 'u1', 'orgId': org, 'actorId': 'u1', 'actorType': 'user', 'action': f'act.{i}', 'category': 'x',
                'resourceType': 'r', 'resourceId': str(i), 'resourceName': '', 'status': 'success', 'severity': 'info',
                'changes': None, 'metadata': kw.get('meta', {'i': i}), 'correlationId': None, 'createdAt': datetime.now()})
    O = ObjectId(); await mk(O, 5)
    v = await auditchain.verify(D, O)
    rec('5 entries: chain verifies, 5 checked, checkpoint seq 5', v['ok'] and v['checked'] == 5 and v['checkpoint']['seq'] == 5, v)
    cp = v['checkpoint']
    e3 = await D.audit_logs.find_one({'orgId': O, 'seq': 3})
    await D.audit_logs.update_one({'_id': e3['_id']}, {'$set': {'action': 'something.else'}})
    v = await auditchain.verify(D, O)
    rec('editing an entry is found at the right place', not v['ok'] and any(p['seq'] == 3 and 'changed' in p['problem'] for p in v['problems']), v)
    await D.audit_logs.update_one({'_id': e3['_id']}, {'$set': {'action': e3['action']}})
    e2 = await D.audit_logs.find_one({'orgId': O, 'seq': 2})
    await D.audit_logs.update_one({'_id': e2['_id']}, {'$set': {'metadata': {'i': 999}}})
    v = await auditchain.verify(D, O)
    rec('editing the details of an entry is found', not v['ok'] and any(p['seq'] == 2 for p in v['problems']), v)
    await D.audit_logs.update_one({'_id': e2['_id']}, {'$set': {'metadata': e2['metadata']}})
    rec('putting it back makes the chain whole again', (await auditchain.verify(D, O))['ok'])
    await D.audit_logs.delete_one({'_id': e3['_id']})
    v = await auditchain.verify(D, O)
    rec('deleting a middle entry is found', not v['ok'] and any(p['seq'] == 3 and 'missing' in p['problem'] for p in v['problems']), v)
    O2 = ObjectId(); await mk(O2, 4)
    last = await D.audit_logs.find_one({'orgId': O2, 'seq': 4}); await D.audit_logs.delete_one({'_id': last['_id']})
    v = await auditchain.verify(D, O2)
    rec('cutting off the newest entry is found (checkpoint kept by us)', not v['ok'] and any('newest' in p['problem'] for p in v['problems']), v)
    O3 = ObjectId(); await mk(O3, 3)
    first = await D.audit_logs.find_one({'orgId': O3, 'seq': 1}); await D.audit_logs.delete_one({'_id': first['_id']})
    v = await auditchain.verify(D, O3)
    rec('deleting the first entry is found', not v['ok'] and any('missing' in p['problem'] for p in v['problems']), v)
    # an attacker who edits AND rebuilds the whole chain
    O4 = ObjectId(); await mk(O4, 4)
    cp4 = (await auditchain.verify(D, O4))['checkpoint']
    docs = await D.audit_logs.find({'orgId': O4}).sort('seq', 1).to_list(length=50)
    prev = auditchain.GENESIS
    for d in docs:
        d['action'] = 'forged' if d['seq'] == 2 else d['action']
        h = auditchain.hash_of(d, d['seq'], prev)
        await D.audit_logs.update_one({'_id': d['_id']}, {'$set': {'action': d['action'], 'prevHash': prev, 'hash': h}}); prev = h
    await D.audit_heads.update_one({'_id': str(O4)}, {'$set': {'hash': prev}})
    v0 = await auditchain.verify(D, O4)
    rec('LIMIT: a full rebuild by someone with database access looks clean on its own', v0['ok'], v0)
    v1 = await auditchain.verify(D, O4, anchor_seq=cp4['seq'], anchor_hash=cp4['hash'])
    rec('...but the checkpoint you kept elsewhere catches it', not v1['ok'] and v1['checkpointMatched'] is False, v1)
    v2 = await auditchain.verify(D, O)   # untouched positive control with a good anchor
    # concurrency
    O5 = ObjectId()
    await asyncio.gather(*[mk(O5, 1, meta={'k': k}) for k in range(30)])
    seqs = sorted([d['seq'] async for d in D.audit_logs.find({'orgId': O5, 'seq': {'$exists': True}})])
    v = await auditchain.verify(D, O5)
    rec('30 writes at once: seq 1..30 each once, chain whole', seqs == list(range(1, 31)) and v['ok'], (len(seqs), v['problems']))
    O6 = ObjectId(); await mk(O5, 0); await mk(O6, 3)
    v6 = await auditchain.verify(D, O6)
    rec('workspaces have separate chains, each from 1', v6['ok'] and v6['checked'] == 3 and v6['checkpoint']['seq'] == 3)
    # old entries without a fingerprint
    O7 = ObjectId()
    await D.audit_logs.insert_one({'orgId': O7, 'userId': 'u', 'action': 'old.one', 'createdAt': datetime.now()})
    await D.audit_logs.insert_one({'orgId': O7, 'userId': 'u', 'action': 'old.two', 'createdAt': datetime.now()})
    await mk(O7, 2)
    v7 = await auditchain.verify(D, O7)
    rec('older entries are counted, not checked; new ones start at 1', v7['ok'] and v7['unprotectedEarlier'] == 2 and v7['checked'] == 2, v7)
    # data types that need care
    O8 = ObjectId()
    await mk(O8, 1, meta={'when': datetime(2026, 1, 2, 3, 4, 5, 678901), 'id': ObjectId(), 'n': 3, 'f': 2.5, 'u': 'é日本', 'nested': {'a': [1, 2, {'b': None}]}})
    v8 = await auditchain.verify(D, O8)
    rec('dates, ids, numbers, unicode and nested data do not cause a false alarm', v8['ok'], v8)
    await auditchain.write(D, {'userId': 'u', 'orgId': None, 'action': 'no.org', 'createdAt': datetime.now(), 'metadata': {}})
    rec('an entry with no workspace is still saved', await D.audit_logs.count_documents({'action': 'no.org', 'orgId': None}) >= 1)

def hdr(uid, email): return {'Authorization': 'Bearer ' + jwt.encode({'userId': uid, 'email': email}, os.environ['JWT_SECRET'], algorithm='HS256')}
async def person(key):
    email = f'{key}-{TAG}@keys-test.example'
    r = await db().users.insert_one({'email': email, 'name': key, 'emailVerified': True, 'createdAt': datetime.now(), 'plan': 'pro'})
    return str(r.inserted_id), hdr(str(r.inserted_id), email)

from unittest import mock
class _DotSafeRoles:
    """The test database (FerretDB) refuses '.' in field names, real MongoDB accepts them. This stand-in stores
    permission names with the dot swapped, and swaps back on read, so the server code runs unchanged."""
    def __init__(s, real): s.r = real
    @staticmethod
    def _enc(d):
        d = dict(d); d['permissions'] = {k.replace('.', '%2E'): v for k, v in d.get('permissions', {}).items()}; return d
    async def insert_one(s, d): return await s.r.insert_one(s._enc(d))
    async def find_one(s, *a, **k):
        d = await s.r.find_one(*a, **k)
        if d: d['permissions'] = {k2.replace('%2E', '.'): v for k2, v in d.get('permissions', {}).items()}
        return d
    async def create_index(s, *a, **k): return await s.r.create_index(*a, **k)


async def api_tests():
    main.mongo_db.role_definitions = _DotSafeRoles(main.mongo_db.role_definitions)
    mock.patch.object(main, 'send_invite_email', lambda *a, **k: (False, 'test')).start()
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False), base_url='http://t', timeout=60)
    ouid, owner = await person('owner')
    r = await c.get('/api/org/members', headers=owner)
    org = (await db().org_members.find_one({'userId': ouid}))['orgId']
    async def member(key, role):
        uid, h = await person(key)
        email = (await db().users.find_one({'_id': ObjectId(uid)}))['email']
        await c.post('/api/org/invites', headers=owner, json={'email': email, 'roleKey': role})
        inv = await db().org_invites.find_one({'email': email, 'status': 'pending'})
        rr = await c.post(f'/api/team/invites/{inv["_id"]}/accept', headers=h)
        if rr.status_code != 200: print('invite problem', rr.text[:150])
        return uid, h
    r = await c.get('/api/org/keys', headers=owner)
    rec('owner: GET /api/org/keys works', r.status_code == 200 and r.json().get('loginsSaved') == 0, r.text)
    auid, admin = await member('admin', 'admin'); vuid, viewer = await member('viewer', 'viewer')
    # a real source saved through the API gets a workspace key
    r = await c.post('/api/connections', headers=owner, json={'name': 'mongo-test', 'type': 'mongodb', 'config': {'database': 'x', 'collection': 'y'}, 'credentials': {'uri': 'mongodb://127.0.0.1:37017/'}})
    cdoc = await db().connections.find_one({'orgId': org, 'name': 'mongo-test'})
    rec('a source saved through the API is locked with the workspace key', cdoc and cdoc['credentialsEncrypted'].startswith('k2.1.'), (r.status_code, r.text[:150]))
    r = await c.get('/api/org/keys', headers=admin); rec('admin can see key status', r.status_code == 200 and r.json()['onActiveKey'] == 1, r.text)
    r = await c.get('/api/org/keys', headers=viewer); rec('viewer cannot see key status', r.status_code == 403)
    r = await c.post('/api/org/keys/rotate', headers=admin, json={'confirm': True}); rec('admin cannot rotate (owner only)', r.status_code == 403)
    r = await c.post('/api/org/keys/rotate', headers=owner, json={}); rec('rotate without confirm is refused', r.status_code == 400)
    r = await c.post('/api/org/keys/rotate', headers=owner, json={'confirm': True})
    j = r.json(); rec('owner rotates: key 2, 1 login re-locked', r.status_code == 200 and j['newVersion'] == 2 and j['reLocked'] == 1 and j['failed'] == [], r.text)
    cdoc = await db().connections.find_one({'orgId': org, 'name': 'mongo-test'})
    rec('the source still opens with the new key', (await keyring.decrypt_for_org(org, cdoc['credentialsEncrypted']))['uri'].startswith('mongodb://'))
    r = await c.get('/api/audit-logs/verify', headers=owner); v = r.json()
    rec('audit verify: chain whole, and the rotation is in the log', r.status_code == 200 and v['ok'] and await db().audit_logs.count_documents({'orgId': org, 'action': 'org.key_rotated'}) == 1, r.text)
    r = await c.get('/api/audit-logs/verify', headers=viewer); rec('viewer cannot verify the log', r.status_code == 403)
    r = await c.get('/api/audit-logs/verify'); rec('signed out is refused', r.status_code == 401)
    cp = v['checkpoint']
    r = await c.get(f"/api/audit-logs/verify?anchor_seq={cp['seq']}&anchor_hash={cp['hash']}", headers=owner)
    rec('verify with your saved checkpoint matches', r.json().get('checkpointMatched') is True, r.text)
    r = await c.get(f"/api/audit-logs/verify?anchor_seq={cp['seq']}&anchor_hash=" + 'f' * 64, headers=owner)
    rec('verify with a wrong checkpoint fails', r.json().get('ok') is False and r.json().get('checkpointMatched') is False, r.text)
    # the real removal path: after removal the person has no access to this workspace
    r = await c.get('/api/connections', headers=viewer); before = [x.get('name') for x in (r.json() if r.status_code == 200 else [])]
    r = await c.delete(f'/api/org/members/{vuid}', headers=owner)
    r2 = await c.get('/api/connections', headers=viewer); after = [x.get('name') for x in (r2.json() if r2.status_code == 200 else [])]
    rec('removed member sees the workspace source before, and not after', 'mongo-test' in before and 'mongo-test' not in after, (before, after, r.status_code))
    r = await c.get('/api/org/keys', headers=viewer)
    rec('removed member gets none of this workspace key info', r.status_code != 200 or r.json().get('loginsSaved') in (0, None), r.text[:150])

async def main_run():
    await keyring.ensure_indexes(); await auditchain.ensure_indexes(db())
    await keys_tests(); await audit_tests(); await api_tests()
    print(sum(res), '/', len(res)); sys.exit(0 if all(res) else 1)
asyncio.run(main_run())
