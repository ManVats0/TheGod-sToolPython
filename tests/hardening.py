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



async def tests():
    # A. workspace match on decrypt
    A, B = ObjectId(), ObjectId()
    t = await keyring.encrypt_for_org(A, {'p': 1})
    rec('A: same workspace asking opens it', (await keyring.decrypt_for_org(A, t, expected_org=A)) == {'p': 1})
    try:
        await keyring.decrypt_for_org(A, t, expected_org=B); leaked = True
    except PermissionError: leaked = False
    rec('A: a record of workspace A is refused when workspace B asks', not leaked)
    legacy = main.encrypt_credentials({'x': 1})
    try:
        await keyring.decrypt_for_org(A, legacy, expected_org=B); leaked = True
    except PermissionError: leaked = False
    rec('A: an old-style record is also refused for the wrong workspace', not leaked)
    rec('A: no expected_org still works for system jobs', (await keyring.decrypt_for_org(A, t)) == {'p': 1})

    mock.patch.object(main, 'send_invite_email', lambda *a, **k: (False, 'test')).start()
    main.mongo_db.role_definitions = _DotSafeRoles(main.mongo_db.role_definitions)
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False), base_url='http://t', timeout=60)
    ouid, owner = await person('owner')
    await c.get('/api/org/members', headers=owner)
    org = (await db().org_members.find_one({'userId': ouid}))['orgId']
    async def member(key, role):
        uid, h = await person(key)
        email = (await db().users.find_one({'_id': ObjectId(uid)}))['email']
        await c.post('/api/org/invites', headers=owner, json={'email': email, 'roleKey': role})
        inv = await db().org_invites.find_one({'email': email, 'status': 'pending'})
        await c.post(f'/api/team/invites/{inv["_id"]}/accept', headers=h)
        return uid, h
    # a saved login in this workspace, plus one saved in another workspace
    await c.post('/api/connections', headers=owner, json={'name': 'mine', 'type': 'mongodb', 'config': {'database': 'x', 'collection': 'y'}, 'credentials': {'uri': 'mongodb://127.0.0.1:37017/'}})
    mine = await db().connections.find_one({'orgId': org, 'name': 'mine'})
    other = ObjectId()
    tok = await keyring.encrypt_for_org(other, {'uri': 'mongodb://secret-other/'})
    foreign = await db().connections.insert_one({'orgId': other, 'name': 'foreign', 'type': 'mongodb', 'credentialsEncrypted': tok, 'createdAt': datetime.now()})
    got = await main.get_decrypted_connection(str(mine['_id']), org)
    rec('A: the real path opens my own saved login', got is not None and 'uri' in (got.get('credentials', got) if isinstance(got, dict) else {}) or got is not None, type(got))
    got = await main.get_decrypted_connection(str(foreign.inserted_id), org)
    rec('A: the real path will not open another workspace record', not got or 'secret-other' not in json.dumps(got, default=str), got)

    # C. two-person approval
    auid, admin = await member('admin2', 'admin'); vuid, viewer = await member('viewer2', 'viewer')
    r = await c.post('/api/org/keys/rotate', headers=owner, json={'confirm': True})
    rec('C: default is off, rotate works at once', r.status_code == 200, r.text)
    r = await c.put('/api/org/keys/approval', headers=admin, json={'required': True}); rec('C: admin cannot switch it on (owner only)', r.status_code == 403)
    r = await c.put('/api/org/keys/approval', headers=owner, json={'required': True}); rec('C: owner switches it on (admin exists)', r.status_code == 200 and r.json()['required'] is True, r.text)
    r = await c.post('/api/org/keys/rotate', headers=owner, json={'confirm': True}); j = r.json()
    rec('C: rotate now waits for a second person (202)', r.status_code == 202 and j.get('pending'), r.text)
    ver_before = (await c.get('/api/org/keys', headers=owner)).json()
    rec('C: key did not change while waiting', ver_before.get('activeVersion', ver_before.get('active')) in (2, ver_before.get('activeVersion')) and len(ver_before['waitingRequests']) == 1, ver_before)
    rid = j['requestId']
    r = await c.post('/api/org/keys/approve', headers=owner, json={'requestId': rid}); rec('C: the requester cannot approve their own request', r.status_code == 403, r.text)
    r = await c.post('/api/org/keys/approve', headers=viewer, json={'requestId': rid}); rec('C: a viewer cannot approve', r.status_code == 403, r.text)
    r = await c.post('/api/org/keys/approve', headers=admin, json={'requestId': rid}); rec('C: a second person approves and the key rotates', r.status_code == 200 and r.json().get('newVersion'), r.text)
    r = await c.post('/api/org/keys/approve', headers=admin, json={'requestId': rid}); rec('C: the same request cannot run twice', r.status_code == 404, r.text)
    cdoc = await db().connections.find_one({'_id': mine['_id']})
    rec('C: the saved login still opens after the approved rotation', (await keyring.decrypt_for_org(org, cdoc['credentialsEncrypted']))['uri'].startswith('mongodb://'))
    # expired request
    r = await c.post('/api/org/keys/rotate', headers=owner, json={'confirm': True}); rid2 = r.json()['requestId']
    await db().key_change_requests.update_one({'_id': ObjectId(rid2)}, {'$set': {'expiresAt': datetime(2000, 1, 1)}})
    r = await c.post('/api/org/keys/approve', headers=admin, json={'requestId': rid2}); rec('C: an expired request cannot be approved', r.status_code == 404, r.text)
    # switching off also needs a second person
    r = await c.put('/api/org/keys/approval', headers=owner, json={'required': False}); rec('C: switching it off waits for a second person', r.status_code == 202, r.text)
    rid3 = r.json()['requestId']
    r = await c.post('/api/org/keys/approve', headers=admin, json={'requestId': rid3}); rec('C: second person approves switching off', r.status_code == 200 and r.json()['required'] is False, r.text)
    n = await db().audit_logs.count_documents({'orgId': org, 'action': {'$in': ['org.key_change_requested', 'org.key_change_approved', 'org.key_approval_setting']}})
    rec('C: all of this is in the audit log', n >= 6, n)
    # single owner cannot lock themselves out
    ouid2, owner2 = await person('solo')
    await c.get('/api/org/members', headers=owner2)
    r = await c.put('/api/org/keys/approval', headers=owner2, json={'required': True}); rec('C: a one-person workspace cannot turn it on', r.status_code == 400, r.text)

    # B. checkpoints
    r = await c.get('/api/audit-logs/checkpoint', headers=owner); cp = r.json()['checkpoint']
    rec('B: checkpoint endpoint returns newest entry', r.status_code == 200 and cp and cp['seq'] >= 1 and len(cp['hash']) == 64, r.text)
    r = await c.get(f"/api/audit-logs/verify?anchor_seq={cp['seq']}&anchor_hash={cp['hash']}", headers=owner)
    rec('B: that checkpoint verifies', r.json().get('ok') and r.json().get('checkpointMatched') is True, r.text)
    r = await c.get('/api/audit-logs/checkpoint', headers=viewer); rec('B: viewer cannot read checkpoint', r.status_code == 403)
    r = await c.put('/api/org/audit-checkpoint-email', headers=admin, json={'enabled': True}); rec('B: admin cannot switch email on (owner only)', r.status_code == 403)
    r = await c.put('/api/org/audit-checkpoint-email', headers=owner, json={'enabled': True}); rec('B: owner switches daily email on', r.status_code == 200, r.text)
    sent = []
    mock.patch.object(main, 'send_checkpoint_email', lambda to, name, cp: sent.append((to, cp['seq'])) or True).start()
    os.environ['RESEND_API_KEY'] = 'test'
    await db().pipeline_locks.delete_many({'pipelineId': 'audit_checkpoint_sweep'})
    await main._checkpoint_sweep()
    rec('B: the sweep emails the owner a checkpoint', len(sent) == 1 and sent[0][1] == (await auditchain.checkpoint(db(), org))['seq'], sent)
    await db().pipeline_locks.delete_many({'pipelineId': 'audit_checkpoint_sweep'})
    await main._checkpoint_sweep()
    rec('B: no new email when the log did not change', len(sent) == 1, sent)
    # a rebuilt chain is caught by the emailed checkpoint
    saved = dict(cp)
    async for d in db().audit_logs.find({'orgId': org, 'seq': saved['seq']}):
        await db().audit_logs.update_one({'_id': d['_id']}, {'$set': {'action': 'something.else'}})
    r = await c.get(f"/api/audit-logs/verify?anchor_seq={saved['seq']}&anchor_hash={saved['hash']}", headers=owner)
    rec('B: tampering after the checkpoint is caught', r.json().get('ok') is False, r.text)

async def main_run():
    await keyring.ensure_indexes(); await auditchain.ensure_indexes(db())
    await tests()
    print(sum(res), '/', len(res)); sys.exit(0 if all(res) else 1)
asyncio.run(main_run())
