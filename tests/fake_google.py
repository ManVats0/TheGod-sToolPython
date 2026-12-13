"""A small stand-in for Google, for tests only. It speaks the same web protocol as the real Google Sheets and
BigQuery services, so the app's real Google libraries run against it unchanged. It is NOT Google: it proves our
code talks to those libraries correctly, not that a live Google account behaves the same."""
import json, re, threading, uuid, io, email
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote
import duckdb, pandas as pd

def col_num(s):
    n = 0
    for ch in s: n = n * 26 + ord(ch) - 64
    return n

class State:
    def __init__(s):
        s.lock = threading.RLock(); s.sheets = {}   # spreadsheetId -> {title: {'id','rows','cols','grid'}}
        s.next_id = 100; s.last_put_options = ''; s.db = duckdb.connect(); s.calls = []; s.fail_next = None
    def new_sheet(s, ss, title, rows=1000, cols=26):
        s.next_id += 1; s.sheets[ss][title] = {'id': s.next_id, 'rows': rows, 'cols': cols, 'grid': {}}; return s.sheets[ss][title]

def parse_range(rng):
    rng = unquote(rng)
    if '!' in rng: tab, cells = rng.rsplit('!', 1)
    else: tab, cells = rng, ''
    if tab.startswith("'") and tab.endswith("'"): tab = tab[1:-1].replace("''", "'")
    m = re.match(r'^([A-Z]+)?(\d+)?(?::([A-Z]+)?(\d+)?)?$', cells)
    if not m: return tab, (1, 1, None, None)
    c1, r1, c2, r2 = m.groups()
    c1 = col_num(c1) if c1 else 1; r1 = int(r1) if r1 else 1
    if cells and c2 is None and r2 is None and ':' not in cells: c2, r2 = c1, r1
    else: c2 = col_num(c2) if c2 else None; r2 = int(r2) if r2 else None
    return tab, (c1, r1, c2, r2)

def make_handler(st: State, public_url):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def _send(self, obj, code=200):
            b = json.dumps(obj).encode() if obj is not None else b''
            self.send_response(code); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(b))); self.end_headers(); self.wfile.write(b)
        def _err(self, code, msg, status='INVALID_ARGUMENT'): self._send({'error': {'code': code, 'message': msg, 'status': status}}, code)
        def _body(self):
            n = int(self.headers.get('Content-Length') or 0); return self.rfile.read(n) if n else b''
        def do_GET(self): self._route('GET')
        def do_POST(self): self._route('POST')
        def do_PUT(self): self._route('PUT')
        def do_DELETE(self): self._route('DELETE')
        def _route(self, method):
            u = urlparse(self.path); path = u.path; q = parse_qs(u.query); raw = self._body()
            with st.lock:
                st.calls.append((method, path))
                if st.fail_next and path != '/token':
                    code, msg = st.fail_next; st.fail_next = None; return self._err(code, msg, 'RESOURCE_EXHAUSTED' if code == 429 else 'ERROR')
                try:
                    if path == '/token': return self._send({'access_token': 'fake-token', 'expires_in': 3600, 'token_type': 'Bearer', 'scope': 'x'})
                    if path.startswith('/v4/spreadsheets') or path.startswith('/sheets'): return self._sheets(method, path, q, raw)
                    if 'bigquery/v2' in path or path.startswith('/projects/') or path.startswith('/bigquery'): return self._bq(method, path, q, raw)
                    return self._err(404, 'no route ' + path)
                except Exception as e:
                    import traceback; traceback.print_exc(); return self._err(500, f'fake server bug: {e}')
        # ---------------- Sheets ----------------
        def _sheets(self, method, path, q, raw):
            path = path.replace('/sheets', '', 1) if path.startswith('/sheets') else path
            rest = path[len('/v4/spreadsheets'):].lstrip('/')
            if rest == '' and method == 'POST':
                body = json.loads(raw or b'{}'); sid = 'S' + uuid.uuid4().hex[:10]; st.sheets[sid] = {}
                st.new_sheet(sid, body.get('sheets', [{}])[0].get('properties', {}).get('title', 'Sheet1'))
                return self._send(self._meta(sid) | {'spreadsheetId': sid})
            sid, _, tail = rest.partition('/')
            action = None
            if ':' in sid: sid, action = sid.split(':', 1)
            if sid not in st.sheets: return self._err(404, 'Requested entity was not found.', 'NOT_FOUND')
            if not tail and method == 'GET': return self._send(self._meta(sid))
            if action == 'batchUpdate':
                for r in json.loads(raw or b'{}').get('requests', []):
                    if 'updateSheetProperties' in r:
                        p = r['updateSheetProperties']['properties']
                        sh = next((t for t, v in st.sheets[sid].items() if v['id'] == p['sheetId']), None)
                        if sh is None: return self._err(400, 'Invalid sheetId')
                        if 'title' in p:
                            st.sheets[sid][p['title']] = st.sheets[sid].pop(sh); sh = p['title']
                        g = p.get('gridProperties') or {}
                        if 'rowCount' in g: st.sheets[sid][sh]['rows'] = g['rowCount']
                        if 'columnCount' in g: st.sheets[sid][sh]['cols'] = g['columnCount']
                return self._send({'spreadsheetId': sid, 'replies': [{}]})
            m = re.match(r'^sheets/(\d+):copyTo$', tail)
            if m and method == 'POST':
                src = next((t for t, v in st.sheets[sid].items() if v['id'] == int(m.group(1))), None)
                if src is None: return self._err(404, 'sheet not found', 'NOT_FOUND')
                new = st.new_sheet(sid, f'Copy of {src}', st.sheets[sid][src]['rows'], st.sheets[sid][src]['cols']); new['grid'] = dict(st.sheets[sid][src]['grid'])
                return self._send({'sheetId': new['id'], 'title': f'Copy of {src}'})
            m = re.match(r'^values/(.+?)(?::(clear|append))?$', tail)
            if m:
                tab, (c1, r1, c2, r2) = parse_range(m.group(1)); kind = m.group(2)
                if tab not in st.sheets[sid]: return self._err(400, f'Unable to parse range: {tab}')
                sh = st.sheets[sid][tab]
                if method == 'GET':
                    rr2 = r2 or sh['rows']; cc2 = c2 or sh['cols']; rows = []
                    for r in range(r1, rr2 + 1):
                        row = [sh['grid'].get((r, c), '') for c in range(c1, cc2 + 1)]
                        while row and row[-1] == '': row.pop()
                        rows.append(row)
                    while rows and not rows[-1]: rows.pop()
                    out = {'range': m.group(1), 'majorDimension': 'ROWS'}
                    if rows: out['values'] = rows
                    return self._send(out)
                if kind == 'clear':
                    for k in [k for k in sh['grid'] if k[0] >= r1 and (r2 is None or k[0] <= r2) and k[1] >= c1 and (c2 is None or k[1] <= c2)]: del sh['grid'][k]
                    return self._send({'clearedRange': m.group(1)})
                if method == 'PUT':
                    st.last_put_options = q.get('valueInputOption', [''])[0]
                    vals = json.loads(raw)['values']; n = 0
                    for i, row in enumerate(vals):
                        if r1 + i > sh['rows'] or c1 + len(row) - 1 > sh['cols']: return self._err(400, f"Range ({tab}!A1) exceeds grid limits. Max rows: {sh['rows']}, max columns: {sh['cols']}")
                        for j, v in enumerate(row):
                            sh['grid'][(r1 + i, c1 + j)] = '' if v is None else str(v) if not isinstance(v, str) else v; n += 1
                    return self._send({'updatedCells': n, 'updatedRows': len(vals)})
            return self._err(404, 'no sheets route ' + tail)
        def _meta(self, sid):
            return {'spreadsheetId': sid, 'properties': {'title': 'x'}, 'sheets': [
                {'properties': {'sheetId': v['id'], 'title': t, 'index': i, 'gridProperties': {'rowCount': v['rows'], 'columnCount': v['cols']}}}
                for i, (t, v) in enumerate(st.sheets[sid].items())]}
        # ---------------- BigQuery ----------------
        def _bq(self, method, path, q, raw):
            m = re.search(r'/projects/([^/]+)/(.*)$', path); proj, tail = m.group(1), m.group(2)
            if path.startswith('/upload') and tail.startswith('jobs'):
                ct = self.headers.get('Content-Type', ''); msg = email.message_from_bytes(b'Content-Type: ' + ct.encode() + b'\r\n\r\n' + raw)
                parts = [p for p in msg.walk() if not p.is_multipart()]
                meta = json.loads(parts[0].get_payload(decode=True)); data = parts[1].get_payload(decode=True)
                dest = meta['configuration']['load']['destinationTable']; df = pd.read_parquet(io.BytesIO(data))
                name = f"{dest['datasetId']}__{dest['tableId']}"
                disp = meta['configuration']['load'].get('writeDisposition', 'WRITE_EMPTY')
                st.db.register('_df', df)
                exists = st.db.execute("select count(*) from information_schema.tables where table_name=?", [name]).fetchone()[0]
                if exists and disp == 'WRITE_APPEND': st.db.execute(f'insert into "{name}" select * from _df')
                else: st.db.execute(f'create or replace table "{name}" as select * from _df')
                jid = 'job_' + uuid.uuid4().hex[:8]
                return self._send({'kind': 'bigquery#job', 'jobReference': {'projectId': proj, 'jobId': jid, 'location': 'US'}, 'status': {'state': 'DONE'},
                                   'configuration': meta['configuration'], 'statistics': {'load': {'outputRows': str(len(df))}}})
            if tail == 'jobs' and method == 'POST':
                body = json.loads(raw); sql = body['configuration']['query']['query']; jid = body.get('jobReference', {}).get('jobId') or 'job_' + uuid.uuid4().hex[:8]
                sql2 = re.sub(r'`([^`.]+)\.([^`.]+)\.([^`]+)`', r'"\2__\3"', sql)
                try:
                    cur = st.db.execute(sql2); cols = [d[0] for d in cur.description]; types = [str(d[1]) for d in cur.description]; rows = cur.fetchall()
                except Exception as e:
                    return self._err(400, f'Query failed: {e}')
                st.sheets.setdefault('_bqjobs', {})[jid] = (cols, types, rows)
                return self._send({'kind': 'bigquery#job', 'jobReference': {'projectId': proj, 'jobId': jid, 'location': 'US'}, 'status': {'state': 'DONE'},
                                   'configuration': body['configuration'], 'statistics': {'query': {}}})
            m = re.match(r'^(?:queries|jobs)/([^/?]+)$', tail)
            if m and method == 'GET':
                jid = m.group(1)
                if tail.startswith('jobs/'):
                    return self._send({'kind': 'bigquery#job', 'jobReference': {'projectId': proj, 'jobId': jid, 'location': 'US'}, 'status': {'state': 'DONE'}, 'configuration': {'load': {}, 'query': {}}, 'statistics': {'load': {}}})
                got = st.sheets.get('_bqjobs', {}).get(jid)
                if not got: return self._err(404, 'job not found', 'NOT_FOUND')
                cols, types, rows = got
                tmap = lambda t: 'INTEGER' if 'INT' in t else 'FLOAT' if t in ('DOUBLE', 'FLOAT') or t.startswith('DECIMAL') else 'BOOLEAN' if t == 'BOOLEAN' else 'DATE' if t == 'DATE' else 'TIMESTAMP' if t.startswith('TIMESTAMP') else 'STRING'
                sch = [{'name': c, 'type': tmap(t), 'mode': 'NULLABLE'} for c, t in zip(cols, types)]
                def cell(v, t):
                    if v is None: return {'v': None}
                    if t == 'TIMESTAMP': return {'v': str(v.timestamp())}
                    if t == 'BOOLEAN': return {'v': 'true' if v else 'false'}
                    return {'v': str(v)}
                return self._send({'kind': 'bigquery#getQueryResultsResponse', 'jobReference': {'projectId': proj, 'jobId': jid, 'location': 'US'}, 'jobComplete': True,
                                   'schema': {'fields': sch}, 'totalRows': str(len(rows)), 'rows': [{'f': [cell(v, s['type']) for v, s in zip(r, sch)]} for r in rows]})
            m = re.match(r'^datasets/([^/]+)/tables/([^/?]+)$', tail)
            if m and method == 'DELETE':
                st.db.execute(f'drop table if exists "{m.group(1)}__{m.group(2)}"'); return self._send(None, 204)
            return self._err(404, 'no bigquery route ' + tail)
    return H

class FakeGoogle:
    def __init__(self, port=39100):
        self.state = State(); self.port = port; self.url = f'http://127.0.0.1:{port}'
        self.srv = ThreadingHTTPServer(('127.0.0.1', port), make_handler(self.state, self.url))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
    def add_sheet(self, sid, title, rows):
        """rows = list of lists. Makes spreadsheet `sid` with one tab."""
        with self.state.lock:
            self.state.sheets[sid] = {}; sh = self.state.new_sheet(sid, title, max(1000, len(rows) + 10), max(26, max((len(r) for r in rows), default=1)))
            for i, row in enumerate(rows):
                for j, v in enumerate(row): sh['grid'][(i + 1, j + 1)] = '' if v is None else str(v)
    def read_tab(self, sid, title):
        sh = self.state.sheets[sid][title]; mr = max((k[0] for k in sh['grid']), default=0); mc = max((k[1] for k in sh['grid']), default=0)
        return [[sh['grid'].get((r, c), '') for c in range(1, mc + 1)] for r in range(1, mr + 1)]
    def add_bq_table(self, dataset, table, df):
        self.state.db.register('_df', df); self.state.db.execute(f'create or replace table "{dataset}__{table}" as select * from _df')
    def bq_rows(self, dataset, table): return self.state.db.execute(f'select * from "{dataset}__{table}"').fetchdf()
    def stop(self): self.srv.shutdown()
