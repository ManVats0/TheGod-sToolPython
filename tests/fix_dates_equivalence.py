"""The fix_dates speed-up must give exactly the old result. Checks (1) no value judged 'cannot be a date'
is ever read as a date by pandas, (2) whole-frame output is identical to the old code, on many random frames."""
import os, sys, random, string, time, asyncio, warnings
warnings.filterwarnings('ignore')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pandas as pd, numpy as np, main

rnd = random.Random(5)
MONTHS = ['January','Feb','mar','APRIL','May','Jun','july','Aug','Sept','October','nov','Dec']
DAYS = ['Monday','tue','Wed','THURSDAY','fri','Sat','sunday']
def rand_value():
    k = rnd.random()
    if k < .12: return f'{rnd.randint(2015,2026)}-{rnd.randint(1,12):02d}-{rnd.randint(1,28):02d}'
    if k < .22: return f'{rnd.randint(1,28):02d}/{rnd.randint(1,12):02d}/{rnd.randint(2015,2026)}'
    if k < .30: return f'{rnd.randint(1,28)} {rnd.choice(MONTHS)} {rnd.randint(2015,2026)}'
    if k < .36: return f'{rnd.choice(MONTHS)} {rnd.randint(1,28)}, {rnd.randint(2015,2026)}'
    if k < .40: return rnd.choice(DAYS)
    if k < .44: return rnd.choice(MONTHS)
    if k < .50: return f'{rnd.randint(2015,2026)}-{rnd.randint(1,12):02d}-{rnd.randint(1,28):02d}T{rnd.randint(0,23):02d}:{rnd.randint(0,59):02d}:00Z'
    if k < .54: return f'{rnd.randint(1,28)}th of {rnd.choice(MONTHS)} {rnd.randint(2015,2026)}'
    if k < .58: return f'{rnd.randint(2015,2026)}-{rnd.randint(1,12):02d}-{rnd.randint(1,28):02d} {rnd.randint(0,23):02d}:30 EST'
    if k < .62: return f'{rnd.randint(1,12)}:{rnd.randint(0,59):02d} {rnd.choice(["am","PM","pm"])}'
    if k < .70: return f'Cust {rnd.randint(1,900)}'
    if k < .76: return ''.join(rnd.choices(string.ascii_letters, k=rnd.randint(1,12)))
    if k < .80: return f'{rnd.choice(["Acme","Müller","Ñoño","日本","Smith"])} {rnd.randint(1,99)}'
    if k < .84: return f'user{rnd.randint(1,9999)}@mail.com'
    if k < .88: return str(rnd.randint(0, 99999))
    if k < .91: return f'{rnd.randint(1,28)}.{rnd.randint(1,12)}.{rnd.randint(2015,2026)}'
    if k < .94: return f'Q{rnd.randint(1,4)} {rnd.randint(2015,2026)}'
    if k < .96: return rnd.choice(['N/A','none','-','TBD','today','now','noon'])
    return f'{rnd.randint(1,999)} Main St'

bad = 0; checked = 0
vals = list({rand_value() for _ in range(60000)})
for v in vals:
    if main._value_cannot_be_date(v):
        checked += 1
        if pd.notna(pd.to_datetime(pd.Series([v]), errors='coerce').iloc[0]):
            bad += 1; print('UNSOUND:', repr(v))
print(f'(1) {checked} values judged "not a date" of {len(vals)}; wrongly judged: {bad}')

def old_fix(df):
    df = df.copy()
    for col in df.select_dtypes(include='object').columns:
        try:
            parsed = pd.to_datetime(df[col], errors='coerce')
            if parsed.notna().sum() > len(df) * 0.5: df[col] = parsed.dt.strftime('%Y-%m-%d')
        except Exception: pass
    return df

diff = 0; frames = 0; t_old = t_new = 0.0
for i in range(60):
    n = rnd.choice([5, 40, 300, 2000])
    mode = rnd.choice(['dates', 'text', 'mixed', 'mostly-dates'])
    cols = {}
    for c in range(rnd.randint(2, 6)):
        if mode == 'text': gen = lambda: rnd.choice([f'Cust {rnd.randint(1,900)}', f'user{rnd.randint(1,9999)}@mail.com', rand_value()])
        elif mode == 'dates': gen = lambda: rand_value() if rnd.random() < .85 else f'Cust {rnd.randint(1,9)}'
        elif mode == 'mostly-dates': gen = lambda: f'{rnd.randint(2015,2026)}-{rnd.randint(1,12):02d}-{rnd.randint(1,28):02d}' if rnd.random() < .6 else rand_value()
        else: gen = rand_value
        col = [gen() if rnd.random() > .08 else None for _ in range(n)]
        cols[f'c{c}'] = col
    cols['num'] = np.round(np.random.default_rng(i).random(n) * 100, 2)
    df = pd.DataFrame(cols)
    t = time.time(); a = old_fix(df); t_old += time.time() - t
    t = time.time(); b, _ = asyncio.run(main._apply_transformations(df.copy(), [{'type': 'fix_dates'}])); t_new += time.time() - t
    frames += 1
    if not (a.equals(b) and list(a.dtypes) == list(b.dtypes)):
        diff += 1; print('FRAME DIFFERS', i, mode, n)
print(f'(2) {frames} random frames: {diff} differ from the old output. Time old {t_old:.1f}s, new {t_new:.1f}s')
sys.exit(1 if bad or diff else 0)
