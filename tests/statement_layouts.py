"""Harder bank statement layouts: 40 generated statements in 8 layouts that copy things real banks print
(a phone number and page number above the column headings, short Dr/Cr headings with a value date and cheque number,
Indian digit grouping, brackets for debits, wrapped narrations, brought-forward lines, a signed amount column).

  python tests/statement_layouts.py [folder]    (writes the PDFs and truth.json into the folder, default: a temp folder)

Passes when every row is read exactly right and no wrong row is passed as verified. The files are generated, not real
statements, so this says nothing about every bank's layout.
"""
import random, json, datetime as dt, os, sys, tempfile
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
W,H=A4
def lakh(x):
    s=f"{abs(x):.2f}"; i,d=s.split('.')
    if len(i)>3:
        head,tail=i[:-3],i[-3:]; parts=[]
        while len(head)>2: parts.insert(0,head[-2:]); head=head[:-2]
        if head: parts.insert(0,head)
        i=','.join(parts+[tail])
    return i+'.'+d
def west(x): return f"{abs(x):,.2f}"
NARR=["UPI/DR/{n}/SWIGGY/okaxis","NEFT-HDFCN{n}-ACME TRADERS PVT LTD-SALARY","ATM WDL {n} MG ROAD BANGALORE","IMPS/{n}/RAHUL SHARMA/HDFC","POS {n} AMAZON PAY INDIA PRIVATE LIMITED MUMBAI","CHQ DEP {n} CLEARING","ACH D- LIC OF INDIA-{n}","INT.PD:01-04-2026 TO 30-06-2026","UPI/CR/{n}/PRIYA N/ybl","BIL/BPAY/{n}/AIRTEL POSTPAID"]
def make(seed,style):
    r=random.Random(seed*100+style)
    n=r.randint(28,60); bal=r.randint(20000,400000)*1.0; opening=bal
    rows=[]; d=dt.date(2026,4,1)
    for i in range(n):
        d+=dt.timedelta(days=r.randint(0,2))
        amt=round(r.choice([r.uniform(40,3000),r.uniform(500,60000)]),2)
        cr=r.random()<0.35
        if not cr and amt>bal: cr=True
        bal=round(bal+(amt if cr else -amt),2)
        rows.append(dict(date=d,desc=r.choice(NARR).format(n=r.randint(100000000,999999999)),amt=amt,cr=cr,bal=bal))
    return opening,rows
def fmt_date(d,style):
    return [d.strftime('%d/%m/%y'),d.strftime('%d-%b-%Y'),d.strftime('%d/%m/%Y'),d.strftime('%d %b %Y'),d.strftime('%d-%m-%Y'),d.strftime('%d/%m/%y'),d.strftime('%d-%b-%y'),d.strftime('%d/%m/%Y')][style]
def wrap(s,n):
    out=[];cur=''
    for ch in s:
        cur+=ch
        if len(cur)>=n: out.append(cur);cur=''
    if cur: out.append(cur)
    return out
STYLES=["Dr/Cr suffix, one amount column, Indian digit grouping","Withdrawal and Deposit columns, wrapped narration","Brackets for debits, one amount column, running balance with Cr","Debit/Credit columns, repeated page header and footer","Withdrawal/Deposit, brought forward and carried forward lines","Dr/Cr columns with value date and cheque number","Single signed amount (minus for debit)","Wrapped narration over 3 lines, Debit/Credit"]
def build(path,seed,style):
    opening,rows=make(seed,style)
    c=canvas.Canvas(path,pagesize=A4); y=H-60; page=1
    f=lakh if style in (0,2,4,5) else west
    def head():
        nonlocal y
        y=H-50; c.setFont('Helvetica-Bold',11); c.drawString(40,y,'Sample Bank Ltd  Statement of Account'); y-=14
        c.setFont('Helvetica',8); c.drawString(40,y,'Account No: XXXXXX%04d   Period: 01/04/2026 to 30/06/2026'%(seed*7%10000)); y-=18
        if style==3:
            c.drawString(40,y,f'Customer Care 1800 000 000   www.samplebank.example   Page {page}'); y-=14
        c.setFont('Helvetica-Bold',8)
        cols={0:[('Date',40),('Narration',100),('Amount',380),('Balance',470)],
              1:[('Date',40),('Narration',100),('Withdrawal',330),('Deposit',400),('Balance',480)],
              2:[('Date',40),('Particulars',100),('Amount',390),('Balance',470)],
              3:[('Date',40),('Description',100),('Debit',350),('Credit',410),('Balance',480)],
              4:[('Date',40),('Narration',100),('Withdrawal',330),('Deposit',400),('Balance',480)],
              5:[('Txn Date',40),('Value Dt',95),('Chq No',150),('Narration',190),('Dr',380),('Cr',430),('Balance',480)],
              6:[('Date',40),('Details',100),('Amount',400),('Balance',480)],
              7:[('Date',40),('Description',100),('Debit',350),('Credit',410),('Balance',480)]}[style]
        for t,x in cols: c.drawString(x,y,t)
        y-=12; c.setFont('Helvetica',8)
    head()
    if style==4:
        c.drawString(100,y,'OPENING BALANCE'); c.drawRightString(540,y,f(opening)); y-=11
    elif style in (0,2,5):
        c.drawString(100,y,'Opening Balance'); c.drawRightString(540,y,f(opening)+(' Cr' if style in (0,2) else '')); y-=11
    else:
        c.drawString(100,y,'Opening Balance'); c.drawRightString(540,y,f(opening)); y-=11
    truth=[]
    for i,rw in enumerate(rows):
        lines=wrap(rw['desc'],34) if style in (1,7) else (wrap(rw['desc'],30) if style==5 else [rw['desc']])
        if style==7: lines=wrap(rw['desc'],18)[:3]
        need=11*len(lines)+4
        if y<70:
            if style==3: c.drawString(40,40,f'This is a computer generated statement   Page {page}')
            if style==4:
                c.drawString(100,y,'CARRIED FORWARD'); c.drawRightString(540,y,f(rw['bal']))
            c.showPage(); page+=1; head()
            if style==4: c.drawString(100,y,'BROUGHT FORWARD'); c.drawRightString(540,y,f(rows[i-1]['bal'])); y-=11
        amt=f(rw['amt'])
        c.drawString(40,y,fmt_date(rw['date'],style))
        c.drawString(100 if style!=5 else 190,y,lines[0][:60])
        if style==0:
            c.drawRightString(440,y,amt+(' Cr' if rw['cr'] else ' Dr')); c.drawRightString(540,y,f(rw['bal'])+' Cr')
        elif style in (1,4):
            c.drawRightString(385,y,'' if rw['cr'] else amt); c.drawRightString(455,y,amt if rw['cr'] else ''); c.drawRightString(540,y,f(rw['bal']))
        elif style==2:
            c.drawRightString(440,y,amt if rw['cr'] else '('+amt+')'); c.drawRightString(540,y,f(rw['bal'])+' Cr')
        elif style in (3,7):
            c.drawRightString(395,y,'' if rw['cr'] else amt); c.drawRightString(465,y,amt if rw['cr'] else ''); c.drawRightString(540,y,f(rw['bal']))
        elif style==5:
            c.drawString(95,y,fmt_date(rw['date']+dt.timedelta(days=1),5)); c.drawString(150,y,str(100000+i) if i%5==0 else '')
            c.drawRightString(420,y,'' if rw['cr'] else amt); c.drawRightString(470,y,amt if rw['cr'] else ''); c.drawRightString(540,y,f(rw['bal']))
        elif style==6:
            c.drawRightString(445,y,('' if rw['cr'] else '-')+amt); c.drawRightString(540,y,f(rw['bal']))
        for extra in lines[1:]:
            y-=11; c.drawString(100 if style!=5 else 190,y,extra)
        y-=11+2
        truth.append(dict(amt=rw['amt'],cr=rw['cr'],bal=rw['bal']))
    c.save()
    return opening,truth
def _main_gen():
    import sys
    meta={}
    for s in range(8):
        for seed in range(1,6):
            p=f'{OUT}/s{s}_{seed}.pdf'
            o,t=build(p,seed,s); meta[p]=dict(style=s,opening=o,rows=t)
    json.dump(meta,open(f'{OUT}/truth.json','w'))
    print(len(meta),'files')


STY = ["Dr/Cr suffix, one amount column, Indian digit grouping", "Withdrawal and Deposit columns, wrapped narration",
       "Brackets for debits, one amount column, balance with Cr", "Debit/Credit columns, page header with phone number, footer",
       "Brought forward and carried forward lines", "Dr/Cr columns with value date and cheque number",
       "One signed amount column", "Narration over 3 lines"]


def _num(x):
    if x in (None, ""):
        return None
    return float(str(x).replace(",", ""))


def main():
    global OUT
    OUT = sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="stmt_layouts_")
    os.makedirs(OUT, exist_ok=True)
    _main_gen()
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import pdf_statement
    meta = json.load(open(f"{OUT}/truth.json"))
    agg, bad = {}, 0
    for p, m in meta.items():
        a = agg.setdefault(m["style"], dict(files=0, rows=0, right=0, silent=0, notread=0))
        a["files"] += 1
        a["rows"] += len(m["rows"])
        res = pdf_statement.extract_statement(open(p, "rb").read(), None, False, None)
        if not res.get("ok") or len(res["rows"]) != len(m["rows"]):
            a["notread"] += 1
            continue
        for g, t in zip(res["rows"], m["rows"]):
            amt = _num(g.get("credit")) if t["cr"] else _num(g.get("debit"))
            ok = amt is not None and abs(amt - t["amt"]) < 0.005 and _num(g.get("balance")) is not None and abs(_num(g["balance"]) - t["bal"]) < 0.005
            if ok:
                a["right"] += 1
            elif g.get("status") == "verified":
                a["silent"] += 1
    for s in sorted(agg):
        a = agg[s]
        good = a["right"] == a["rows"] and a["silent"] == 0 and a["notread"] == 0
        bad += 0 if good else 1
        print(("PASS " if good else "FAIL ") + f"{STY[s]}: {a['right']}/{a['rows']} rows exact, {a['silent']} wrong but verified, {a['notread']} files not read")
    print("ALL PASS" if not bad else f"{bad} layout(s) FAILED")
    return 1 if bad else 0


OUT = ""
if __name__ == "__main__":
    sys.exit(main())
