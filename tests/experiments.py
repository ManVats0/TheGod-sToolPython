"""Experiments for the paper. Writes raw results to /home/claude/exp/*.csv and a summary to stdout.
Run:  timeout 3000 python3 tests/experiments.py
Database: FerretDB over Postgres (MongoDB wire protocol), one machine, 2 cores. Not a production setup."""
import asyncio, csv, os, random, statistics as st, sys, time, copy
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cryptography.fernet import Fernet
from motor.motor_asyncio import AsyncIOMotorClient
from bson import ObjectId
from datetime import datetime
import auditchain, keyring

random.seed(7)
MASTER = Fernet.generate_key().decode()
cli = AsyncIOMotorClient('mongodb://127.0.0.1:37017/'); db = cli['exp_paper']
OUT = '/home/claude/exp'
def save(name, rows):
    with open(f'{OUT}/{name}.csv', 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)

def entry(org, i):
    return {'userId': f'u{i % 5}', 'orgId': org, 'actorId': f'u{i % 5}', 'actorType': 'user', 'action': f'connection.{["create","update","delete","read"][i % 4]}',
            'category': 'connection', 'resourceType': 'connection', 'resourceId': f'r{i}', 'resourceName': f'name{i}', 'status': 'success',
            'severity': 'info', 'changes': {'x': {'from': i, 'to': i + 1}} if i % 3 == 0 else None, 'metadata': {'i': i, 'ip': '10.0.0.%d' % (i % 250)},
            'correlationId': None, 'createdAt': datetime.now()}

async def build(org, n):
    for i in range(n): await auditchain.write(db, entry(org, i))

async def bulk_build(org, n):
    """Fast build for big logs: compute the same hashes locally, insert in batches (same documents write() would make)."""
    prev = auditchain.GENESIS; docs = []
    for i in range(n):
        d = entry(org, i); d['createdAt'] = auditchain.ms(d['createdAt']); d['metadata'] = auditchain.normalize(d['metadata']); d['changes'] = auditchain.normalize(d['changes'])
        seq = i + 1; d['seq'] = seq; d['prevHash'] = prev; d['hash'] = auditchain.hash_of(d, seq, prev); prev = d['hash']; docs.append(d)
        if len(docs) == 2000: await db.audit_logs.insert_many(docs); docs = []
    if docs: await db.audit_logs.insert_many(docs)
    await db.audit_heads.update_one({'_id': str(org)}, {'$set': {'seq': n, 'hash': prev}}, upsert=True)

async def cleanup(org):
    await db.audit_logs.delete_many({'orgId': org}); await db.audit_heads.delete_many({'_id': str(org)}); await db.audit_chain_claims.delete_many({'orgId': org})

# ---------------- E1: tamper detection ----------------
ATTACKS = ['edit_field', 'edit_metadata', 'delete_middle', 'delete_first', 'delete_last', 'swap_order', 'insert_forged', 'rebuild_no_checkpoint', 'rebuild_with_checkpoint', 'truncate_last_5']
async def e1(trials=30, n=60):
    rows = []
    for atk in ATTACKS:
        for t in range(trials):
            org = ObjectId(); await bulk_build(org, n)
            v0 = await auditchain.verify(db, org); cp = v0['checkpoint']
            docs = await db.audit_logs.find({'orgId': org}).sort('seq', 1).to_list(length=n)
            target = random.randint(2, n - 1); where = target
            if atk == 'edit_field':
                f = random.choice(['action', 'userId', 'status', 'resourceId']); await db.audit_logs.update_one({'_id': docs[target-1]['_id']}, {'$set': {f: 'tampered'}})
            elif atk == 'edit_metadata':
                await db.audit_logs.update_one({'_id': docs[target-1]['_id']}, {'$set': {'metadata': {'i': -1}}})
            elif atk == 'delete_middle':
                await db.audit_logs.delete_one({'_id': docs[target-1]['_id']})
            elif atk == 'delete_first':
                await db.audit_logs.delete_one({'_id': docs[0]['_id']}); where = 1
            elif atk == 'delete_last':
                await db.audit_logs.delete_one({'_id': docs[-1]['_id']}); where = n
            elif atk == 'truncate_last_5':
                await db.audit_logs.delete_many({'_id': {'$in': [d['_id'] for d in docs[-5:]]}}); where = n - 4
            elif atk == 'swap_order':
                a, b = docs[target-1], docs[target]
                await db.audit_logs.update_one({'_id': a['_id']}, {'$set': {'seq': b['seq']}}); await db.audit_logs.update_one({'_id': b['_id']}, {'$set': {'seq': a['seq']}})
            elif atk == 'insert_forged':
                d = copy.deepcopy(docs[target-1]); d.pop('_id'); d['seq'] = n + 1; d['action'] = 'forged'; d['prevHash'] = docs[-1]['hash']; d['hash'] = 'a' * 64
                await db.audit_logs.insert_one(d); where = n + 1
            elif atk.startswith('rebuild'):
                prev = auditchain.GENESIS
                for d in docs:
                    if d['seq'] == target: d['action'] = 'forged'
                    h = auditchain.hash_of(d, d['seq'], prev)
                    await db.audit_logs.update_one({'_id': d['_id']}, {'$set': {'action': d['action'], 'prevHash': prev, 'hash': h}}); prev = h
                await db.audit_heads.update_one({'_id': str(org)}, {'$set': {'hash': prev}})
            kw = {'anchor_seq': cp['seq'], 'anchor_hash': cp['hash']} if atk == 'rebuild_with_checkpoint' else {}
            v = await auditchain.verify(db, org, **kw)
            det = not v['ok']
            located = det and any(abs(p['seq'] - where) <= 1 or atk.startswith('rebuild') or atk in ('truncate_last_5', 'delete_last') for p in v['problems'])
            rows.append({'attack': atk, 'trial': t, 'log_entries': n, 'detected': int(det), 'position_reported_correctly': int(located)})
            await cleanup(org)
    save('e1_tamper_detection', rows)
    print('\nE1 tamper detection (%d trials each, %d-entry logs)' % (trials, n))
    for atk in ATTACKS:
        r = [x for x in rows if x['attack'] == atk]
        print(f"  {atk:26s} detected {sum(x['detected'] for x in r):3d}/{len(r)}   position right {sum(x['position_reported_correctly'] for x in r):3d}/{len(r)}")

# ---------------- E2: cost ----------------
async def e2():
    rows = []
    for size in (1000, 10000, 50000):
        org = ObjectId(); await bulk_build(org, size)
        t = time.perf_counter(); v = await auditchain.verify(db, org); dt = time.perf_counter() - t
        # write latency at this log size (chained) and plain insert baseline
        lat = []
        for i in range(60):
            t0 = time.perf_counter(); await auditchain.write(db, entry(org, size + i)); lat.append((time.perf_counter() - t0) * 1000)
        base = []
        for i in range(60):
            d = entry(org, i); d['orgId'] = ObjectId(); t0 = time.perf_counter(); await db.plain_audit.insert_one(d); base.append((time.perf_counter() - t0) * 1000)
        rows.append({'log_entries': size, 'verify_seconds': round(dt, 3), 'verify_ok': int(v['ok']), 'chained_write_ms_median': round(st.median(lat), 2),
                     'chained_write_ms_p95': round(sorted(lat)[int(.95 * len(lat))], 2), 'plain_insert_ms_median': round(st.median(base), 2)})
        await cleanup(org); await db.plain_audit.delete_many({})
    save('e2_cost', rows)
    print('\nE2 cost'); [print('  ', r) for r in rows]

# ---------------- E3: concurrent writers ----------------
async def e3():
    rows = []
    for conc in (1, 4, 16, 32):
        org = ObjectId(); total = 128
        sem = asyncio.Semaphore(conc); lats = []
        async def one(i):
            async with sem:
                t0 = time.perf_counter(); await auditchain.write(db, entry(org, i)); lats.append((time.perf_counter() - t0) * 1000)
        t = time.perf_counter(); await asyncio.gather(*[one(i) for i in range(total)]); dt = time.perf_counter() - t
        v = await auditchain.verify(db, org); chained = await db.audit_logs.count_documents({'orgId': org, 'seq': {'$exists': True}})
        rows.append({'concurrent_writers': conc, 'entries': total, 'entries_in_chain': chained, 'chain_ok': int(v['ok']), 'seconds': round(dt, 2),
                     'entries_per_second': round(total / dt, 1), 'latency_ms_median': round(st.median(lats), 1), 'latency_ms_p95': round(sorted(lats)[int(.95 * len(lats))], 1)})
        await cleanup(org)
    save('e3_concurrent_writes', rows)
    print('\nE3 concurrent writers to one workspace'); [print('  ', r) for r in rows]

# ---------------- E4: key rotation ----------------
async def e4():
    keyring.init(lambda: db, MASTER); await keyring.ensure_indexes()
    rows = []
    for n in (10, 100, 500, 1000):
        org = ObjectId(); ids = []
        for i in range(n):
            tk = await keyring.encrypt_for_org(org, {'password': f'pw{i}', 'host': 'db.example'})
            ids.append((await db.connections.insert_one({'orgId': org, 'credentialsEncrypted': tk, 'i': i})).inserted_id)
        t = time.perf_counter(); out = await keyring.rotate(org); dt = time.perf_counter() - t
        ok = 0
        for cid in ids:
            c = await db.connections.find_one({'_id': cid}); ok += int((await keyring.decrypt_for_org(org, c['credentialsEncrypted']))['password'] == f"pw{c['i']}")
        rows.append({'saved_logins': n, 'rotate_seconds': round(dt, 2), 'logins_moved': out['reLocked'], 'failed': len(out['failed']), 'all_still_open': int(ok == n), 'old_key_destroyed': int(bool(out['oldKeysDestroyed']))})
        await db.connections.delete_many({'orgId': org}); await db.org_keys.delete_many({'orgId': org})
    save('e4_rotation_scaling', rows)
    print('\nE4 rotation time vs number of saved logins'); [print('  ', r) for r in rows]
    # failure injection: a fraction of logins is edited by someone else during rotation
    rows = []
    for p in (0.0, 0.05, 0.2):
        for trial in range(10):
            n = 40; org = ObjectId(); ids = []
            for i in range(n):
                tk = await keyring.encrypt_for_org(org, {'password': f'pw{i}'}); ids.append((await db.connections.insert_one({'orgId': org, 'credentialsEncrypted': tk, 'i': i})).inserted_id)
            hit = set(random.sample(range(n), int(round(p * n))))
            real = db.connections; orig = real.update_one
            class Racy:
                def __getattr__(s, a): return getattr(real, a)
                async def update_one(s, f, u, *a, **k):
                    c = await real.find_one({'_id': f['_id']})
                    if c and c['i'] in hit:
                        new = await keyring.encrypt_for_org(org, {'password': f"pw{c['i']}"})   # a concurrent save of the same login on the old key
                        await real.update_one({'_id': f['_id']}, {'$set': {'credentialsEncrypted': new}})
                    return await orig(f, u, *a, **k)
            class DB2:
                connections = Racy(); org_keys = db.org_keys
            keyring._dbf = lambda: DB2
            out = await keyring.rotate(org); keyring._dbf = lambda: db
            ok = 0
            for cid in ids:
                c = await db.connections.find_one({'_id': cid})
                try: ok += int((await keyring.decrypt_for_org(org, c['credentialsEncrypted']))['password'] == f"pw{c['i']}")
                except Exception: pass
            rows.append({'fraction_edited_during_rotation': p, 'trial': trial, 'logins': n, 'reported_failed': len(out['failed']), 'old_key_kept': int(not out['oldKeysDestroyed']),
                         'logins_that_still_open': ok, 'no_login_lost': int(ok == n)})
            await db.connections.delete_many({'orgId': org}); await db.org_keys.delete_many({'orgId': org})
    save('e4b_rotation_with_concurrent_edits', rows)
    print('\nE4b rotation while logins are being edited (10 trials per level, 40 logins)')
    for p in (0.0, 0.05, 0.2):
        r = [x for x in rows if x['fraction_edited_during_rotation'] == p]
        print(f"  edited {int(p*100):2d}%: no login lost in {sum(x['no_login_lost'] for x in r)}/{len(r)} runs; old key kept in {sum(x['old_key_kept'] for x in r)}/{len(r)}; mean reported failed {st.mean(x['reported_failed'] for x in r):.1f}")

async def main():
    await auditchain.ensure_indexes(db)
    only = os.environ.get('ONLY')
    for f in ([globals()[only]] if only else (e1, e2, e3, e4)):
        t = time.time(); await f(); print(f'  [{f.__name__} took {time.time()-t:.0f}s]', flush=True)
asyncio.run(main())
