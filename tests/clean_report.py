"""The "What changed" card data from /api/clean-data. Plan locks ON.
Run with the test servers up:  timeout 300 python3 tests/clean_report.py
"""
import asyncio, io, os, sys
os.environ.update(MONGODB_URI='mongodb://127.0.0.1:37017/', PLAN_LOCKS='on', JWT_SECRET='clean-report-secret-clean-report-secret',
                  NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cryptography.fernet import Fernet
os.environ['CRED_ENCRYPTION_KEY'] = Fernet.generate_key().decode()
import jwt, httpx, json
from datetime import datetime, timedelta
import main

res = []
def rec(name, ok, detail=''):
    res.append(bool(ok)); print(('PASS ' if ok else 'FAIL ') + name + ('' if ok else ' :: ' + str(detail)[:300]), flush=True)
TAG = str(int(datetime.now().timestamp()))
def hdr(uid, email): return {'Authorization': 'Bearer ' + jwt.encode({'userId': uid, 'email': email}, os.environ['JWT_SECRET'], algorithm='HS256')}
async def user(key, plan):
    email = f'{key}-{TAG}@report-test.example'
    doc = {'email': email, 'name': key, 'emailVerified': True, 'createdAt': datetime.now(), 'plan': plan}
    if plan != 'none': doc['planExpiresAt'] = datetime.utcnow() + timedelta(days=30)
    r = await main.mongo_db.users.insert_one(doc); return hdr(str(r.inserted_id), email)

rows = ['order_id,date,customer,amount']
n = 0
for m, days in ((1, 31), (2, 28), (3, 31), (4, 20)):
    for d in range(1, days + 1):
        n += 1; rows.append(f'{n},2026-{m:02d}-{d:02d},{"ABCDEF"[n % 6]},{100 + n % 5}')
rows.append(rows[5].replace(rows[5].split(',')[0], rows[5].split(',')[0]))   # an exact duplicate of one row
rows.append(',,,')                                                            # an empty row
CSV = ('\n'.join(rows) + '\n').encode()
OPTS = {'remove_duplicates': 'true', 'remove_empty_rows': 'true'}

async def run():
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False), base_url='http://t', timeout=120)
    pro = await user('pro', 'pro'); free = await user('free', 'none')
    r = await c.post('/api/clean-data', headers=pro, data=OPTS, files={'file': ('o.csv', CSV, 'text/csv')})
    j = r.json()
    rec('pro: 200 and a report comes back', r.status_code == 200 and j.get('report'), r.text[:200])
    rp = j['report']; rc = rp['receipt']
    rec('receipt: 1 duplicate and 1 empty row removed (2 rows)', rc['rows_removed'] == 2 and rc['rows_before'] == n + 2 and rc['rows_after'] == n, rc)
    rec('receipt matches the shape the old fields give', rc['rows_after'] == j['cleaned_shape'][0] and rc['rows_before'] == j['original_shape'][0])
    pro_report_items = (rp.get('insights') or {}).get('items') or []
    rec('pro: insights unlocked with items', rp['insights_locked'] is False and rp['insights'] and len(rp['insights']['items']) >= 4, rp['insights'])
    k = {i['kind']: i for i in rp['insights']['items']}
    import pandas as pd
    clean = pd.read_csv(io.BytesIO(CSV)).drop_duplicates().dropna(how='all')
    rec('insight total equals the pandas total of the cleaned table', abs(k['totals']['sum'] - clean['amount'].sum()) < 0.01, (k['totals'], clean['amount'].sum()))
    rec('insight month change is present and marks April as partial', k['month_change']['last_month_may_be_partial'] is True, k.get('month_change'))
    rec('response is plain JSON', json.dumps(j, allow_nan=False) is not None)

    r = await c.post('/api/clean-data', headers=free, data=OPTS, files={'file': ('o.csv', CSV, 'text/csv')})
    j = r.json(); rp = j.get('report') or {}
    rec('free: receipt yes, insights locked (no numbers leak)', r.status_code == 200 and rp.get('receipt') and rp.get('insights') is None and rp.get('insights_locked') is True, rp)

    tz = rp.get('insights_teaser') or []
    rec('free: teaser lists kinds of facts found, titles only', len(tz) >= 4 and all(set(x) == {'kind', 'title'} for x in tz), tz)
    pro_items = pro_report_items
    leaks = [str(v) for it in pro_items for k, v in it.items() if k in ('sum', 'mean', 'min', 'max', 'share_percent') and v is not None]
    _rp = r.json().get('report') or {}
    rep_text = json.dumps({k: _rp.get(k) for k in ('insights', 'insights_teaser')})  # the receipt is free by design
    hits = [l for l in leaks if l in rep_text]
    rec('free: response holds none of the paid numbers', not hits, hits)
    r = await c.post('/api/clean-data', data=OPTS, files={'file': ('o.csv', CSV, 'text/csv')})
    rp = r.json().get('report') or {}
    rec('signed out: receipt yes, insights locked', r.status_code == 200 and rp.get('receipt') and rp.get('insights_locked') is True, r.text[:200])

    r = await c.post('/api/clean-data', headers=pro, data={**OPTS, 'write_mode': 'append'}, files={'file': ('o.csv', CSV, 'text/csv'), 'destination_file': ('d.csv', CSV, 'text/csv')})
    rec('append mode: no before/after claimed', r.status_code == 200 and r.json().get('report') is None, r.text[:200])

    r = await c.post('/api/clean-data', headers=pro, data={'fill_missing': 'true', 'standardize_text': 'true', 'fix_dates': 'true', 'handle_outliers': 'true'}, files={'file': ('o.csv', CSV, 'text/csv')})
    rec('other options still work and carry a report', r.status_code == 200 and r.json().get('report'), r.text[:200])

    one = b'a,b\n1,2\n3,4\n'
    r = await c.post('/api/clean-data', headers=pro, data=OPTS, files={'file': ('o.csv', one, 'text/csv')})
    rec('tiny file: works, insights list is just empty', r.status_code == 200 and r.json()['report']['insights']['items'] == [], r.text[:200])

    r = await c.post('/api/clean-data', headers=pro, data=OPTS, files={'file': ('o.csv', b'a,b\n', 'text/csv')})
    rec('header only file does not crash the server', r.status_code < 500, r.status_code)

    # a failure inside the report must never break the clean itself
    import insights as I
    orig = I.insights
    I.insights = lambda df: 1 / 0
    r = await c.post('/api/clean-data', headers=pro, data=OPTS, files={'file': ('o.csv', CSV, 'text/csv')})
    I.insights = orig
    rec('if insights crash, the clean still succeeds (report is None)', r.status_code == 200 and r.json().get('download_url') and r.json().get('report') is None, r.text[:200])

    r = await c.post('/api/sql-clean', headers=pro, data={'sql': 'select * from source'}, files={'file': ('o.csv', CSV, 'text/csv')})
    rec('SQL clean is untouched', r.status_code == 200 and r.json().get('success') is True)
    print(sum(res), '/', len(res)); sys.exit(0 if all(res) else 1)
asyncio.run(run())
