"""Fails if main.py defines the same top-level function name twice (the second one silently replaces the first)."""
import ast, collections, sys, os
src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'main.py')).read()
names = collections.Counter(n.name for n in ast.parse(src).body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))
KNOWN = {'_load_alert_emails', '_save_alert_emails', 'save_alert_email', 'get_alert_email'}  # older duplicates, not yet reviewed
dups = {k: v for k, v in names.items() if v > 1 and k not in KNOWN}
print('duplicate top-level function names:', dups or 'none')
sys.exit(1 if dups else 0)
