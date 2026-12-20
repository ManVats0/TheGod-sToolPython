"""Reading many PDFs: the per-person hourly cap works, counts per person, and the PDF routes answer 429 when it is hit.
Run: timeout 120 python3 tests/pdf_batch.py"""
import asyncio, io, os, sys
os.environ.update(PLAN_LOCKS='off', NO_PROXY='*', no_proxy='*')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
import main

bad = 0
def check(n, c, d=''):
    global bad
    print(('PASS ' if c else 'FAIL ') + n + ('' if c else f' :: {str(d)[:200]}'), flush=True); bad += 0 if c else 1

def make_pdf():
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    b = io.BytesIO(); c = canvas.Canvas(b, pagesize=A4)
    y = 780
    for row in (("Item", "Qty", "Price"), ("Pen", "2", "10.50"), ("Book", "1", "99.00"), ("Bag", "3", "250.00")):
        for i, t in enumerate(row): c.drawString(60 + i * 150, y, t)
        y -= 22
    c.save(); return b.getvalue()

async def run():
    main.PDF_READS_PER_HOUR = 3
    main._pdf_reads.clear()
    # unit: counts per person, per hour
    t0 = 1_000_000.0
    r = [main._pdf_rate_limited('a', t0 + i) for i in range(5)]
    check('4th and 5th read by the same person are refused', r == [False, False, False, True, True], r)
    check('another person is not affected', main._pdf_rate_limited('b', t0 + 6) is False)
    check('allowed again an hour later', main._pdf_rate_limited('a', t0 + 3700) is False)
    # routes
    main._pdf_reads.clear()
    async def fake_auth(request, perm=None): return {'userId': 'u1', 'orgId': 'o', 'permissions': {}}, None
    main._auth = fake_auth
    pdf = make_pdf()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://t', timeout=60) as c:
        codes = []
        for i in range(5):
            rr = await c.post('/api/pdf/tables', files={'file': (f'f{i}.pdf', pdf, 'application/pdf')})
            codes.append(rr.status_code)
        check('first 3 reads work, then 429', codes == [200, 200, 200, 429, 429], codes)
        j = rr.json()
        check('429 has a plain message', 'limit' in (j.get('error') or '').lower(), j)
        rr = await c.post('/api/pdf/extract', files={'file': ('x.pdf', pdf, 'application/pdf')})
        check('the same cap covers the statement route', rr.status_code == 429, rr.status_code)
asyncio.run(run())
print('ALL PASS' if not bad else f'{bad} FAILED'); sys.exit(1 if bad else 0)
