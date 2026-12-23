"""Support chat: right link for a person who is signed in or not, and no mixed-up replies. No network, no API key.
Run:  python3 tests/site_chat_context.py
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import site_chat as sc

res = []
def rec(name, ok, detail=''):
    res.append(bool(ok)); print(('PASS ' if ok else 'FAIL ') + name + ('' if ok else ' :: ' + str(detail)[:200]), flush=True)

class Block:
    type = 'text'
    def __init__(s, t): s.text = t
class Resp:
    def __init__(s, t): s.content = [Block(t)]
class Fake:
    """Stands in for the Anthropic client. Remembers the last request so the test can look at it."""
    def __init__(s, answer): s.answer, s.last = answer, None
    @property
    def messages(s): return s
    def create(s, **kw):
        s.last = kw
        return Resp(s.answer)

KB = 'x' * 600
sc._kb.update(text=KB, at=10**12)   # fresh knowledge, so nothing is downloaded
msgs = lambda q: {'messages': [{'role': 'user', 'content': q}]}

# 1. context is only 'app' when asked for exactly
rec('context: missing means site', sc.context_of({'messages': []}) == 'site')
rec('context: app', sc.context_of({'context': 'app'}) == 'app')
rec('context: anything else means site', sc.context_of({'context': 'admin'}) == 'site' and sc.context_of(None) == 'site')

# 2. not sure: marker removed, the right link added
for ctx, link, other in (('site', '/contact', '/feedback'), ('app', '/feedback', '/contact')):
    fake = Fake('I am not sure about that. ' + sc.NO_ANSWER)
    code, out = sc.handle({**msgs('Can I pay in bitcoin?'), 'context': ctx}, f'ip-{ctx}-1', fake)
    t = out.get('reply', '')
    rec(f'{ctx}: unsure reply gets the {link} link', code == 200 and link in t and other not in t, t)
    rec(f'{ctx}: marker never shown', sc.NO_ANSWER not in t, t)
    rec(f'{ctx}: no email address pushed on the person', '@' not in t, t)

# 3. a normal answer is left alone
fake = Fake('The free plan has 3 sources and 1 pipeline.')
code, out = sc.handle({**msgs('free plan?'), 'context': 'app'}, 'ip-app-2', fake)
rec('normal answer has no support link', out.get('reply') == 'The free plan has 3 sources and 1 pipeline.', out)

# 4. unsure without the marker still gets the link
fake = Fake("I'm not certain, I could not find that.")
code, out = sc.handle({**msgs('what is x?'), 'context': 'app'}, 'ip-app-3', fake)
rec('unsure wording without the marker still gets a link', '/feedback' in out.get('reply', ''), out)

# 5. a link the model already wrote is not doubled
fake = Fake('I am not sure. Please try /feedback ' + sc.NO_ANSWER)
code, out = sc.handle({**msgs('q'), 'context': 'app'}, 'ip-app-4', fake)
rec('link not written twice', out['reply'].count('/feedback') == 1, out)

# 6. both contexts share one cached knowledge block, and only the small context block differs
a, b = Fake('ok'), Fake('ok')
sc.handle({**msgs('hi'), 'context': 'app'}, 'ip-app-5', a)
sc.handle({**msgs('hi'), 'context': 'site'}, 'ip-site-5', b)
sa, sb = a.last['system'], b.last['system']
rec('same first two blocks in both contexts (one cache entry)', sa[0] == sb[0] and sa[1] == sb[1], '')
rec('knowledge block is the one that is cached', sa[1].get('cache_control') == {'type': 'ephemeral'} and 'cache_control' not in sa[2], '')
rec('app context names the Feedback page, site context the contact page',
    '/feedback' in sa[2]['text'] and '/contact' in sb[2]['text'] and '/feedback' not in sb[2]['text'], '')

# 7. failures also point the right way
sc.CHAT_ENABLED = False
_, o1 = sc.handle({**msgs('hi'), 'context': 'site'}, 'ip-x', Fake('ok'))
_, o2 = sc.handle({**msgs('hi'), 'context': 'app'}, 'ip-x', Fake('ok'))
sc.CHAT_ENABLED = True
rec('switched off: site gets /contact, app gets /feedback', '/contact' in o1['error'] and '/feedback' in o2['error'], (o1, o2))
class Boom:
    @property
    def messages(s): return s
    def create(s, **kw): raise RuntimeError('down')
_, o3 = sc.handle({**msgs('hi'), 'context': 'app'}, 'ip-y', Boom())
_, o4 = sc.handle(msgs('hi'), 'ip-z', Boom())
rec('model error: link for the right context, nothing leaked', '/feedback' in o3['error'] and '/contact' in o4['error'] and 'RuntimeError' not in o3['error'], (o3, o4))

print(f'{sum(res)}/{len(res)}')
sys.exit(0 if all(res) else 1)
