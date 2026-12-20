"""The AI cost log: counts tokens per feature per day, never raises, and only the founder can read it.
Run: timeout 120 python3 tests/ai_usage_log.py"""
import asyncio, os, sys
os.environ.update(PLAN_LOCKS='off', ADMIN_EMAILS='boss@example.com', JWT_SECRET='x', NO_PROXY='*', no_proxy='*')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx, main

bad = 0
def check(n, c, d=''):
    global bad
    print(('PASS ' if c else 'FAIL ') + n + ('' if c else f' :: {str(d)[:200]}'), flush=True); bad += 0 if c else 1

class Cur:
    def __init__(s, rows): s.rows = rows
    def sort(s, *a, **k): return s
    async def to_list(s, length=None): return s.rows
class Coll:
    def __init__(s): s.docs = {}
    async def update_one(s, f, u, upsert=False):
        k = (f['day'], f['feature'], f['model']); d = s.docs.setdefault(k, {**f, 'calls': 0, 'inputTokens': 0, 'outputTokens': 0})
        for kk, v in u['$inc'].items(): d[kk] += v
    def find(s, q): return Cur([d for d in s.docs.values() if d['day'] >= q['day']['$gte']])
class DB:
    def __init__(s): s.ai_usage_daily = Coll()

class Usage:
    input_tokens = 1000; output_tokens = 200
class Msg:
    usage = Usage(); model = 'claude-haiku-4-5'

async def run():
    db = DB(); main.mongo_db = db
    main._log_ai_usage('f1', Msg()); main._log_ai_usage('f1', Msg()); main._log_ai_usage('f2', Msg())
    await asyncio.sleep(0.05)
    docs = list(db.ai_usage_daily.docs.values())
    f1 = [d for d in docs if d['feature'] == 'f1'][0]
    check('two calls are counted', f1['calls'] == 2 and f1['inputTokens'] == 2000 and f1['outputTokens'] == 400, f1)
    try:
        main._log_ai_usage('f3', object()); main._log_ai_usage('f3', None); ok = True
    except Exception as e:
        ok = False
    check('a message with no usage never raises', ok)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://t') as c:
        r = await c.get('/api/admin/ai-usage'); check('no login is refused', r.status_code == 403, r.status_code)
        main.verify_jwt_token = lambda h='': {'email': 'someone@example.com'}
        r = await c.get('/api/admin/ai-usage', headers={'Authorization': 'Bearer x'}); check('a normal user is refused', r.status_code == 403, r.status_code)
        main.verify_jwt_token = lambda h='': {'email': 'Boss@Example.com'}
        r = await c.get('/api/admin/ai-usage', headers={'Authorization': 'Bearer x'}); j = r.json()
        check('the founder can read it', r.status_code == 200 and j['byFeature']['f1']['calls'] == 2, j)
        check('without prices it says so and shows tokens', j['pricesSet'] is False and j['byFeature']['f1']['avgTokensPerCall'] == 1200.0, j)
        os.environ['AI_PRICE_IN_PER_M'] = '1'; os.environ['AI_PRICE_OUT_PER_M'] = '5'
        j = (await c.get('/api/admin/ai-usage', headers={'Authorization': 'Bearer x'})).json()
        check('with prices it shows dollars per call', j['pricesSet'] and abs(j['byFeature']['f1']['estimatedUsdPerCall'] - 0.002) < 1e-9, j['byFeature']['f1'])
asyncio.run(run())
print('ALL PASS' if not bad else f'{bad} FAILED'); sys.exit(1 if bad else 0)
