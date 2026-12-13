"""Team access test. A real owner invites an admin, a steward, an editor and a viewer through the real invite
flow, everybody signs in with a real login token, and we check that:
  - every member sees the same shared data sources and files, and nobody sees a server error
  - each role can do exactly what its role allows, and is told plainly when it cannot
  - a restricted source is hidden from people who are not on it
  - an outsider from another team sees nothing
  - role changes and removing a member take effect straight away
Run with the test servers up:  timeout 600 python3 tests/team_access.py
"""
import asyncio, io, json, os, sys, threading, http.server
os.environ.update(MONGODB_URI='mongodb://127.0.0.1:37017/', PLAN_LOCKS='off', JWT_SECRET='team-test-secret',
                  NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost',
                  AWS_ENDPOINT_URL='http://127.0.0.1:5055', AWS_ACCESS_KEY_ID='test', AWS_SECRET_ACCESS_KEY='test', AWS_DEFAULT_REGION='us-east-1')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cryptography.fernet import Fernet
os.environ['CRED_ENCRYPTION_KEY'] = Fernet.generate_key().decode()
import jwt, httpx, boto3
import pandas as pd, numpy as np
from bson import ObjectId
from datetime import datetime
from unittest import mock
from motor.motor_asyncio import AsyncIOMotorClient
import main

res = []
def rec(name, ok, detail=''):
    res.append(dict(test=name, passed=bool(ok)))
    print(('PASS ' if ok else 'FAIL ') + name + (' :: ' + str(detail)[:220] if (detail and not ok) else ''), flush=True)

SECRET = os.environ['JWT_SECRET']
TAG = str(int(datetime.now().timestamp()))
MY = dict(host='127.0.0.1', port=33306, database='gt', ssl=False); MYC = dict(user='t', password='tp')
PG = dict(host='127.0.0.1', port=35432, database='gt', ssl=False); PGC = dict(user='pgu', password='pgpass')
MURI = 'mongodb://127.0.0.1:37017/'
AWS = dict(region='us-east-1'); AWSC = dict(accessKeyId='test', secretAccessKey='test')
ROLES = ['owner', 'admin', 'steward', 'editor', 'viewer']
CAN_RUN = {'owner', 'admin', 'steward', 'editor'}      # analysis.run, connection.create, pipeline.create, pipeline.execute

def data(n=465):
    rng = np.random.default_rng(3)
    return pd.DataFrame({'id': range(1, n + 1), 'name': [f'Cust é{i % 150}' for i in range(n)],
                         'amount': np.round(rng.random(n) * 500, 2)})
def csvtext(df):
    b = io.StringIO(); df.to_csv(b, index=False); return b.getvalue()

server_errors = []
class Person:
    def __init__(s, key, uid, email):
        s.key, s.uid, s.email = key, uid, email
        s.h = {'Authorization': 'Bearer ' + jwt.encode({'userId': uid, 'email': email}, SECRET, algorithm='HS256')}

client = None
async def call(p, method, path, **kw):
    r = await client.request(method, path, headers=p.h, **kw)
    if r.status_code >= 500 or 'Traceback' in r.text or 'Internal Server Error' in r.text:
        server_errors.append(f'{p.key} {method} {path} -> {r.status_code} {r.text[:120]}')
    return r
def js(r):
    try: return r.json()
    except Exception: return {}
def plain_error(r):
    j = js(r); e = j.get('error') if isinstance(j, dict) else None
    return bool(e) and 'unknown' not in str(e).lower() and 'traceback' not in str(e).lower()

async def new_user(key, verified=True):
    email = f'{key}-{TAG}@team-test.example'
    r = await main.mongo_db.users.insert_one({'email': email, 'name': key, 'emailVerified': verified, 'createdAt': datetime.now()})
    return Person(key, str(r.inserted_id), email)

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

async def run():
    global client
    main.mongo_db.role_definitions = _DotSafeRoles(main.mongo_db.role_definitions)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False), base_url='http://t', timeout=120)
    async def no_mail(*a, **k): return (False, 'test')
    mock.patch.object(main, 'send_invite_email', lambda *a, **k: (False, 'test')).start()

    # ---- a real source of data, in six kinds ----
    df = data()
    import pymysql
    await main.mysql_write_table({**MY, **MYC, 'table': 'team_src', 'csvData': csvtext(df), 'mode': 'replace'}); main._destination_last_write.clear()
    await main.postgres_write_table({**PG, **PGC, 'table': 'team_src', 'csvData': csvtext(df), 'mode': 'replace'}); main._destination_last_write.clear()
    await main.mysql_write_table({**MY, **MYC, 'table': 'team_out', 'csvData': csvtext(df.head(3)), 'mode': 'replace'}); main._destination_last_write.clear()
    mc = AsyncIOMotorClient(MURI); await mc['team'].src.drop(); await mc['team'].src.insert_many(json.loads(df.to_json(orient='records')))
    s3 = boto3.client('s3')
    try: s3.create_bucket(Bucket='team-bucket')
    except Exception: pass
    s3.put_object(Bucket='team-bucket', Key='src.csv', Body=csvtext(df).encode())
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            b = json.dumps(df.to_dict('records')).encode(); self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(b)
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 38082), H); threading.Thread(target=srv.serve_forever, daemon=True).start()

    # ---- people ----
    P = {k: await new_user(k) for k in ROLES}
    X = await new_user('outsider')
    unverified = await new_user('unverified', verified=False)
    O = P['owner']
    r = await call(O, 'GET', '/api/org/members')
    rec('Owner opens the team page without an error', r.status_code == 200 and len(js(r)) == 1, r.text[:150])

    # ---- invites through the real flow ----
    for role in ROLES[1:]:
        r = await call(O, 'POST', '/api/org/invites', json={'email': P[role].email, 'roleKey': role})
        inv = await main.mongo_db.org_invites.find_one({'email': P[role].email, 'status': 'pending'})
        rr = await call(P[role], 'POST', f'/api/team/invites/{inv["_id"]}/accept')
        rec(f'{role}: invited by the owner and joins the team', r.status_code == 200 and rr.status_code == 200 and js(rr).get('roleKey') == role, rr.text[:150])
    r = await call(O, 'POST', '/api/org/invites', json={'email': unverified.email, 'roleKey': 'viewer'})
    inv = await main.mongo_db.org_invites.find_one({'email': unverified.email, 'status': 'pending'})
    rr = await call(unverified, 'POST', f'/api/team/invites/{inv["_id"]}/accept')
    rec('A person who has not verified their email cannot join, and is told why', rr.status_code == 403 and plain_error(rr), rr.text[:150])
    rr = await call(X, 'POST', f'/api/team/invites/{inv["_id"]}/accept')
    rec('Someone else cannot use an invitation meant for another email', rr.status_code == 404 and plain_error(rr), rr.text[:150])
    inv2 = await main.mongo_db.org_invites.find_one({'email': P['editor'].email})
    rr = await call(P['editor'], 'POST', f'/api/team/invites/{inv2["_id"]}/accept')
    rec('Using an invitation a second time is refused with a clear message', rr.status_code in (404, 409) and plain_error(rr), rr.text[:150])
    await call(O, 'DELETE', f'/api/org/invites/{inv["_id"]}')
    r = await call(O, 'GET', '/api/org/members')
    members = js(r)
    rec('Owner sees all 5 members with the right roles', r.status_code == 200 and sorted(m['roleKey'] for m in members) == sorted(ROLES), [m['roleKey'] for m in members])
    r = await call(P['viewer'], 'GET', '/api/org/members')
    rec('A viewer cannot list the members, and is told it is a role limit', r.status_code == 403 and 'role' in js(r).get('error', ''), r.text[:150])

    # ---- the owner adds data sources through the real endpoint ----
    owner_ids = {}
    r = await call(O, 'POST', '/api/connections/upload-csv', files={'file': ('team-file.csv', csvtext(df).encode(), 'text/csv')})
    owner_ids['csv'] = js(r).get('_id'); rec('Owner uploads a CSV file', r.status_code == 200 and owner_ids['csv'], r.text[:150])
    spec = {'mysql': ('mysql', {**MY, 'table': 'team_src'}, MYC), 'postgres': ('postgres', {**PG, 'table': 'team_src'}, PGC),
            'mongodb': ('mongodb', {'database': 'team', 'collection': 'src'}, {'uri': MURI}),
            's3': ('aws', {**AWS, 'service': 's3', 'bucket': 'team-bucket', 'table': 'src.csv'}, AWSC),
            'rest': ('rest', {'base_url': 'http://127.0.0.1:38082', 'endpoint': '/rows'}, {})}
    for key, (typ, cfg, cr) in spec.items():
        r = await call(O, 'POST', '/api/connections', json={'name': f'team-{key}', 'type': typ, 'config': cfg, 'credentials': cr})
        owner_ids[key] = js(r).get('_id'); rec(f'Owner adds a {key} data source', r.status_code == 200 and owner_ids[key], r.text[:150])
    ids = set(owner_ids.values())
    tables = {'csv': '', 'mysql': 'team_src', 'postgres': 'team_src', 'mongodb': 'src', 's3': '', 'rest': ''}

    # ---- everyone sees the same shared sources, and no secrets ----
    for role in ROLES:
        r = await call(P[role], 'GET', '/api/connections')
        got = {c['_id'] for c in js(r)} if r.status_code == 200 else set()
        leaked = 'credentialsEncrypted' in r.text or 'teampass' in r.text or 'pgpass' in r.text
        rec(f'{role}: sees every shared data source (6 of 6) and no passwords', r.status_code == 200 and ids <= got and not leaked, f'{len(got & ids)} of {len(ids)}')

    # ---- everyone can open the data they are allowed to analyse ----
    async def analyse(p, key):
        data_ = {'source_name': f'team-{key}', 'connection_id': owner_ids[key], 'mysql_table': tables[key]}
        return await call(p, 'POST', '/api/analyze', data=data_)
    for key in owner_ids:
        for role in ROLES:
            r = await analyse(P[role], key); j = js(r)
            if role in CAN_RUN:
                ok = r.status_code == 200 and not j.get('error') and (j.get('shape') or [0])[0] == 465
                rec(f'{role}: opens the shared {key} source and sees all 465 rows', ok, r.text[:160])
            else:
                rec(f'{role}: analysing the {key} source is refused with a clear role message, not an error', r.status_code == 403 and 'role' in j.get('error', ''), r.text[:160])

    # ---- a shared uploaded file: the cleaned/original copy is downloadable by members ----
    r = await analyse(P['editor'], 'csv'); of = js(r).get('original_file', '')
    d = await client.get(of)
    rec('Editor can download the analysed copy of the shared file', d.status_code == 200 and len(pd.read_csv(io.StringIO(d.text))) == 465, d.status_code)

    # ---- what each role may create ----
    created = {}
    for role in ROLES:
        r = await call(P[role], 'POST', '/api/connections/upload-csv', files={'file': (f'{role}-file.csv', csvtext(df.head(20)).encode(), 'text/csv')})
        if role in CAN_RUN:
            created[role] = js(r).get('_id'); rec(f'{role}: can add a data source', r.status_code == 200 and created[role], r.text[:150])
        else:
            rec(f'{role}: adding a data source is refused with a clear role message', r.status_code == 403 and 'role' in js(r).get('error', ''), r.text[:150])
    for role in ROLES:  # a source added by one person is visible to all the others
        r = await call(P[role], 'GET', '/api/connections'); names = {c['name'] for c in js(r)}
        want = {f'{k}-file.csv' for k in CAN_RUN}
        rec(f'{role}: sees the sources added by the other members', want <= names, sorted(want - names))
    r = await call(P['editor'], 'DELETE', f'/api/connections/{owner_ids["csv"]}')
    rec("Editor cannot delete the owner's source, and is told why", r.status_code == 403 and 'role' in js(r).get('error', ''), r.text[:150])
    r = await call(P['editor'], 'DELETE', f'/api/connections/{created["editor"]}')
    rec('Editor can delete a source they added themselves', r.status_code == 200 and js(r).get('success'), r.text[:150])
    r = await call(P['admin'], 'DELETE', f'/api/connections/{created["steward"]}')
    rec("Admin can delete another member's source", r.status_code == 200 and js(r).get('success'), r.text[:150])

    # ---- pipelines are shared too ----
    body = {'name': 'team pipeline', 'sourceConnectionId': owner_ids['mysql'], 'destinationConnectionId': owner_ids.get('out'),
            'destinationMode': 'replace', 'transformations': [{'type': 'remove_duplicates'}], 'isActive': False}
    r = await call(O, 'POST', '/api/connections', json={'name': 'team-out', 'type': 'mysql', 'config': {**MY, 'table': 'team_out'}, 'credentials': MYC})
    owner_ids['out'] = js(r).get('_id'); body['destinationConnectionId'] = owner_ids['out']
    pids = {}
    for role in ROLES:
        r = await call(P[role], 'POST', '/api/pipelines', json={**body, 'name': f'pipe-{role}'})
        if role in CAN_RUN:
            pids[role] = js(r).get('_id') or js(r).get('id'); rec(f'{role}: can save a pipeline', r.status_code == 200 and pids[role], r.text[:150])
        else:
            rec(f'{role}: saving a pipeline is refused with a clear role message', r.status_code == 403 and 'role' in js(r).get('error', ''), r.text[:150])
    for role in ROLES:
        r = await call(P[role], 'GET', '/api/pipelines'); names = {p['name'] for p in js(r)} if r.status_code == 200 else set()
        rec(f'{role}: sees the pipelines everyone saved', {f'pipe-{k}' for k in CAN_RUN} <= names, sorted(names))
    for role in ROLES:
        main._destination_last_write.clear()
        pid = pids['editor']
        r = await call(P[role], 'POST', f'/api/pipelines/{pid}/execute'); j = js(r)
        if role in CAN_RUN:
            rec(f"{role}: can run the editor's pipeline on the shared source", r.status_code == 200 and j.get('status') == 'success', r.text[:200])
        else:
            rec(f'{role}: running a pipeline is refused with a clear role message', r.status_code == 403 and 'role' in j.get('error', ''), r.text[:150])
    for role in ROLES:
        r = await call(P[role], 'GET', f'/api/pipelines/{pids["editor"]}/runs'); runs = js(r)
        rec(f'{role}: sees the run history of the shared pipeline ({len(runs) if isinstance(runs, list) else "?"} runs)', r.status_code == 200 and isinstance(runs, list) and len(runs) >= len(CAN_RUN), r.text[:150])

    # ---- shared analysis results and catalog notes ----
    r = await call(P['editor'], 'POST', '/api/analysis-results', json={'source_name': 'team-mysql', 'connection_id': owner_ids['mysql'], 'result': {'shape': [465, 3], 'quality_score': 80}})
    rec('Editor saves an analysis result', r.status_code == 200 and not js(r).get('error'), r.text[:150])
    for role in ROLES:
        r = await call(P[role], 'GET', '/api/analysis-results'); rows = js(r)
        rec(f'{role}: sees the saved analysis result', r.status_code == 200 and isinstance(rows, list) and any('team-mysql' in json.dumps(x) for x in rows), r.text[:150])
    r = await call(P['editor'], 'POST', '/api/catalog', json={'source_name': 'team-mysql', 'connection_id': owner_ids['mysql'], 'description': 'Shared customer table'})
    rec('Editor writes a catalog note', r.status_code == 200 and not js(r).get('error'), r.text[:150])
    for role in ROLES:
        r = await call(P[role], 'GET', '/api/catalog'); rec(f'{role}: sees the catalog note', r.status_code == 200 and 'Shared customer table' in r.text, r.text[:150])

    # ---- a restricted source ----
    r = await call(P['editor'], 'PUT', f'/api/connections/{owner_ids["postgres"]}/access', json={'mode': 'restricted', 'userIds': [P['editor'].uid]})
    rec('Editor cannot restrict a source (owner/admin only), and is told why', r.status_code == 403 and 'role' in js(r).get('error', ''), r.text[:150])
    r = await call(O, 'PUT', f'/api/connections/{owner_ids["postgres"]}/access', json={'mode': 'restricted', 'userIds': [P['editor'].uid]})
    rec('Owner restricts the PostgreSQL source to the editor', r.status_code == 200 and js(r).get('success'), r.text[:150])
    r = await call(O, 'PUT', f'/api/connections/{owner_ids["postgres"]}/access', json={'mode': 'restricted', 'userIds': [X.uid]})
    rec('A person outside the team cannot be added to a restricted source', r.status_code == 400 and plain_error(r), r.text[:150])
    sees = {'owner': True, 'admin': True, 'editor': True, 'steward': False, 'viewer': False}
    for role, want in sees.items():
        r = await call(P[role], 'GET', '/api/connections'); got = owner_ids['postgres'] in {c['_id'] for c in js(r)}
        rec(f'Restricted source: {role} {"sees" if want else "does not see"} it', r.status_code == 200 and got == want, got)
    r = await analyse(P['steward'], 'postgres')
    rec('Restricted source: a steward who is not on it gets a plain "restricted" message, not an error', r.status_code == 403 and 'restricted' in js(r).get('error', '').lower(), r.text[:160])
    r = await analyse(P['editor'], 'postgres')
    rec('Restricted source: the editor who is on it can still use it', r.status_code == 200 and (js(r).get('shape') or [0])[0] == 465, r.text[:160])
    await call(O, 'PUT', f'/api/connections/{owner_ids["postgres"]}/access', json={'mode': 'workspace'})
    r = await call(P['viewer'], 'GET', '/api/connections')
    rec('Switching back to the whole workspace shows it to everyone again', owner_ids['postgres'] in {c['_id'] for c in js(r)}, r.text[:100])

    # ---- an outsider ----
    r = await call(X, 'GET', '/api/connections'); rec('Outsider (other team) sees none of the shared sources', r.status_code == 200 and not (ids & {c['_id'] for c in js(r)}), r.text[:120])
    r = await call(X, 'GET', '/api/pipelines'); rec('Outsider sees none of the shared pipelines', r.status_code == 200 and 'pipe-editor' not in r.text, r.text[:120])
    r = await call(X, 'GET', f'/api/pipelines/{pids["editor"]}/runs'); rec('Outsider cannot read the run history of a shared pipeline', r.status_code == 200 and js(r) == [], r.text[:120])
    r = await call(X, 'POST', f'/api/pipelines/{pids["editor"]}/execute'); rec('Outsider cannot run a shared pipeline', 'success' not in r.text and r.status_code < 500, r.text[:120])
    r = await analyse(X, 'mysql')
    rec("Outsider asking for the team's source gets no data (and no server error)", r.status_code < 500 and (js(r).get('shape') or [0])[0] != 465, r.text[:160])
    r = await call(X, 'GET', '/api/analysis-results'); rec('Outsider sees none of the shared analysis results', 'team-mysql' not in r.text, r.text[:120])
    r = await call(X, 'DELETE', f'/api/connections/{owner_ids["mysql"]}'); rec("Outsider cannot delete the team's source", not js(r).get('success'), r.text[:120])
    r = await call(X, 'PUT', f'/api/connections/{owner_ids["mysql"]}/access', json={'mode': 'workspace'}); rec('Outsider cannot change the access of a shared source', r.status_code in (403, 404) or not js(r).get('success'), r.text[:120])
    r = await client.request('GET', '/api/connections'); rec('No login at all gives a plain 401', r.status_code == 401, r.status_code)

    # ---- changes take effect straight away ----
    r = await call(O, 'POST', f'/api/org/members/{P["editor"].uid}/role', json={'roleKey': 'viewer'})
    r2 = await call(P['editor'], 'POST', '/api/connections/upload-csv', files={'file': ('late.csv', b'a,b\n1,2\n', 'text/csv')})
    r3 = await call(P['editor'], 'GET', '/api/connections')
    rec('Owner turns the editor into a viewer: it applies at once, and they can still see the shared sources', js(r).get('success') and r2.status_code == 403 and ids <= {c['_id'] for c in js(r3)}, r2.text[:120])
    r = await call(O, 'DELETE', f'/api/org/members/{P["viewer"].uid}')
    r2 = await call(P['viewer'], 'GET', '/api/connections')
    rec('Owner removes the viewer: they no longer see the shared sources', js(r).get('success') and r2.status_code == 200 and not (ids & {c['_id'] for c in js(r2)}), r2.text[:120])
    r = await call(O, 'DELETE', f'/api/org/members/{O.uid}'); rec('The owner cannot remove themselves', 'cannot' in json.dumps(js(r)).lower(), r.text[:120])
    r = await call(P['admin'], 'POST', f'/api/org/members/{O.uid}/role', json={'roleKey': 'viewer'}); rec("Nobody can change the owner's role", not js(r).get('success'), r.text[:120])

    # ---- no server errors anywhere ----
    rec(f'No server error and no "unknown error" in any of the {len(res)} checks above', not server_errors, server_errors[:3])
    await client.aclose()

asyncio.run(run())
bad = [r for r in res if not r['passed']]
print(f"\n{len(res) - len(bad)}/{len(res)} passed")
sys.exit(1 if bad else 0)
