"""End-to-end pipeline tests: real _run_pipeline and real _scheduler_loop, with the app's own database
(Mongo-compatible FerretDB) and local stand-ins for each source. Not a live test of any cloud account.
Needs: FerretDB on 37017, MariaDB on 33306, PostgreSQL on 35432, moto (AWS emulator) on 5055."""
import asyncio, io, json, os, sys, threading, http.server, time
os.environ.update(MONGODB_URI='mongodb://127.0.0.1:37017/', PLAN_LOCKS='off', NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost',
                  AWS_ENDPOINT_URL='http://127.0.0.1:5055', AWS_ACCESS_KEY_ID='test', AWS_SECRET_ACCESS_KEY='test', AWS_DEFAULT_REGION='us-east-1')
os.environ['STORAGE_EMULATOR_HOST'] = 'http://127.0.0.1:9023'
from google.auth.credentials import AnonymousCredentials
from google.oauth2 import service_account
service_account.Credentials.from_service_account_info = classmethod(lambda cls, info, scopes=None: AnonymousCredentials())  # emulator has no Google accounts
from cryptography.fernet import Fernet
os.environ['CRED_ENCRYPTION_KEY'] = Fernet.generate_key().decode()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pandas as pd, numpy as np, boto3
from bson import ObjectId
from datetime import datetime
import main
from motor.motor_asyncio import AsyncIOMotorGridFSBucket, AsyncIOMotorClient

res = []
def rec(n, ok, d=''):
    res.append(dict(test=n, passed=bool(ok), detail=str(d)[:240])); print(('PASS ' if ok else 'FAIL ') + n + (' :: ' + str(d)[:200] if d else ''), flush=True)

ORG = ObjectId(); USER = 'u-test'
MY = dict(host='127.0.0.1', port=33306, database='gt', ssl=False); MYC = dict(user='t', password='tp')
PG = dict(host='127.0.0.1', port=35432, database='gt', ssl=False); PGC = dict(user='pgu', password='pgpass')
MURI = 'mongodb://127.0.0.1:37017/'
AWS = dict(region='us-east-1'); AWSC = dict(accessKeyId='test', secretAccessKey='test')

def source_df(n=400):
    rng = np.random.default_rng(7)
    d = pd.DataFrame({'id': range(1, n + 1), 'name': [f'Cust é{i % 150}' for i in range(n)], 'amount': np.round(rng.random(n) * 500, 2),
                      'joined': pd.date_range('2025-01-01', periods=n, freq='D').strftime('%Y-%m-%d')})
    return d
def expected(df):  # what remove_duplicates + remove_empty_rows must give
    return df.drop_duplicates().dropna(how='all').reset_index(drop=True)
def csvtext(df):
    b = io.StringIO(); df.to_csv(b, index=False); return b.getvalue()

async def add_conn(ctype, cfg, creds):
    r = await main.mongo_db.connections.insert_one(dict(
        orgId=ORG, type=ctype, name=f'{ctype}-test', config=cfg,
        credentialsEncrypted=main.encrypt_credentials(creds) if creds else None,
        createdBy=USER, createdAt=datetime.now()))
    return str(r.inserted_id)

async def make_pipeline(name, src, dst, mode='replace', transforms=None, **extra):
    extra.setdefault('isActive', False); extra.setdefault('status', 'approved')
    d = dict(orgId=ORG, userId=USER, createdBy=USER, name=name, sourceConnectionId=src, destinationConnectionId=dst, destinationMode=mode,
             transformations=transforms if transforms is not None else [{'type': 'remove_duplicates'}, {'type': 'remove_empty_rows'}],
             runCount=0, lastRun=None, createdAt=datetime.now(), **extra)
    r = await main.mongo_db.pipelines.insert_one(d); d['_id'] = r.inserted_id; return d

async def run(p):
    main._destination_last_write.clear()
    return await main._run_pipeline(await main.mongo_db.pipelines.find_one({'_id': p['_id']}), triggered_by='manual')

def read_mysql(t):
    import pymysql
    c = pymysql.connect(host='127.0.0.1', port=33306, user='t', password='tp', database='gt'); df = pd.read_sql(f'select * from `{t}`', c); c.close(); return df
def read_pg(t):
    import subprocess
    out = subprocess.run(['psql', '-h', '127.0.0.1', '-p', '35432', '-U', 'pgu', 'gt', '-c', f'\\copy "{t}" to stdout csv header'], env={**os.environ, 'PGPASSWORD': 'pgpass'}, capture_output=True, text=True).stdout
    return pd.read_csv(io.StringIO(out))
def same(a, b):
    # a database gives no promised row order, so both sides are sorted by id first
    a = a.sort_values('id').reset_index(drop=True); b = b.sort_values('id').reset_index(drop=True)
    if len(a) != len(b): return f'rows {len(a)} vs {len(b)}'
    for c in a.columns:
        if c not in b.columns: return f'missing column {c}'
        if c in ('amount', 'id'):
            if not np.allclose(a[c].astype(float), b[c].astype(float)): return f'{c} differs'
        elif (a[c].astype(str).values != b[c].astype(str).values).any(): return f'{c} differs'
    return ''

async def check_run(label, p, fetch_back, want):
    r = await run(p)
    if r.get('status') != 'success': rec(label, False, r.get('error')); return
    try:
        got = fetch_back(); d = same(want, got)
        if d: print('DEBUG', d, want.head(3).to_dict('records'), got.head(3).to_dict('records'), len(got))
        rec(label + f" ({r['rowsIn']} in, {r['rowsOut']} out)", not d, d)
    except Exception as e: rec(label, False, repr(e))

async def main_run():
    base = source_df(); dirty = pd.concat([base, base.head(60), pd.DataFrame([[None] * 4] * 5, columns=base.columns)], ignore_index=True)
    want = expected(dirty).astype({'id': 'int64'})
    # ---- seed sources ----
    import pymysql
    c = pymysql.connect(host='127.0.0.1', port=33306, user='t', password='tp', database='gt', autocommit=True)
    await main.mysql_write_table({**MY, **MYC, 'table': 'e2e_src', 'csvData': csvtext(dirty), 'mode': 'replace'}); main._destination_last_write.clear()
    await main.postgres_write_table({**PG, **PGC, 'table': 'e2e_src', 'csvData': csvtext(dirty), 'mode': 'replace'}); main._destination_last_write.clear()
    gfs = AsyncIOMotorGridFSBucket(main.mongo_db); fid = await gfs.upload_from_stream('e2e.csv', csvtext(dirty).encode())
    mc = AsyncIOMotorClient(MURI); await mc['e2e'].src.drop(); await mc['e2e'].src.insert_many(json.loads(dirty.to_json(orient='records')))
    s3 = boto3.client('s3'); 
    try: s3.create_bucket(Bucket='e2e-bucket')
    except Exception: pass
    s3.put_object(Bucket='e2e-bucket', Key='src.csv', Body=csvtext(dirty).encode())
    dy = boto3.resource('dynamodb')
    try: dy.Table('e2e_tbl').delete()
    except Exception: pass
    tb = dy.create_table(TableName='e2e_tbl', KeySchema=[{'AttributeName': 'id', 'KeyType': 'HASH'}], AttributeDefinitions=[{'AttributeName': 'id', 'AttributeType': 'N'}], BillingMode='PAY_PER_REQUEST')
    from decimal import Decimal
    with tb.batch_writer() as b:
        for _, r in base.iterrows(): b.put_item(Item={'id': int(r['id']), 'name': r['name'], 'amount': Decimal(str(r['amount'])), 'joined': r['joined']})
    from google.cloud import storage
    gcl = storage.Client(project='p', credentials=AnonymousCredentials())
    try: gcl.create_bucket('e2e-gcs')
    except Exception: pass
    gcl.bucket('e2e-gcs').blob('src.csv').upload_from_string(csvtext(dirty))
    # REST source + echo destination
    store = {'posts': []}
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            body = json.dumps(base.to_dict('records')).encode(); self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(body)
        def do_POST(self):
            n = int(self.headers.get('Content-Length', 0)); store['posts'].append(json.loads(self.rfile.read(n))); self.send_response(200); self.end_headers(); self.wfile.write(b'{}')
        do_PUT = do_POST
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 38081), H); threading.Thread(target=srv.serve_forever, daemon=True).start()

    k = {}
    k['csv'] = await add_conn('csv', {'fileId': str(fid)}, {})
    k['mysql'] = await add_conn('mysql', {**MY, 'table': 'e2e_src'}, MYC)
    k['pg'] = await add_conn('postgres', {**PG, 'table': 'e2e_src'}, PGC)
    k['mongo'] = await add_conn('mongodb', {'database': 'e2e', 'collection': 'src'}, {'uri': MURI})
    k['s3'] = await add_conn('aws', {**AWS, 'service': 's3', 'bucket': 'e2e-bucket', 'table': 'src.csv'}, AWSC)
    k['dy'] = await add_conn('aws', {**AWS, 'service': 'dynamodb', 'table': 'e2e_tbl'}, AWSC)
    k['rest'] = await add_conn('rest', {'base_url': 'http://127.0.0.1:38081', 'endpoint': '/rows'}, {})
    k['my_out'] = await add_conn('mysql', {**MY, 'table': 'e2e_out_my'}, MYC)
    k['pg_out'] = await add_conn('postgres', {**PG, 'table': 'e2e_out_pg'}, PGC)
    k['mongo_out'] = await add_conn('mongodb', {'database': 'e2e', 'collection': 'out'}, {'uri': MURI})
    k['s3_out'] = await add_conn('aws', {**AWS, 'service': 's3', 'bucket': 'e2e-bucket', 'table': 'out.csv'}, AWSC)
    k['gcs'] = await add_conn('gcs', {'project': 'p', 'bucket': 'e2e-gcs', 'file': 'src.csv'}, {'key_json': '{}'})
    k['gcs_out'] = await add_conn('gcs', {'project': 'p', 'bucket': 'e2e-gcs', 'file': 'out.csv'}, {'key_json': '{}'})
    k['rest_out'] = await add_conn('rest', {'base_url': 'http://127.0.0.1:38081', 'endpoint': '/in'}, {})

    # ---- manual runs, one per source ----
    p = await make_pipeline('csv->mysql', k['csv'], k['my_out'])
    await check_run('CSV file -> MySQL: pipeline runs, cleaned rows arrive', p, lambda: read_mysql('e2e_out_my'), want)
    p = await make_pipeline('mysql->pg', k['mysql'], k['pg_out'])
    await check_run('MySQL -> PostgreSQL: pipeline runs, cleaned rows arrive', p, lambda: read_pg('e2e_out_pg'), want)
    p = await make_pipeline('pg->mongo', k['pg'], k['mongo_out'])
    async def mongo_back():
        docs = await mc['e2e'].out.find({}, {'_id': 0}).to_list(None); return pd.DataFrame(docs)[list(want.columns)]
    r = await run(p)
    if r.get('status') == 'success':
        got = await mongo_back(); d = same(want, got); rec(f"PostgreSQL -> MongoDB: pipeline runs, cleaned documents arrive ({r['rowsIn']} in, {r['rowsOut']} out)", not d, d)
    else: rec('PostgreSQL -> MongoDB', False, r.get('error'))
    await mc['e2e'].out.drop()
    p = await make_pipeline('mongo->mysql', k['mongo'], k['my_out'])
    await check_run('MongoDB -> MySQL: pipeline runs, cleaned rows arrive', p, lambda: read_mysql('e2e_out_my'), want)
    p = await make_pipeline('s3->pg', k['s3'], k['pg_out'])
    await check_run('AWS S3 file -> PostgreSQL: pipeline runs, cleaned rows arrive', p, lambda: read_pg('e2e_out_pg'), want)
    p = await make_pipeline('mysql->s3', k['mysql'], k['s3_out'])
    r = await run(p)
    got = pd.read_csv(io.BytesIO(s3.get_object(Bucket='e2e-bucket', Key='out.csv')['Body'].read())) if r.get('status') == 'success' else None
    rec('MySQL -> AWS S3 file: pipeline runs, cleaned file arrives', got is not None and not same(want, got), r.get('error') or same(want, got))
    p = await make_pipeline('dynamo->mysql', k['dy'], k['my_out'])
    r = await run(p)
    if r.get('status') == 'success':
        got = read_mysql('e2e_out_my').sort_values('id'); w = base.sort_values('id'); d = same(w[['id', 'name', 'amount', 'joined']], got[['id', 'name', 'amount', 'joined']]); rec(f"AWS DynamoDB -> MySQL: pipeline runs, all items arrive ({r['rowsIn']} in)", not d, d)
    else: rec('AWS DynamoDB -> MySQL', False, r.get('error'))
    p = await make_pipeline('gcs->pg', k['gcs'], k['pg_out'])
    await check_run('Google Cloud Storage file -> PostgreSQL: pipeline runs, cleaned rows arrive', p, lambda: read_pg('e2e_out_pg'), want)
    p = await make_pipeline('mysql->gcs', k['mysql'], k['gcs_out']); r = await run(p)
    got = pd.read_csv(io.BytesIO(gcl.bucket('e2e-gcs').blob('out.csv').download_as_bytes())) if r.get('status') == 'success' else None
    rec('MySQL -> Google Cloud Storage file: pipeline runs, cleaned file arrives', got is not None and not same(want, got), r.get('error') or (same(want, got) if got is not None else ''))
    p = await make_pipeline('rest->pg', k['rest'], k['pg_out'], transforms=[])
    await check_run('REST API -> PostgreSQL: pipeline runs, API records arrive', p, lambda: read_pg('e2e_out_pg'), base)
    p = await make_pipeline('mysql->rest', k['mysql'], k['rest_out'])
    r = await run(p); sent = store['posts'][-1] if store['posts'] else None
    n = (len(sent) if isinstance(sent, list) else len((sent or {}).get('data', (sent or {}).get('rows', [])))) if sent is not None else 0
    rec(f'MySQL -> REST API: pipeline runs, rows are posted ({n} sent)', r.get('status') == 'success' and n == len(want), r.get('error') or n)
    p = await make_pipeline('csv->download', k['csv'], None)
    r = await run(p); ok = r.get('status') == 'success' and r.get('rowsOut') == len(want) and 'download_url' in r
    rec('CSV file -> no destination (download): pipeline runs, a cleaned file is produced', ok, r.get('error') or r.get('rowsOut'))


    # ---- DuckDB SQL step on every source (server side) ----
    SQLQ = "SELECT DISTINCT id, upper(name) AS name, amount, joined FROM source WHERE id IS NOT NULL AND amount > 100"
    def want_sql(df):
        d = df.dropna(subset=['id']).drop_duplicates().copy(); d = d[d['amount'].astype(float) > 100]; d['name'] = d['name'].str.upper(); return d[['id', 'name', 'amount', 'joined']].astype({'id': 'int64'})
    for key, label, src_df in [('csv', 'CSV file', dirty), ('mysql', 'MySQL', dirty), ('pg', 'PostgreSQL', dirty), ('mongo', 'MongoDB', dirty), ('s3', 'AWS S3 file', dirty), ('gcs', 'Google Cloud Storage file', dirty), ('dy', 'AWS DynamoDB', base), ('rest', 'REST API', base)]:
        p = await make_pipeline('sql ' + key, k[key], k['pg_out'], transforms=[{'type': 'sql_custom', 'sql': SQLQ}])
        await check_run(f'DuckDB SQL step on {label} -> PostgreSQL: right rows arrive', p, lambda: read_pg('e2e_out_pg')[['id', 'name', 'amount', 'joined']], want_sql(src_df))
    for dst, rd, tbl, nm in [('pg_out', read_pg, 'e2e_out_pg', 'PostgreSQL'), ('my_out', read_mysql, 'e2e_out_my', 'MySQL')]:
        p = await make_pipeline('sql date ' + dst, k['mysql'], k[dst], transforms=[{'type': 'sql_custom', 'sql': "SELECT DISTINCT id, CAST(joined AS DATE) AS joined FROM source WHERE id IS NOT NULL"}])
        r = await run(p)
        if r.get('status') != 'success': rec(f'DuckDB DATE cast written to {nm}', False, r.get('error')); continue
        got = rd(tbl).sort_values('id'); v = str(got['joined'].iloc[0])
        rec(f'DuckDB DATE cast written to {nm} keeps plain dates ({len(got)} rows)', len(got) == 400 and v[:10] == '2025-01-01' and ':' not in v, v)
    p = await make_pipeline('sql evil', k['mysql'], k['pg_out'], transforms=[{'type': 'sql_custom', 'sql': "SELECT content AS id FROM read_text('/proc/self/environ')"}])
    r = await run(p)
    rec('DuckDB SQL step cannot read server files (read_text on /proc/self/environ)', r.get('status') != 'success', str(r.get('error'))[:140])

    # ---- Looker Studio: the cleaned data of every source can be sent to a NEW Google Sheet ----
    # Google is replaced by an in-memory stand-in; this checks our code, not a live Google account.
    from types import SimpleNamespace
    from unittest import mock
    class FReq:
        def __init__(s, r, cb=None): s.r = r; s.cb = cb
        def execute(s):
            if s.cb: s.cb()
            return s.r
    class FakeSheets:
        def __init__(s): s.grid = []; s.rows = 1000; s.cols = 26; s.titles = []
        def spreadsheets(s): return s
        def create(s, **kw): s.titles.append(kw['body']['properties']['title']); return FReq({'spreadsheetId': 'SID', 'sheets': [{'properties': {'sheetId': 42, 'title': 'Sheet1'}}]})
        def batchUpdate(s, **kw):
            g = kw['body']['requests'][0]['updateSheetProperties']['properties']['gridProperties']; s.rows, s.cols = g['rowCount'], g['columnCount']; return FReq({})
        def values(s): return s
        def update(s, **kw):
            start = int(kw['range'].split('!A')[1]); vals = kw['body']['values']
            assert start - 1 + len(vals) <= s.rows and all(len(r) <= s.cols for r in vals), 'writes past the sheet grid'
            def put():
                while len(s.grid) < start - 1: s.grid.append([])
                s.grid[start - 1:start - 1 + len(vals)] = vals
            return FReq({}, put)
    async def make_sheet(csv_text, signed_in=True):
        fake = FakeSheets()
        async def fake_auth(request, perm=None): return {'userId': USER, 'orgId': ORG}, None
        async def fake_sess(request, ctx, sid=''): return ('sid', {'access_token': 'x', 'refresh_token': 'r'}) if signed_in else ('', {})
        with mock.patch.object(main, '_auth', fake_auth), mock.patch.object(main, '_owned_google_session', fake_sess), \
             mock.patch.object(main, 'build', lambda *a, **kw: fake), mock.patch.object(main, 'Credentials', lambda **kw: SimpleNamespace(refresh_token='r', expired=False, token='x')):
            out = await main.create_google_sheet_from_csv(SimpleNamespace(), {'name': 'test', 'csvData': csv_text})
        return out, fake
    for key, label in [('csv', 'CSV file'), ('mysql', 'MySQL'), ('pg', 'PostgreSQL'), ('mongo', 'MongoDB'), ('s3', 'AWS S3 file'), ('gcs', 'Google Cloud Storage file'), ('dy', 'AWS DynamoDB'), ('rest', 'REST API')]:
        conn = await main.get_decrypted_connection(k[key], ORG, USER)
        raw = await main._fetch_source_df(conn['type'], conn.get('config', {}), conn.get('credentials', {}))
        cleaned, _ = await main._apply_transformations(raw, [{'type': 'remove_duplicates'}, {'type': 'remove_empty_rows'}])
        out, fake = await make_sheet(csvtext(cleaned))
        ok = isinstance(out, dict) and out.get('success') and out.get('rows') == len(cleaned) and out.get('worksheetId') == '42' and fake.grid and fake.grid[0] == [str(c) for c in cleaned.columns]
        if ok:
            for i in range(len(cleaned)):
                for j, col in enumerate(cleaned.columns):
                    a, b = cleaned.iloc[i][col], fake.grid[i + 1][j]
                    same_v = (abs(float(a) - float(b)) < 1e-9) if isinstance(a, (int, float, np.integer, np.floating)) and not pd.isna(a) else (str(b) == ('' if pd.isna(a) else str(a)))
                    if not same_v: ok = False; break
                if not ok: break
        rec(f'Looker Studio: cleaned {label} data lands in a new Google Sheet, same rows, columns and values ({len(cleaned)} rows)', ok, getattr(out, 'body', out) if not ok else '')
    odd = 'name,amount,note\n"Zoë, Ñ",-5.5,=HYPERLINK(""http://x"")\nB,"1,234",+1+1\nC,,@sum\n'
    out, fake = await make_sheet(odd)
    g = fake.grid
    rec('Looker Studio: text starting with = + @ is made safe (no formulas run), negatives and accents kept', out.get('success') and g[1][0] == 'Zoë, Ñ' and g[1][1] == '-5.5' and g[1][2].startswith("'=") and g[2][2].startswith("'+") and g[3][2].startswith("'@") and g[3][1] == '', g)
    out, _ = await make_sheet(csvtext(base), signed_in=False)
    rec('Looker Studio: not signed in to Google gives a clear 401', getattr(out, 'status_code', 0) == 401 and 'Connect Google' in out.body.decode(), getattr(out, 'body', ''))
    out, _ = await make_sheet('   ')
    rec('Looker Studio: no data gives a clear 400', getattr(out, 'status_code', 0) == 400, getattr(out, 'body', ''))
    main.MAX_NEW_SHEET_CELLS = 100
    out, _ = await make_sheet(csvtext(base)); main.MAX_NEW_SHEET_CELLS = 2_000_000
    rec('Looker Studio: a file over the cell limit is refused with a plain message', getattr(out, 'status_code', 0) == 400 and b'too big' in out.body, getattr(out, 'body', ''))
    big = pd.DataFrame({'a': range(45000), 'b': ['x'] * 45000})
    out, fake = await make_sheet(csvtext(big))
    rec('Looker Studio: 45,000 rows are written in chunks and all arrive', out.get('success') and len(fake.grid) == 45001 and fake.grid[-1][0] == '44999', len(fake.grid))

    # ---- Analyse step on every source: it must find the problems we planted and hand back the file the Looker card sends ----
    import httpx
    async def fake_ctx(request): return {'userId': USER, 'email': 't@x.com', 'orgId': ORG, 'roleKey': 'owner', 'permissions': {'connection.edit': True, 'analysis.run': True}, 'orgOwnerId': USER}
    async def analyse(conn_id, name, table=''):
        data = {'source_name': name, 'connection_id': conn_id, 'mysql_table': table}
        with mock.patch.object(main, '_get_ctx', fake_ctx):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://t', timeout=120) as hc:
                r = await hc.post('/api/analyze', data=data, headers={'Authorization': 'Bearer test'})
        return r
    for key, label in [('mysql', 'MySQL'), ('pg', 'PostgreSQL'), ('mongo', 'MongoDB'), ('s3', 'AWS S3 file'), ('gcs', 'Google Cloud Storage file'), ('dy', 'AWS DynamoDB'), ('rest', 'REST API'), ('csv', 'CSV file')]:
        try:
            r = await analyse(k[key], f'{key}-test', {'mysql': 'e2e_src', 'pg': 'e2e_src', 'mongo': 'src'}.get(key, '')); j = r.json() if r.status_code == 200 else {}
            oshape = (j.get('shape') or [0])[0]; of = j.get('original_file', '')
            ok = r.status_code == 200 and not j.get('error') and oshape in (400, 465) and of.startswith('/api/download/')
            dupn = (j.get('problem_counts') or {}).get('duplicates', 0)
            has_dups = dupn > 0 if key in ('mysql', 'pg', 'mongo', 'csv', 's3', 'gcs') else True
            fcsv = None
            if ok:
                fr = await httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://t').get(of); fcsv = pd.read_csv(io.StringIO(fr.text)); ok = len(fcsv) == oshape
            rec(f'Analyse on {label}: finds data, flags duplicates, returns a downloadable copy ({oshape} rows)', ok and has_dups, (r.text[:200] if not ok else f'duplicates flagged: {dupn}'))
        except Exception as e:
            rec(f'Analyse on {label}', False, repr(e)[:200])

    # ---- Analyse must never hand out someone else's upload ----
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://t', timeout=60) as hc:
        r1 = await hc.post('/api/analyze', data={'source_name': 'made-up-name'})
        with mock.patch.object(main, '_get_ctx', fake_ctx):
            r2 = await hc.post('/api/analyze', data={'source_name': 'made-up-name'}, headers={'Authorization': 'Bearer test'})
    rec('Analyse: a made-up source name with no login returns no data (401)', r1.status_code == 401 and 'sample_data' not in r1.text, r1.text[:120])
    rec('Analyse: a made-up source name when signed in returns "No file found", never another upload', 'sample_data' not in r2.text and 'No file found' in r2.text, r2.text[:120])

    # ---- failures are reported, and logged ----
    bad = await add_conn('mysql', {**MY, 'table': 'e2e_src'}, {'user': 't', 'password': 'wrong'})
    p = await make_pipeline('bad', bad, k['pg_out']); r = await run(p)
    runs = await main.mongo_db.runs.find({'pipelineId': str(p['_id'])}).to_list(None)
    rec('A wrong password fails the run, with a clear error and a failed run logged', r.get('status') == 'failed' and runs and runs[-1]['status'] == 'failed', r.get('error'))

    # ---- append mode run twice ----
    p = await make_pipeline('append', k['mysql'], k['my_out'], mode='append'); await main.mongo_db.pipelines.find_one({'_id': p['_id']})
    await run(await make_pipeline('seed-replace', k['mysql'], k['my_out']))
    await run(p); n1 = len(read_mysql('e2e_out_my')); await run(p); n2 = len(read_mysql('e2e_out_my'))
    rec('Append mode: each run adds the cleaned rows once', n2 - n1 == len(want) and n1 - len(want) == len(want), f'{len(want)} -> {n1} -> {n2}')

    # ---- scheduled runs ----
    main._SCHEDULER_POLL_SECONDS = 1
    await main._ensure_lock_indexes()
    sp = await make_pipeline('scheduled mysql->pg', k['mysql'], k['pg_out'], isActive=True, scheduleMs=4000, scheduleLabel='every 4 s')
    paused = await make_pipeline('paused', k['mysql'], k['my_out'], isActive=False, scheduleMs=4000)
    future = await make_pipeline('future start', k['mysql'], k['my_out'], isActive=True, scheduleMs=4000, scheduleStartDate='2099-01-01')
    pend = await make_pipeline('pending approval', k['mysql'], k['my_out'], isActive=True, scheduleMs=4000, status='pending_approval')
    await main.mongo_db.runs.delete_many({}); 
    task = asyncio.create_task(main._scheduler_loop())
    async def cleared():
        while True: main._destination_last_write.clear(); await asyncio.sleep(0.5)
    ct = asyncio.create_task(cleared())
    await asyncio.sleep(3)
    got1 = read_pg('e2e_out_pg'); r1 = await main.mongo_db.runs.count_documents({'pipelineId': str(sp['_id'])})
    rec('Scheduled: first run fires on its own and writes the right rows', r1 >= 1 and not same(want, got1), f'runs={r1}')
    # change the source between runs: add 3 new rows
    new = pd.DataFrame({'id': [9001, 9002, 9003], 'name': ['New A', 'New B', 'New C'], 'amount': [1.5, 2.5, 3.5], 'joined': ['2026-01-01'] * 3})
    await main.mysql_write_table({**MY, **MYC, 'table': 'e2e_src', 'csvData': csvtext(new), 'mode': 'append'})
    await asyncio.sleep(7)
    got2 = read_pg('e2e_out_pg'); want2 = expected(pd.concat([dirty, new], ignore_index=True)).astype({'id': 'int64'})
    r2 = await main.mongo_db.runs.count_documents({'pipelineId': str(sp['_id'])})
    rec('Scheduled: a later run picks up the new source rows (data is current)', r2 >= 2 and not same(want2, got2), f'runs={r2} rows={len(got2)} want={len(want2)}')
    docs = await main.mongo_db.runs.find({'pipelineId': str(sp['_id'])}).to_list(None)
    rec('Scheduled: runs are recorded as "schedule", all successful', docs and all(d['triggeredBy'] == 'schedule' and d['status'] == 'success' for d in docs), [d['status'] for d in docs])
    pdoc = await main.mongo_db.pipelines.find_one({'_id': sp['_id']})
    rec('Scheduled: lastRun and runCount are updated', pdoc.get('lastRun') is not None and pdoc.get('runCount', 0) >= 2, f"runCount={pdoc.get('runCount')}")
    ts = sorted(d['ts'] for d in docs); gaps = [(b - a).total_seconds() for a, b in zip(ts, ts[1:])]
    rec('Scheduled: runs are spaced by the chosen interval (not running back to back)', gaps and min(gaps) >= 3.5, f'gaps={[round(g,1) for g in gaps]}')
    for nm, q in [('paused (off)', paused), ('start date in the future', future), ('waiting for approval', pend)]:
        n = await main.mongo_db.runs.count_documents({'pipelineId': str(q['_id'])})
        rec(f'Scheduled: a pipeline that is {nm} does not run', n == 0, f'runs={n}')
    task.cancel(); ct.cancel()
    srv.shutdown()
    json.dump(res, open('/tmp/pipeline_e2e_results.json', 'w'), indent=1); print(f"\n{sum(r['passed'] for r in res)}/{len(res)} passed")
asyncio.run(main_run())
