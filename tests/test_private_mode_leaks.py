"""Private Mode leak test. Runs the service's real AI-request code with a fake Anthropic client that records
exactly what would be sent, then searches those requests for planted secret values."""
import ast,asyncio,json,os,re,sys,types,io
import numpy as np,pandas as pd
which=sys.argv[1] if len(sys.argv)>1 else 'new'
MAIN=os.environ.get('MAIN','/home/claude/thegod-stoolpython/main.py')
SENT=[]
class _Msg: 
    def __init__(s): s.content=[types.SimpleNamespace(text="df = df")]
class _Messages:
    def create(self,**kw): SENT.append(json.dumps(kw,ensure_ascii=False)); return _Msg()
class _Client:
    def __init__(self,**k): self.messages=_Messages()
sys.modules['anthropic']=types.SimpleNamespace(Anthropic=_Client)
os.environ['ANTHROPIC_API_KEY']='fake-for-test'
import contextvars,threading
t=ast.parse(open(MAIN).read())
want={'_header_looks_like_data','_ai_private_mode','_value_shape','_column_kind','_privacy_profile','_ai_data_block','_check_ai_code','_run_ai_code','_apply_ai_custom_rule','_EMAIL_RE_','_looks_like_value','_safe_col_label'}
ns=dict(pd=pd,np=np,os=os,json=json,re=re,_re=re,_contextvars=contextvars,_ast=ast,io=io,threading=threading)
import builtins as _b; ns['_builtins']=_b
src_seg=[]
for n in t.body:
    if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in want: src_seg.append(n)
    elif isinstance(n,ast.Assign) and any(isinstance(x,ast.Name) and x.id in {'_AI_ALLOWED_BUILTINS','_AI_BLOCKED_NAMES','_AI_BLOCKED_ATTRS','_AI_SAFE_TO','_EMAIL_RE','_URL_RE','_PHONE_RE','_ai_share_var'} for x in n.targets): src_seg.append(n)
    elif isinstance(n,ast.AnnAssign) and getattr(n.target,'id','')=='_ai_share_var': src_seg.append(n)
for n in src_seg: exec(compile(ast.Module([n],[]),'m','exec'),ns)
rows=[]
for i in range(200):
    rows.append({'customer':f"Priya Ramanathan {i}" if i==0 else f"Cust{i:03d} Sharma", 'email':f"priya.r{i}@canarycorp.test", 'phone':f"+91 98765 {43210+i}", 'amount':48213.77+i,
      'account':f"ACC-77319{i:02d}", 'name_hi':"राजेश कुमार" if i==0 else f"राजेश{i}", 'name_zh':"王小明" if i==0 else f"王{i}小明", 'name_es':"José Núñez" if i==0 else f"José{i} Núñez", 'address':"42 Elm Street Pune" if i==0 else f"{i} Elm Street"})
df=pd.DataFrame(rows)
CANARIES=['Priya Ramanathan','priya.r0@canarycorp.test','canarycorp','98765 43210','48213.77','ACC-7731900','राजेश','王小明','José','Núñez','42 Elm Street','Elm Street','ACC-77319']
def leaks(text): return [c for c in CANARIES if c in text]
res=[]
def check(n,ok,d=''): res.append(dict(test=n,passed=bool(ok),detail=str(d)[:260])); print('PASS' if ok else 'FAIL','|',n,'|',str(d)[:230])
async def send(frame,share=False,instr="remove rows where amount is negative"):
    SENT.clear(); ns['_ai_share_var'].set(share)
    await ns['_apply_ai_custom_rule'](frame.copy(),instr); return ' '.join(SENT)
async def main():
    # 1 private mode, normal table
    txt=await send(df); l=leaks(txt)
    # separate english-ascii canaries from non-ascii ones for the report
    ascii_l=[c for c in l if c.isascii()]; non=[c for c in l if not c.isascii()]
    check('Private Mode: none of the planted names, emails, phone numbers, amounts or account numbers are sent',not ascii_l,f"leaked: {ascii_l}" if ascii_l else f"0 of {len([c for c in CANARIES if c.isascii()])} planted values found in {len(txt)} characters sent")
    check('Private Mode: none of the planted Hindi, Chinese or accented names are sent',not non,f"leaked: {non}" if non else f"0 of {len([c for c in CANARIES if not c.isascii()])} found")
    check('Private Mode: only the instruction, column names and a structure summary are sent','Priya' not in txt and 'customer' in txt and 'value shapes' in txt)
    # 2 headerless file: first row of real data became the header
    hl=pd.DataFrame([["Priya Ramanathan","priya.r0@canarycorp.test","+91 98765 43210",48213.77],["Amit Shah","amit@x.test","+91 98000 11111",100.5]]); hl.columns=list(hl.iloc[0].astype(str)); hl=hl.iloc[1:]
    txt=await send(hl); l=leaks(txt)
    check('Private Mode: a file with no header row (first row of data used as column names) does not send that row',not l,f"leaked: {l}" if l else 'nothing leaked')
    # 3 share-samples mode
    txt=await send(df,share=True); n_rows=txt.count('Cust0')
    check('Share-samples mode (admin opt-in): at most 5 rows are sent',("Sample rows" in txt) and 0<n_rows<=5,f"sample rows present={'Sample rows' in txt}, distinct customer rows seen={n_rows}")
    # 4 generated code cannot reach other data
    from_ok=[]
    for code in ["df = pd.read_csv('uploads/other_user.csv')","import os\ndf = df","df = df.eval('amount*2')","df['x']=open('/etc/passwd').read()","df = pd.io.parsers.read_csv('x')","df = df.query('amount>0')"]:
        try: ns['_run_ai_code'](code,df.copy()); from_ok.append(code)
        except Exception: pass
    check('Model-written code cannot read files, import modules or use eval-style tricks',not from_ok,f"allowed: {from_ok}" if from_ok else '6 of 6 attempts blocked')
    json.dump(res,open(f'/home/claude/accuracy-tests/privacy/results_{which}.json','w'),indent=1,ensure_ascii=False); print(sum(r['passed'] for r in res),'/',len(res))
asyncio.run(main())
