"""Pipeline run report: what changed, per step, and 'compared to earlier runs'.
Real _run_pipeline with a MongoDB (FerretDB) source and no destination (result becomes a download).
Run with the test servers up:  timeout 300 python3 tests/pipeline_report.py
"""
import asyncio, os, sys, json
os.environ.update(MONGODB_URI='mongodb://127.0.0.1:37017/', PLAN_LOCKS='off', NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost')
from cryptography.fernet import Fernet
os.environ['CRED_ENCRYPTION_KEY'] = Fernet.generate_key().decode()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bson import ObjectId
from datetime import datetime
from motor.motor_asyncio import AsyncIOMotorClient
import main

res = []
def rec(n, ok, d=''):
    res.append(bool(ok)); print(('PASS ' if ok else 'FAIL ') + n + ('' if ok else ' :: ' + str(d)[:300]), flush=True)
ORG = ObjectId(); USER = 'u-rep'; DB = 'rep' + str(int(datetime.now().timestamp()))
cli = AsyncIOMotorClient('mongodb://127.0.0.1:37017/')

async def fill(n, dup=0, extra_col=False, amount=100.0):
    await cli[DB].src.delete_many({})
    docs = [{'id': i, 'amount': amount + i % 3, 'name': f'c{i % 7}'} for i in range(n)]
    docs += docs[:dup]                                   # exact duplicates
    if extra_col:
        for d in docs: d['region'] = 'north'
    await cli[DB].src.insert_many([dict(d) for d in docs])

async def run(p):
    return await main._run_pipeline(await main.mongo_db.pipelines.find_one({'_id': p['_id']}), triggered_by='manual')

async def go():
    conn = await main.mongo_db.connections.insert_one(dict(orgId=ORG, type='mongodb', name='m', config={'database': DB, 'collection': 'src'},
        credentialsEncrypted=main.encrypt_credentials({'uri': 'mongodb://127.0.0.1:37017/'}), createdBy=USER, createdAt=datetime.now()))
    d = dict(orgId=ORG, userId=USER, createdBy=USER, name='rep', sourceConnectionId=str(conn.inserted_id), destinationMode='replace',
             transformations=[{'type': 'remove_duplicates'}, {'type': 'remove_empty_rows'}], isActive=False, status='approved', runCount=0, lastRun=None, createdAt=datetime.now())
    p = dict(d); p['_id'] = (await main.mongo_db.pipelines.insert_one(d)).inserted_id

    await fill(100, dup=5, amount=100.0)
    r = await run(p)
    rp = r.get('report')
    rec('first run succeeds and returns a report', r['status'] == 'success' and rp, r)
    rc = rp['receipt']
    rec('receipt: 105 in, 100 out, 5 removed', rc['rows_before'] == 105 and rc['rows_after'] == 100 and rc['rows_removed'] == 5, rc)
    st = {s['name']: s for s in rp['steps']}
    rec('per step: remove_duplicates removed 5, remove_empty_rows removed 0', st['remove_duplicates']['rowsRemoved'] == 5 and st['remove_empty_rows']['rowsRemoved'] == 0, rp['steps'])
    rec('first ever run: no comparison notes', rp['notes'] == [] and rp['earlier_runs'] == 0, rp)
    run_doc = await main.mongo_db.runs.find_one({'pipelineId': str(p['_id'])})
    rec('run saved with stats and report, and stats hold no rows', run_doc['stats']['rows'] == 100 and 'sum' in json.dumps(run_doc['stats']) and 'c0' not in json.dumps(run_doc['stats']), run_doc.get('stats'))
    rec('response is plain JSON', json.dumps(r, allow_nan=False, default=str) is not None)

    for i in range(4):                                   # four normal runs so "usual range" exists
        await fill(100 + i, dup=2)
        r = await run(p)
    rec('normal runs raise no size note', not any(n['kind'] == 'rows' for n in r['report']['notes']), r['report']['notes'])
    rec('earlier runs are counted (capped at 8)', r['report']['earlier_runs'] == 4, r['report']['earlier_runs'])

    await fill(40)
    r = await run(p); notes = r['report']['notes']
    rec('a much smaller run is noted with the usual range', any(n['kind'] == 'rows' and '40' in n['text'] for n in notes), notes)
    await fill(101, extra_col=True)
    r = await run(p); notes = r['report']['notes']
    rec('a new column is noticed', any(n['kind'] == 'new_columns' and 'region' in n['text'] for n in notes), notes)

    # failed runs: no report, and they do not pollute the history
    bad = {k: v for k, v in d.items() if k != '_id'}; bad['sourceConnectionId'] = 'nope'; bad['name'] = 'bad'
    bp = dict(bad); bp['_id'] = (await main.mongo_db.pipelines.insert_one(bad)).inserted_id
    r = await run(bp)
    rec('failed run returns failed and no report', r['status'] == 'failed' and 'report' not in r, r)

    # a report failure must never fail the run
    orig = main.insights.receipt; main.insights.receipt = lambda a, b: 1 / 0
    await fill(100)
    r = await run(p)
    main.insights.receipt = orig
    rec('if the report code crashes the run still succeeds', r['status'] == 'success' and r.get('report') is None, r)

    # old runs (saved before this feature, no stats) are ignored, not a crash
    await main.mongo_db.runs.update_many({'pipelineId': str(p['_id'])}, {'$unset': {'stats': ''}})
    await fill(100)
    r = await run(p)
    rec('history without stats is ignored safely', r['status'] == 'success' and r['report']['earlier_runs'] == 0, r)
    await cli.drop_database(DB)
    print(sum(res), '/', len(res)); sys.exit(0 if all(res) else 1)
asyncio.run(go())
