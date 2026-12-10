"""Round-trip tests for database / API sources. Run: python tests/source_roundtrip.py
Needs MySQL on 127.0.0.1:33306 (user t / tp, db gt) and Postgres on 127.0.0.1:35432 (user pgu, db gt)."""
import asyncio, io, json, os, sys, threading, http.server
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pandas as pd, numpy as np
import main

results = []
def rec(name, ok, note=''):
    results.append((name, ok, note)); print(('PASS ' if ok else 'FAIL ') + name + (' :: ' + note if note else ''), flush=True)

def messy(n):
    rng = np.random.default_rng(1)
    return pd.DataFrame({
        'id': range(1, n + 1),
        'name': [f'Cust {i}, "Q" Ltd' if i % 7 == 0 else f'Müller Ñoño {i} 日本' for i in range(n)],
        'amount': np.round(rng.random(n) * 1000, 2),
        'joined': pd.date_range('2024-01-01', periods=n, freq='h').strftime('%Y-%m-%d'),
        'note': [None if i % 5 == 0 else 'ok' for i in range(n)],
        'flag': [i % 2 == 0 for i in range(n)],
    })

def same(a, b):
    # databases do not promise any row order, so compare by id
    if 'id' in a.columns and 'id' in b.columns:
        a = a.sort_values('id').reset_index(drop=True); b = b.sort_values('id').reset_index(drop=True)
    if len(a) != len(b): return f'rows {len(a)} vs {len(b)}'
    if list(a.columns) != list(b.columns): return f'cols {list(a.columns)} vs {list(b.columns)}'
    for c in a.columns:
        x = a[c].astype(str).replace({'nan': '', 'None': '', 'True': '1', 'False': '0'}).fillna('')
        y = b[c].astype(str).replace({'nan': '', 'None': '', 'True': '1', 'False': '0'}).fillna('')
        if c == 'amount': 
            if not np.allclose(a[c].astype(float), b[c].astype(float)): return 'amount differs'
        elif not (x.values == y.values).all():
            i = int((x.values != y.values).argmax()); return f'{c} row {i}: {x.values[i]!r} vs {y.values[i]!r}'
    return ''

def csvtext(df):
    b = io.StringIO(); df.to_csv(b, index=False); return b.getvalue()

def _free(fn):
    async def w(b):
        main._destination_last_write.clear()   # the 30 second write limit is a product rule; tests skip the wait
        return await fn(b)
    return w

CFG = {
 'mysql': dict(fetch=main.mysql_fetch_table, write=_free(main.mysql_write_table), base=dict(host='127.0.0.1', port=33306, user='t', password='tp', database='gt', ssl=False)),
 'postgres': dict(fetch=main.postgres_fetch_table, write=_free(main.postgres_write_table), base=dict(host='127.0.0.1', port=35432, user='pgu', password='pgpass', database='gt', ssl=False)),
}

async def db_tests(kind, c):
    for size in (50, 6000):
        df = messy(size); tbl = f't_{kind}_{size}'
        try:
            r = await c['write']({**c['base'], 'table': tbl, 'csvData': csvtext(df), 'mode': 'replace'})
            if not r.get('success'): rec(f'{kind} write replace {size} rows', False, str(r.get('error'))); continue
            f = await c['fetch']({**c['base'], 'table': tbl})
            if f.get('error'): rec(f'{kind} read back {size} rows', False, f['error']); continue
            back = pd.read_csv(os.path.join(main.UPLOAD_DIR, f['filename']))
            d = same(df, back); rec(f'{kind} write+read {size} rows (commas, quotes, unicode, nulls, dates)', not d, d)
        except Exception as e: rec(f'{kind} write+read {size}', False, repr(e)); continue
    # append
    try:
        tbl = f't_{kind}_app'; df = messy(20)
        await c['write']({**c['base'], 'table': tbl, 'csvData': csvtext(df), 'mode': 'replace'})
        r = await c['write']({**c['base'], 'table': tbl, 'csvData': csvtext(df), 'mode': 'append'})
        f = await c['fetch']({**c['base'], 'table': tbl}); back = pd.read_csv(os.path.join(main.UPLOAD_DIR, f['filename']))
        rec(f'{kind} append doubles rows', r.get('success') and len(back) == 40, f'success={r.get("success")} rows={len(back)} {r.get("error","")}')
        r = await c['write']({**c['base'], 'table': tbl, 'csvData': csvtext(df.head(5)), 'mode': 'replace'})
        f = await c['fetch']({**c['base'], 'table': tbl}); back = pd.read_csv(os.path.join(main.UPLOAD_DIR, f['filename']))
        rec(f'{kind} replace overwrites with 5 rows', len(back) == 5, f'rows={len(back)}')
    except Exception as e: rec(f'{kind} append/replace', False, repr(e))
    # wrong password / missing table
    try:
        f = await c['fetch']({**c['base'], 'password': 'wrong-pass', 'table': 'x'})
        rec(f'{kind} bad password gives a clear error (no crash)', bool(f.get('error')), str(f.get('error'))[:90])
        f = await c['fetch']({**c['base'], 'table': 'does_not_exist'})
        rec(f'{kind} missing table gives a clear error', bool(f.get('error')), str(f.get('error'))[:90])
    except Exception as e: rec(f'{kind} error handling', False, repr(e))

async def cross():
    try:
        df = messy(300)
        await CFG['mysql']['write']({**CFG['mysql']['base'], 'table': 'x_src', 'csvData': csvtext(df), 'mode': 'replace'})
        f = await CFG['mysql']['fetch']({**CFG['mysql']['base'], 'table': 'x_src'})
        got = pd.read_csv(os.path.join(main.UPLOAD_DIR, f['filename']))
        got['name'] = got['name'].str.upper()   # a "clean" step
        r = await CFG['postgres']['write']({**CFG['postgres']['base'], 'table': 'x_dst', 'csvData': csvtext(got), 'mode': 'replace'})
        f2 = await CFG['postgres']['fetch']({**CFG['postgres']['base'], 'table': 'x_dst'})
        back = pd.read_csv(os.path.join(main.UPLOAD_DIR, f2['filename']))
        rec('pipeline MySQL -> clean -> PostgreSQL (300 rows)', r.get('success') and not same(got, back), same(got, back) if r.get('success') else str(r.get('error')))
    except Exception as e: rec('pipeline MySQL -> PostgreSQL', False, repr(e))

store = {}
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        body = json.dumps({'data': messy(40).fillna('').to_dict('records')}).encode() if self.path.startswith('/rows') else b'{}'
        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        n = int(self.headers.get('Content-Length', 0)); store['body'] = self.rfile.read(n); store['ct'] = self.headers.get('Content-Type')
        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(b'{"ok":true}')

async def rest_tests():
    srv = http.server.HTTPServer(('127.0.0.1', 38080), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        f = await main.rest_fetch_endpoint({'base_url': 'http://127.0.0.1:38080', 'endpoint': '/rows', 'headers': {}, 'verify_ssl': True})
        if f.get('error'): rec('REST read nested JSON list', False, f['error'])
        else:
            back = pd.read_csv(os.path.join(main.UPLOAD_DIR, f['filename'])); rec('REST read nested JSON list (40 rows)', len(back) == 40, f'rows={len(back)} cols={list(back.columns)[:3]}')
        f = await main.rest_fetch_endpoint({'base_url': 'http://127.0.0.1:38080', 'endpoint': '/empty', 'headers': {}, 'verify_ssl': True})
        rec('REST read empty response gives a clear error', bool(f.get('error')), str(f.get('error'))[:90])
        r = await main.rest_write_endpoint({'base_url': 'http://127.0.0.1:38080', 'endpoint': '/in', 'headers': {}, 'csvData': csvtext(messy(10)), 'mode': 'replace'})
        sent = json.loads(store.get('body', b'[]') or b'[]')
        n = len(sent) if isinstance(sent, list) else len(sent.get('data', sent.get('rows', [])))
        rec('REST write sends 10 rows as JSON', r.get('success') and n == 10, f'success={r.get("success")} sent={n} {r.get("error","")}')
        f = await main.rest_fetch_endpoint({'base_url': 'http://127.0.0.1:1', 'endpoint': '/', 'headers': {}, 'verify_ssl': True})
        rec('REST unreachable host gives a clear error', bool(f.get('error')), str(f.get('error'))[:90])
    except Exception as e: rec('REST', False, repr(e))
    srv.shutdown()

async def main_run():
    for k, c in CFG.items(): await db_tests(k, c)
    await cross(); await rest_tests()
    json.dump([{'test': a, 'passed': b, 'note': c} for a, b, c in results], open('/tmp/source_results.json', 'w'), indent=1)
    print(f'\n{sum(1 for r in results if r[1])}/{len(results)} passed')
asyncio.run(main_run())
