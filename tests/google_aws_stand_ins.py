"""Google Sheets, BigQuery and Redshift against stand-ins. The app's real Google libraries talk to a small fake
Google (tests/fake_google.py); Redshift is tested on PostgreSQL, because Redshift speaks the same protocol.
This checks OUR code end to end. It is not a live test of a Google or AWS account.
Needs: FerretDB 37017, PostgreSQL 35432.   Run: timeout 400 python3 tests/google_aws_stand_ins.py"""
import asyncio, io, json, os, sys
FAKE_PORT = 39100; FAKE = f'http://127.0.0.1:{FAKE_PORT}'
os.environ.update(MONGODB_URI='mongodb://127.0.0.1:37017/', PLAN_LOCKS='off', NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost',
                  BIGQUERY_EMULATOR_HOST=FAKE)
from cryptography.fernet import Fernet
os.environ['CRED_ENCRYPTION_KEY'] = Fernet.generate_key().decode()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pandas as pd, numpy as np
from bson import ObjectId
from datetime import datetime
from types import SimpleNamespace
from unittest import mock
from google.api_core.client_options import ClientOptions
from google.auth.transport.requests import Request as _Req
from google.oauth2.credentials import Credentials as _Cred
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization
import main
from tests.fake_google import FakeGoogle

res = []
def rec(n, ok, d=''):
    res.append(bool(ok)); print(('PASS ' if ok else 'FAIL ') + n + ('' if ok else ' :: ' + str(d)[:240]), flush=True)

class RedirReq(_Req):
    def __call__(self, url, *a, **k): return super().__call__(url.replace('https://oauth2.googleapis.com/token', FAKE + '/token'), *a, **k)
class FCred(_Cred):
    def __init__(self, *a, **kw):
        if str(kw.get('token_uri', '')).startswith('https://oauth2.googleapis.com'): kw['token_uri'] = FAKE + '/token'
        super().__init__(*a, **kw)
_real_build = main.build
def fake_build(*a, **kw):
    kw['client_options'] = ClientOptions(api_endpoint=FAKE + '/'); return _real_build(*a, **kw)
main.GoogleAuthRequest = RedirReq; main.Credentials = FCred; main.build = fake_build
main.GSHEETS_MIN_INTERVAL_SECONDS = 0

ORG = ObjectId(); USER = 'u-test'
PG = dict(host='127.0.0.1', port=35432, database='gt', ssl=False); PGC = dict(user='pgu', password='pgpass')
SC = {'refresh_token': 'rt'}

def sample(n=465):
    rng = np.random.default_rng(5)
    return pd.DataFrame({'id': range(1, n + 1), 'name': [f'Zoë Ñ {i % 90}' for i in range(n)], 'amount': np.round(rng.random(n) * 900, 2),
                         'joined': pd.date_range('2025-01-01', periods=n, freq='D').strftime('%Y-%m-%d')})
def as_rows(df): return [list(map(str, df.columns))] + [[('' if pd.isna(v) else str(v)) for v in r] for r in df.itertuples(index=False, name=None)]

async def add_conn(ctype, cfg, creds):
    r = await main.mongo_db.connections.insert_one(dict(orgId=ORG, type=ctype, name=f'{ctype}-test', config=cfg,
        credentialsEncrypted=main.encrypt_credentials(creds) if creds else None, createdBy=USER, createdAt=datetime.now()))
    return str(r.inserted_id)
async def make_pipeline(name, src, dst, mode='replace', transforms=None):
    d = dict(orgId=ORG, userId=USER, createdBy=USER, name=name, sourceConnectionId=src, destinationConnectionId=dst, destinationMode=mode, isActive=False, status='approved',
             transformations=transforms if transforms is not None else [{'type': 'remove_duplicates'}, {'type': 'remove_empty_rows'}], runCount=0, lastRun=None, createdAt=datetime.now())
    r = await main.mongo_db.pipelines.insert_one(d); d['_id'] = r.inserted_id; return d
async def run(p):
    main._destination_last_write.clear(); main._gsheets_last_write.clear()
    return await main._run_pipeline(await main.mongo_db.pipelines.find_one({'_id': p['_id']}), triggered_by='manual')
async def raises(coro):
    try: await coro; return None
    except Exception as e: return str(e)

async def main_run():
    g = FakeGoogle(FAKE_PORT); df = sample()
    # ================= Google Sheets =================
    g.add_sheet('SRC', 'Sheet1', as_rows(df)); g.add_sheet('ODD', "Q1 'Sales'", as_rows(df.head(5))); g.add_sheet('EMPTY', 'Sheet1', [])
    got = await main._fetch_source_df('sheets', {'sheetId': 'SRC', 'tab': 'Sheet1'}, SC)
    rec('Sheets: reads a 465-row sheet, same rows, columns and values', list(got.columns) == list(df.columns) and len(got) == 465 and got['name'].tolist() == df['name'].tolist() and np.allclose(got['amount'].astype(float), df['amount']), got.head(2))
    got = await main._fetch_source_df('sheets', {'sheetId': 'ODD', 'tab': "Q1 'Sales'"}, SC)
    rec("Sheets: a tab name with spaces and an apostrophe works", len(got) == 5, got)
    e = await raises(main._fetch_source_df('sheets', {'sheetId': 'EMPTY', 'tab': 'Sheet1'}, SC))
    rec('Sheets: an empty tab gives a clear message', e and 'empty' in e.lower(), e)
    e = await raises(main._fetch_source_df('sheets', {'sheetId': 'NOPE', 'tab': 'Sheet1'}, SC))
    rec('Sheets: a sheet that does not exist gives a message, not a crash', e is not None and len(e) < 600, e)
    e = await raises(main._fetch_source_df('sheets', {'sheetId': 'SRC', 'tab': 'Sheet1'}, {}))
    rec('Sheets: not signed in to Google asks to reconnect', e and 'reconnect' in e.lower() or e and 'connect' in e.lower(), e)
    e = await raises(asyncio.to_thread(main._sheets_check_access_sync, SC, 'SRC', 'Wrong tab'))
    rec('Sheets: a wrong tab name says the tab was not found', e and 'not found' in e, e)

    g.add_sheet('DST', 'Sheet1', [['old', 'data'], ['1', '2']])
    out = await main._sheets_write_df({'sheetId': 'DST', 'tab': 'Sheet1'}, SC, df, 'replace')
    back = g.read_tab('DST', 'Sheet1')
    rec('Sheets: writing 465 rows replaces the old data exactly', out['rows_written'] == 465 and back == as_rows(df), (out, back[:2]))
    rec("Sheets: the old data was backed up once in a tab 'Sheet1 (before God's Tool)'", "Sheet1 (before God's Tool)" in g.state.sheets['DST'], list(g.state.sheets['DST']))
    big = pd.concat([df] * 4, ignore_index=True)
    await main._sheets_write_df({'sheetId': 'DST', 'tab': 'Sheet1'}, SC, big, 'replace'); back = g.read_tab('DST', 'Sheet1')
    rec('Sheets: 1,860 rows (more than the 1,000-row starting grid) are written in full', len(back) == 1861 and back[-1] == as_rows(big)[-1], len(back))
    await main._sheets_write_df({'sheetId': 'DST', 'tab': 'Sheet1'}, SC, df.head(10), 'replace'); back = g.read_tab('DST', 'Sheet1')
    rec('Sheets: a shorter second write leaves no leftover rows from the first', len(back) == 11, len(back))
    await main._sheets_write_df({'sheetId': 'DST', 'tab': 'Sheet1'}, SC, df[['id', 'name']].head(3), 'replace'); back = g.read_tab('DST', 'Sheet1')
    rec('Sheets: fewer columns also leaves no leftover columns', len(back) == 4 and all(len(r) == 2 for r in back), back)
    n_backups = len([t for t in g.state.sheets['DST'] if 'before' in t])
    rec('Sheets: repeated writes keep just one backup copy', n_backups == 1, n_backups)
    await main._sheets_write_df({'sheetId': 'DST', 'tab': 'Sheet1'}, SC, df.head(5), 'replace')
    await main._sheets_write_df({'sheetId': 'DST', 'tab': 'Sheet1'}, SC, df.iloc[5:8], 'append'); back = g.read_tab('DST', 'Sheet1')
    rec('Sheets: append adds the new rows below the old ones', len(back) == 9 and back[6][0] == '6', back)
    evil = pd.DataFrame({'a': ['=HYPERLINK("http://x")', '+1+1', '@sum', 'Zoë'], 'b': [1.5, -2, None, 3]}); g.add_sheet('EVIL', 'Sheet1', [['x']])
    await main._sheets_write_df({'sheetId': 'EVIL', 'tab': 'Sheet1'}, SC, evil, 'replace'); back = g.read_tab('EVIL', 'Sheet1')
    rec('Sheets: text starting with = + @ is stored exactly as typed and sent as RAW (Google then never runs it as a formula)', g.state.last_put_options == 'RAW' and back[1][0] == '=HYPERLINK("http://x")' and back[2][0] == '+1+1' and back[3][0] == '@sum' and back[4][0] == 'Zoë', (g.state.last_put_options, back))
    g.state.fail_next = (429, 'Quota exceeded'); main._gsheets_last_write.clear()
    e = await raises(main._sheets_write_df({'sheetId': 'DST', 'tab': 'Sheet1'}, SC, df.head(3), 'replace'))
    rec('Sheets: Google saying "too many requests" gives a plain wait-a-minute message', e and 'rate limit' in e.lower(), e)
    e = await raises(main._sheets_write_df({'sheetId': 'DST', 'tab': 'Missing'}, SC, df.head(3), 'replace'))
    rec('Sheets: writing to a tab that is missing says so, and the sheet is untouched', e and 'not found' in e and len(g.read_tab('DST', 'Sheet1')) >= 3, e)

    # whole pipelines: Sheets -> clean -> Sheets, and database -> Sheets, Sheets -> database
    dirty = pd.concat([df.head(100), df.head(20)], ignore_index=True)       # 20 duplicate rows
    g.add_sheet('DIRTY', 'Sheet1', as_rows(dirty)); g.add_sheet('CLEAN', 'Sheet1', [['x']])
    src = await add_conn('sheets', {'sheetId': 'DIRTY', 'tab': 'Sheet1'}, SC); dst = await add_conn('sheets', {'sheetId': 'CLEAN', 'tab': 'Sheet1'}, SC)
    r = await run(await make_pipeline('sheets-to-sheets', src, dst))
    back = g.read_tab('CLEAN', 'Sheet1')
    rec('Pipeline: Google Sheet -> remove duplicates -> Google Sheet (120 rows in, 100 out)', r.get('status') == 'success' and r.get('rowsIn') == 120 and r.get('rowsOut') == 100 and len(back) == 101, r)
    r2 = await run(await make_pipeline('sheets-again', src, dst, mode='append'))
    rec('Pipeline: running again in append mode adds 100 more rows', r2.get('status') == 'success' and len(g.read_tab('CLEAN', 'Sheet1')) == 201, r2)
    r3 = await main.mongo_db.pipelines.insert_one(dict(orgId=ORG, userId=USER, createdBy=USER, name='to-gone', sourceConnectionId=src, destinationConnectionId=await add_conn('sheets', {'sheetId': 'GONE', 'tab': 'Sheet1'}, SC), destinationMode='replace', isActive=False, status='approved', transformations=[], runCount=0, createdAt=datetime.now()))
    r = await run({'_id': r3.inserted_id})
    rec('Pipeline: a destination sheet that was deleted gives a clear failed run, not a crash', r.get('status') in ('failed', 'error') or r.get('error'), r)

    # ================= BigQuery =================
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    key_json = json.dumps({'type': 'service_account', 'project_id': 'proj', 'private_key_id': 'k1', 'private_key': pem, 'client_email': 'sa@proj.iam.gserviceaccount.com',
                           'client_id': '1', 'token_uri': FAKE + '/token'})
    g.add_bq_table('ds', 'orders', df)
    r = await main.bigquery_fetch_table({'key_json': key_json, 'project': 'proj', 'dataset': 'ds', 'table': 'orders'})
    ok = not r.get('error')
    back = pd.read_csv(os.path.join(main.UPLOAD_DIR, r['filename'])) if ok else None
    rec('BigQuery: reads a 465-row table, same rows, columns and values', ok and len(back) == 465 and back['name'].tolist() == df['name'].tolist() and np.allclose(back['amount'], df['amount']) and back['id'].tolist() == df['id'].tolist(), r)
    r = await main.bigquery_fetch_table({'key_json': key_json, 'project': 'proj', 'dataset': 'ds', 'table': 'nope'})
    rec('BigQuery: a table that does not exist gives an error message, not a crash', bool(r.get('error')) and len(r['error']) < 500, r)
    r = await main.bigquery_fetch_table({'key_json': key_json, 'project': 'proj', 'dataset': '', 'table': 'orders'})
    rec('BigQuery: a missing field is named in the message', 'Missing fields' in str(r.get('error')), r)
    bsrc = await add_conn('bigquery', {'project': 'proj', 'dataset': 'ds', 'table': 'orders'}, {'key_json': key_json})
    bdst = await add_conn('bigquery', {'project': 'proj', 'dataset': 'ds', 'table': 'orders_clean'}, {'key_json': key_json})
    dirty_bq = pd.concat([df.head(50), df.head(10)], ignore_index=True); g.add_bq_table('ds', 'dirty', dirty_bq)
    bdirty = await add_conn('bigquery', {'project': 'proj', 'dataset': 'ds', 'table': 'dirty'}, {'key_json': key_json})
    r = await run(await make_pipeline('bq-to-bq', bdirty, bdst))
    out = g.bq_rows('ds', 'orders_clean') if r.get('status') == 'success' else None
    rec('Pipeline: BigQuery -> remove duplicates -> BigQuery (60 in, 50 out)', r.get('status') == 'success' and r.get('rowsOut') == 50 and out is not None and len(out) == 50, r)
    r = await run(await make_pipeline('bq-append', bdirty, bdst, mode='append'))
    rec('Pipeline: BigQuery append mode adds rows to the existing table', r.get('status') == 'success' and len(g.bq_rows('ds', 'orders_clean')) == 100, r)
    g.add_sheet('FROMBQ', 'Sheet1', [['x']]); ssheet = await add_conn('sheets', {'sheetId': 'FROMBQ', 'tab': 'Sheet1'}, SC)
    r = await run(await make_pipeline('bq-to-sheets', bsrc, ssheet))
    rec('Pipeline: BigQuery -> Google Sheet (465 rows)', r.get('status') == 'success' and len(g.read_tab('FROMBQ', 'Sheet1')) == 466, r)
    sb = await add_conn('bigquery', {'project': 'proj', 'dataset': 'ds', 'table': 'from_sheet'}, {'key_json': key_json})
    r = await run(await make_pipeline('sheets-to-bq', src, sb))
    rec('Pipeline: Google Sheet -> BigQuery (100 rows)', r.get('status') == 'success' and len(g.bq_rows('ds', 'from_sheet')) == 100, r)

    # ================= Redshift (our logic, run on PostgreSQL) =================
    def csvtext(d): b = io.StringIO(); d.to_csv(b, index=False); return b.getvalue()
    await main.postgres_write_table({**PG, **PGC, 'table': 'rs_src', 'csvData': csvtext(dirty), 'mode': 'replace'}); main._destination_last_write.clear()
    rcfg = {'service': 'redshift', 'host': PG['host'], 'port': PG['port'], 'database': PG['database'], 'ssl': False}
    rsrc = await add_conn('aws', {**rcfg, 'table': 'rs_src'}, PGC); rdst = await add_conn('aws', {**rcfg, 'table': 'rs_out'}, PGC)
    got = await main._fetch_source_df('aws', {**rcfg, 'table': 'rs_src'}, PGC)
    rec('Redshift: reads a table, same rows and values', len(got) == 120 and got['name'].tolist() == dirty['name'].tolist(), len(got))
    r = await run(await make_pipeline('rs-to-rs', rsrc, rdst))
    rec('Pipeline: Redshift -> remove duplicates -> Redshift (120 in, 100 out)', r.get('status') == 'success' and r.get('rowsOut') == 100, r)
    r = await run(await make_pipeline('rs-append', rsrc, rdst, mode='append'))
    rec('Pipeline: Redshift append adds 100 more rows (200 in the table)', r.get('status') == 'success' and len(await main._fetch_source_df('aws', {**rcfg, 'table': 'rs_out'}, PGC)) == 200, r)
    r = await run(await make_pipeline('sheets-to-rs', src, rdst))
    rec('Pipeline: Google Sheet -> Redshift (100 rows)', r.get('status') == 'success' and len(await main._fetch_source_df('aws', {**rcfg, 'table': 'rs_out'}, PGC)) == 100, r)
    bad = await add_conn('aws', {**rcfg, 'port': 1, 'table': 'rs_src'}, PGC)
    r = await run(await make_pipeline('rs-down', bad, rdst))
    rec('Pipeline: an unreachable Redshift gives a clear failed run, not a crash', r.get('status') in ('failed', 'error') or r.get('error'), r)
    rec('Redshift: the app\'s default port is 5439 and read/write plumbing works (default checked in code)', 'else 5439' in open(main.__file__).read())
    g.stop()

asyncio.run(main_run())
print(f'\n{sum(res)}/{len(res)} passed'); sys.exit(0 if all(res) else 1)
