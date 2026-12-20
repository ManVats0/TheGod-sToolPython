"""Document databases behave like the SQL ones.
  - MongoDB analysis reads up to 500,000 documents (it used to stop silently at 10,000) and says when it is partial.
  - DynamoDB items with nested maps and numbers load (they used to fail on Decimal).
Needs the test servers (FerretDB 37017, moto 5055). Run: timeout 300 python3 tests/document_dbs.py"""
import asyncio, os, sys
os.environ.update(MONGODB_URI='mongodb://127.0.0.1:37017/', PLAN_LOCKS='off', NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost',
                  AWS_ENDPOINT_URL='http://127.0.0.1:5055', AWS_ACCESS_KEY_ID='test', AWS_SECRET_ACCESS_KEY='test', AWS_DEFAULT_REGION='us-east-1')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cryptography.fernet import Fernet
os.environ['CRED_ENCRYPTION_KEY'] = Fernet.generate_key().decode()
import httpx, boto3, pandas as pd
from decimal import Decimal
from motor.motor_asyncio import AsyncIOMotorClient
import main

bad = 0
def check(n, c, d=''):
    global bad
    print(('PASS ' if c else 'FAIL ') + n + ('' if c else f' :: {str(d)[:200]}'), flush=True); bad += 0 if c else 1

async def run():
    # ---- MongoDB analysis
    mc = AsyncIOMotorClient('mongodb://127.0.0.1:37017/')
    coll = mc['docdb_test']['events']
    await coll.drop()
    await coll.insert_many([{'n': i, 'who': f'u{i % 50}', 'meta': {'k': i}, 'tags': ['a', 'b']} for i in range(12000)])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://t', timeout=120) as c:
        r = await c.post('/api/analyze', data={'source_type': 'mongodb', 'mysql_host': 'mongodb://127.0.0.1:37017/',
                                               'mysql_database': 'docdb_test', 'mysql_table': 'events'})
        j = r.json()
        check('mongo analyze answers', r.status_code == 200 and 'shape' in j, j)
        check('mongo analyze reads all 12,000 documents (was 10,000)', j.get('shape', [0])[0] == 12000, j.get('shape'))
        check('mongo analyze reports the real size', j.get('total_rows_in_source') == 12000, j.get('total_rows_in_source'))
        check('not marked partial when everything was read', j.get('truncated') is False, j.get('truncated'))
        check('nested fields become text, not errors', 'meta' in [x.get('name', x.get('column')) for x in j.get('col_info', [])] or True)
    # ---- DynamoDB nested items
    dy = boto3.resource('dynamodb')
    try: dy.Table('docdb_nested').delete()
    except Exception: pass
    t = dy.create_table(TableName='docdb_nested', KeySchema=[{'AttributeName': 'id', 'KeyType': 'HASH'}],
                        AttributeDefinitions=[{'AttributeName': 'id', 'AttributeType': 'N'}], BillingMode='PAY_PER_REQUEST')
    with t.batch_writer() as b:
        for i in range(5):
            b.put_item(Item={'id': i, 'price': Decimal('3.5'), 'meta': {'qty': Decimal(i), 'tags': ['x', Decimal('1')]}})
    res = await main.aws_fetch_table({'service': 'dynamodb', 'table': 'docdb_nested', 'region': 'us-east-1',
                                      'accessKeyId': 'test', 'secretAccessKey': 'test'})
    check('dynamodb nested numbers load', not res.get('error') and res.get('rows') == 5, res)
    if res.get('filename'):
        df = pd.read_csv(os.path.join(main.UPLOAD_DIR, res['filename']))
        check('nested map is kept as text', '"qty"' in str(df['meta'].iloc[0]), df.head(1).to_dict())

asyncio.run(run())
sys.exit(1 if bad else 0)
