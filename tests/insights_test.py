"""Checks for insights.py. Run: python tests/insights_test.py   Every expected number is worked out by hand."""
import json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import numpy as np, pandas as pd
import insights as I

res = []
def ok(name, cond, detail=""):
    res.append(bool(cond)); print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  :: {detail}"))

def kinds(r): return {i["kind"]: i for i in r["items"]}

# ── receipt ────────────────────────────────────────────────────────────────
raw = pd.DataFrame({"id": range(1, 11), "name": list("abcdefghij"),
                    "amount": [100, 100, 200, None, 300, 300, 50, 50, 25, None]})
raw.loc[1, ["id", "name"]] = raw.loc[0, ["id", "name"]]           # row 1 duplicates row 0 exactly
raw.loc[5, ["id", "name"]] = raw.loc[4, ["id", "name"]]           # row 5 duplicates row 4 exactly
b = I.snapshot(raw)
ok("snapshot counts rows, duplicates, empty cells", b["rows"] == 10 and b["duplicate_rows"] == 2 and b["empty_cells"] == 2, b)
clean = raw.drop_duplicates().copy()
clean["amount"] = clean["amount"].fillna(0)
a = I.snapshot(clean)
r = I.receipt(b, a)
ok("receipt: rows removed = 2", r["rows_removed"] == 2 and r["rows_before"] == 10 and r["rows_after"] == 8, r)
ok("receipt: duplicates before = 2", r["duplicate_rows_before"] == 2)
ok("receipt: empty cells filled = 2 (amount, once the dup rows are gone only 2 remain)", r["cells_filled"] == 2, r["cells_filled"])
ok("receipt: amount total 1125 -> 725 (dups 100+300 gone)",
   r["total_changes"] and r["total_changes"][0]["before"] == 1125 and r["total_changes"][0]["after"] == 725 and r["total_changes"][0]["change"] == -400, r["total_changes"])
ok("receipt: quality goes up", r["quality_after"] > r["quality_before"], (r["quality_before"], r["quality_after"]))
ok("receipt is JSON safe", json.dumps(r, allow_nan=False))
same = I.receipt(b, b)
ok("no change -> nothing claimed", same["rows_removed"] == 0 and same["cells_filled"] == 0 and same["total_changes"] == [] )

# ── insights on a realistic table ──────────────────────────────────────────
rng = np.random.default_rng(1)
dates = pd.date_range("2026-01-01", "2026-04-20", freq="D")
rows = []
for i, d in enumerate(dates):
    cust = ["Acme", "Beta", "Cora", "Dune", "Echo", "Fox"][i % 6]
    rows.append({"order_id": 1000 + i, "date": d.strftime("%Y-%m-%d"), "customer": cust, "amount": 100.0 + (i % 5)})
df = pd.DataFrame(rows)
df.loc[40:60, "amount"] = 100.0                     # keep it simple
ins = I.insights(df); k = kinds(ins)
ok("totals item present and correct", "totals" in k and abs(k["totals"]["sum"] - df["amount"].sum()) < 0.01 and k["totals"]["min"] == 100.0, k.get("totals"))
ok("date range correct", k["date_range"]["from"] == "2026-01-01" and k["date_range"]["to"] == "2026-04-20", k.get("date_range"))
# month over month: April has 20 days, March 31 days, so April sum is lower, and file ends 20 Apr => partial
mm = k["month_change"]
apr = df[df.date.str.startswith("2026-04")].amount.sum(); mar = df[df.date.str.startswith("2026-03")].amount.sum()
ok("month change equals hand-worked percent", abs(mm["change_percent"] - round((apr - mar) / mar * 100, 1)) < 0.06, mm)
ok("month change warns that April is only part of a month", mm["last_month_may_be_partial"] and "part of a month" in mm["text"], mm)
ok("concentration: top 3 of 6 equal customers = about 50%", abs(k["concentration"]["share_percent"] - 50.0) < 2, k.get("concentration"))
ok("no odd rows on tidy data", "odd_rows" not in k)
ok("no gap on continuous dates", "date_gap" not in k)
ok("order_id (a row label) is not summed", all(i.get("column") != "order_id" for i in ins["items"] if i["kind"] == "totals"))
ok("insights JSON safe", json.dumps(ins, allow_nan=False))

# gap
g = df[~df.date.between("2026-02-10", "2026-02-27")].reset_index(drop=True)
kg = kinds(I.insights(g))
ok("date gap found (11 Feb to 28 Feb)", "date_gap" in kg and kg["date_gap"]["from"] == "2026-02-09" and kg["date_gap"]["to"] == "2026-02-28" and kg["date_gap"]["days"] == 19, kg.get("date_gap"))

# odd rows, and the row number must match the saved file (header = row 1) even after rows were dropped
o = df.copy(); o.loc[10, "amount"] = 50000.0
o = o.drop(index=[3, 4]).reset_index(drop=False)   # index no longer 0..n, like after drop_duplicates
o = o.drop(columns="index"); o.index = [i + 5 for i in range(len(o))]
ko = kinds(I.insights(o))
pos = list(o["amount"]).index(50000.0)
ok("odd row found with its row number in the file", "odd_rows" in ko and ko["odd_rows"]["rows"][0]["value"] == 50000.0 and ko["odd_rows"]["rows"][0]["row"] == pos + 2, ko.get("odd_rows"))

# near duplicates: same date/customer/amount, different order_id
n = pd.DataFrame({"order_id": range(1, 31), "date": ["2026-01-05"] * 30, "customer": ["Acme"] * 30, "amount": [10.0] * 30})
n = pd.concat([n, pd.DataFrame({"order_id": range(31, 61), "date": pd.date_range("2026-02-01", periods=30).strftime("%Y-%m-%d"), "customer": ["Beta"] * 30, "amount": range(100, 130)})], ignore_index=True)
kn = kinds(I.insights(n))
ok("near duplicates flagged when only the id differs", "near_duplicates" in kn and kn["near_duplicates"]["count"] == 29, kn.get("near_duplicates"))
# people table: unique names and emails must NOT make everyone look like a duplicate
p = pd.DataFrame({"name": [f"Person {i}" for i in range(40)], "email": [f"p{i}@x.com" for i in range(40)], "country": ["IN"] * 40, "age": [30] * 40})
ok("people with unique names are not flagged as duplicates", "near_duplicates" not in kinds(I.insights(p)), kinds(I.insights(p)).get("near_duplicates"))

# dates written 03/04/2026 cannot be read safely: no month claims
amb = pd.DataFrame({"date": [f"{(i % 12) + 1:02d}/{(i % 12) + 1:02d}/2026" for i in range(60)], "amount": range(60)})
ka = kinds(I.insights(amb))
ok("ambiguous day/month dates: no date or month claims", "date_range" not in ka and "month_change" not in ka, ka.keys())
dm = pd.DataFrame({"date": [f"{(i % 28) + 1:02d}/{(i % 3) + 1:02d}/2026" for i in range(90)], "amount": [10.0] * 90})
kd = kinds(I.insights(dm))
ok("day first dates are recognised when a day is above 12", "date_range" in kd and kd["date_range"]["from"] == "2026-01-01" and kd["date_range"]["to"] == "2026-03-28", kd.get("date_range"))

# an id column turns into decimals once an empty row is dropped (NaN): it must still not be summed
f = df.copy(); f.loc[len(f)] = [np.nan] * 4; f = f.dropna(how="all")
f["order_id"] = f["order_id"].astype(float)
ok("float order_id that counts up is still a label, not a total", all(i.get("column") != "order_id" for i in I.insights(f)["items"] if i["kind"] == "totals"))
# but whole-number amounts that differ every row are real amounts
w = pd.DataFrame({"customer": list("abcde") * 6, "amount": [37, 12, 95, 4, 61, 80, 22, 53, 9, 70, 31, 48, 66, 15, 90, 27, 58, 3, 84, 41, 19, 76, 8, 63, 34, 99, 50, 11, 72, 25]})
ok("unsorted whole-number amounts are still summed", any(i["kind"] == "totals" and i["column"] == "amount" for i in I.insights(w)["items"]))

# edge cases
ok("tiny table -> no items", I.insights(pd.DataFrame({"a": [1, 2]}))["items"] == [])
ok("empty table does not crash", I.insights(pd.DataFrame())["items"] == [])
ok("all text table does not crash", isinstance(I.insights(pd.DataFrame({"a": list("abcdefgh"), "b": list("ababcdab")}))["items"], list))
nan = pd.DataFrame({"amount": [np.nan] * 30, "date": ["2026-01-01"] * 30})
ok("all-empty amount does not crash", json.dumps(I.insights(nan), allow_nan=False))
neg = pd.DataFrame({"customer": list("abcabcabcabcabcabcabc"), "amount": [(-1) ** i * (i + 1) for i in range(21)]})
ok("negative amounts: no share-of-total claim", "concentration" not in kinds(I.insights(neg)))
ok("snapshot of empty table works", I.snapshot(pd.DataFrame())["rows"] == 0)

# ── compare with earlier runs ─────────────────────────────────────────────
def snap(rows, cols=None, empty=0, total=1000.0):
    cols = cols or ["id", "amount"]
    return {"rows": rows, "cols": {c: {"empty": empty, "kind": "number", "sum": total} if c == "amount" else {"empty": 0, "kind": "other"} for c in cols}}
hist = [snap(1000), snap(1010), snap(990), snap(1005), snap(995)]
ok("normal run: no notes", I.compare_runs(snap(1002), hist) == [], I.compare_runs(snap(1002), hist))
big = I.compare_runs(snap(700), hist)
ok("much smaller run is noted, with the usual range", any(x["kind"] == "rows" and "990" in x["text"] and "1,010" in x["text"] for x in big), big)
ok("new pipeline (3 earlier runs) says nothing about size", not any(x["kind"] == "rows" for x in I.compare_runs(snap(10), hist[:3])))
nc = I.compare_runs(snap(1000, ["id", "amount", "region"]), hist)
ok("new column noticed", any(x["kind"] == "new_columns" and "region" in x["text"] for x in nc), nc)
gone = I.compare_runs(snap(1000, ["id"]), hist)
ok("missing column noticed", any(x["kind"] == "missing_columns" and "amount" in x["text"] for x in gone), gone)
emp = I.compare_runs(snap(1000, empty=400), hist)
ok("column suddenly 40% empty noticed", any(x["kind"] == "more_empty" and "40%" in x["text"] for x in emp), emp)
tot = I.compare_runs(snap(1000, total=600.0), hist)
ok("total 40% lower noticed", any(x["kind"] == "total_change" and "40%" in x["text"] for x in tot), tot)
ok("first ever run: nothing", I.compare_runs(snap(500), []) == [])
ok("None is safe", I.compare_runs(None, hist) == [])

print(sum(res), "/", len(res))
sys.exit(0 if all(res) else 1)
