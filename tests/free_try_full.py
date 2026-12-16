"""Free try returns the preview rows plus up to 5,000 rows for the free download. Run: python tests/free_try_full.py"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import free_try

def csv_bytes(n):
    return ("id,name,amount\n" + "\n".join(f"{i},Cust {i},{i*10}" for i in range(n))).encode()

ok = 0
def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name); ok += 0 if cond else 1

r = free_try.preview("a.csv", csv_bytes(50))
check("small file: preview is 20 rows", r["shown"] == 20 and len(r["rows"]) == 21)
check("small file: full rows are all 50 + header", len(r["fullRows"]) == 51 and r["fullTruncated"] is False)
check("small file: first 20 match", r["fullRows"][:21] == r["rows"])
r = free_try.preview("a.csv", csv_bytes(6000))
check("6000 rows: full rows capped at 5000 + header", len(r["fullRows"]) == 5001 and r["fullTruncated"] is True)
check("6000 rows: totalRows still 6000", r["totalRows"] == 6000)
r = free_try.preview("a.csv", csv_bytes(5000))
check("exactly 5000 rows is not truncated", len(r["fullRows"]) == 5001 and r["fullTruncated"] is False)
r = free_try.preview("a.csv", b"a,b\n")
check("header only still errors", r.get("ok") is False)
sys.exit(1 if ok else 0)
