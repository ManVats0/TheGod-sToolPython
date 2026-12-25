"""Plain facts about a table, worked out with pandas. No AI, no network.

Two jobs:
  1. receipt(before, after): what cleaning or a pipeline run changed, in counts and money.
  2. insights(df): a few facts about the cleaned table (totals, biggest items, month over month,
     date gaps, odd rows, near duplicates).

Everything returned is JSON safe (plain int, float, str, None, list, dict).
Every number is worked out from the table passed in. Nothing here claims a cause.
"""
from __future__ import annotations

import math
import re
import warnings

import numpy as np
import pandas as pd

MAX_ROWS = 300_000          # insights look at the first rows only on very big tables
AMOUNT_WORDS = ("amount", "total", "revenue", "sales", "price", "value", "cost", "spend", "payment", "balance", "debit", "credit")


# ── small helpers ────────────────────────────────────────────────────────────
def _py(x):
    """numpy / pandas scalar -> plain python, NaN and inf -> None."""
    if x is None:
        return None
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, (np.floating, float)):
        f = float(x)
        return None if (math.isnan(f) or math.isinf(f)) else f
    if isinstance(x, (pd.Timestamp,)):
        return x.strftime("%Y-%m-%d")
    if isinstance(x, (np.bool_,)):
        return bool(x)
    return x


def _r(x, nd=2):
    x = _py(x)
    return None if x is None else round(x, nd)


def _quality(df: pd.DataFrame) -> int:
    """Same formula the Analyse screen uses: share of cells that are not empty."""
    return int(round((1 - int(df.isnull().sum().sum()) / max(df.size, 1)) * 100))


_LABEL_NAME = re.compile(r"(^|[_\s.-])(id|no|num|number|ref|index|uuid|key|row)([_\s.-]|$)|#|id$", re.I)


def _is_idlike(s: pd.Series, name="") -> bool:
    """A column that only labels the row: every value different, and either text, or whole numbers that
    count up or down (or are named like an id). A column of different amounts is NOT a label."""
    n = int(s.notna().sum())
    if n < 5 or s.nunique(dropna=True) / n <= 0.95:
        return False
    if pd.api.types.is_numeric_dtype(s):
        sv = s.dropna()
        if not (sv % 1 == 0).all():
            return False
        return bool(sv.is_monotonic_increasing or sv.is_monotonic_decreasing or _LABEL_NAME.search(str(name)))
    return s.dtype == object


def _is_rowlabel(name, s: pd.Series) -> bool:
    """A column that only labels the row (an id or number). Names and emails are NOT labels."""
    if not _is_idlike(s, name):
        return False
    return pd.api.types.is_numeric_dtype(s) or bool(_LABEL_NAME.search(str(name)))


def _numeric_cols(df: pd.DataFrame) -> list[str]:
    out = []
    for c in df.columns:
        s = df[c]
        if pd.api.types.is_bool_dtype(s):
            continue
        if pd.api.types.is_numeric_dtype(s) and s.notna().any() and not _is_idlike(s, c):
            out.append(c)
    return out


def _amount_col(df: pd.DataFrame, nums: list[str]) -> str | None:
    if not nums:
        return None
    for c in nums:
        if any(w in str(c).lower() for w in AMOUNT_WORDS):
            return c
    return nums[0]


_DMY = re.compile(r"^\s*(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})")


def _date_order(vals: pd.Series) -> str:
    """'iso' (year first), 'day' (day first), 'month' (month first) or 'ambiguous' (cannot tell)."""
    first_big = second_big = seen = False
    for v in vals.head(2000):
        m = _DMY.match(v)
        if not m:
            continue
        seen = True
        a, b = int(m.group(1)), int(m.group(2))
        first_big |= a > 12
        second_big |= b > 12
    if not seen:
        return "iso"
    if first_big and not second_big:
        return "day"
    if second_big and not first_big:
        return "month"
    return "ambiguous"


def _date_col(df: pd.DataFrame):
    """(column name, parsed datetime Series) for the first column that is mostly dates, else (None, None)."""
    for c in df.columns:
        s = df[c]
        if pd.api.types.is_numeric_dtype(s) or pd.api.types.is_bool_dtype(s):
            continue
        sample = s.dropna().astype(str).head(200)
        if len(sample) < 5:
            continue
        # needs a digit and a separator, so plain words and ids are never read as dates
        if not sample.str.contains(r"\d").all() or not sample.str.contains(r"[-/.:]|\s[A-Za-z]{3}").mean() > 0.9:
            continue
        order = _date_order(s.dropna().astype(str))
        if order == "ambiguous":
            continue            # 03/04/2026 could be 3 April or 4 March: say nothing rather than guess
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            parsed = pd.to_datetime(s, errors="coerce", dayfirst=(order == "day"))
        if parsed.notna().sum() >= 0.8 * s.notna().sum() and parsed.notna().sum() >= 5:
            return c, parsed
    return None, None


# ── snapshot + receipt ───────────────────────────────────────────────────────
def snapshot(df: pd.DataFrame) -> dict:
    """Cheap numbers taken before and after a change (and saved after each pipeline run)."""
    d = df.iloc[:MAX_ROWS] if len(df) > MAX_ROWS else df
    cols = {}
    numeric = set(_numeric_cols(d))
    for c in d.columns:
        s = d[c]
        info = {"empty": int(s.isna().sum())}
        if c in numeric:
            sv = s.dropna()
            info.update(kind="number", sum=_py(sv.sum()), mean=_py(sv.mean()), min=_py(sv.min()), max=_py(sv.max()))
        else:
            info["kind"] = "other"
        cols[str(c)] = info
    return {
        "rows": int(len(df)),
        "columns": int(df.shape[1]),
        "empty_rows": int(d.isnull().all(axis=1).sum()),
        "duplicate_rows": int(d.duplicated().sum()),
        "empty_cells": int(d.isnull().sum().sum()),
        "quality": _quality(d),
        "looked_at_rows": int(len(d)),
        "cols": cols,
    }


def receipt(before: dict, after: dict) -> dict:
    """What changed between two snapshots. Only states differences; says nothing about why."""
    removed = max(before["rows"] - after["rows"], 0)
    totals = []
    for name, b in before["cols"].items():
        a = after["cols"].get(name)
        if not a or b.get("kind") != "number" or a.get("kind") != "number":
            continue
        bs, as_ = b.get("sum"), a.get("sum")
        if bs is None or as_ is None:
            continue
        if abs(as_ - bs) > 1e-9 * max(1.0, abs(bs)):
            totals.append({"column": name, "before": _r(bs), "after": _r(as_), "change": _r(as_ - bs)})
    totals.sort(key=lambda t: -abs(t["change"] or 0))
    filled = {}
    for name, b in before["cols"].items():
        a = after["cols"].get(name)
        if a and b["empty"] > a["empty"]:
            filled[name] = b["empty"] - a["empty"]
    filled_list = sorted(({"column": k, "count": v} for k, v in filled.items()), key=lambda x: -x["count"])
    return {
        "rows_before": before["rows"],
        "rows_after": after["rows"],
        "rows_removed": removed,
        "duplicate_rows_before": before["duplicate_rows"],
        "empty_rows_before": before["empty_rows"],
        "cells_filled": int(sum(filled.values())),
        "filled_by_column": filled_list[:5],
        "quality_before": before["quality"],
        "quality_after": after["quality"],
        "total_changes": totals[:4],
        "columns_before": before["columns"],
        "columns_after": after["columns"],
        "partial": before["looked_at_rows"] < before["rows"] or after["looked_at_rows"] < after["rows"],
    }


# ── insights about one table ─────────────────────────────────────────────────
def insights(df: pd.DataFrame) -> dict:
    """A short list of plain facts. Each item: {kind, title, text, ...numbers}. Empty list is fine."""
    partial = len(df) > MAX_ROWS
    d = (df.iloc[:MAX_ROWS] if partial else df).reset_index(drop=True)
    items: list[dict] = []
    if len(d) < 5 or d.shape[1] < 1:
        return {"items": [], "looked_at_rows": int(len(d)), "partial": partial}

    nums = _numeric_cols(d)
    amount = _amount_col(d, nums)

    # 1. totals and averages
    for c in ([amount] + [x for x in nums if x != amount])[:3] if amount else []:
        sv = d[c].dropna()
        items.append({
            "kind": "totals", "column": str(c),
            "title": f"{c}: total and average",
            "text": f"{c} adds up to {_fmt(sv.sum())}, an average of {_fmt(sv.mean())} per row (lowest {_fmt(sv.min())}, highest {_fmt(sv.max())}).",
            "sum": _r(sv.sum()), "mean": _r(sv.mean()), "min": _r(sv.min()), "max": _r(sv.max()),
        })

    # 2. biggest items (who makes up most of the amount)
    if amount is not None:
        sv = d[amount]
        if sv.notna().any() and (sv.dropna() >= 0).all() and sv.sum() > 0:
            best = None
            for c in d.columns:
                if c == amount or pd.api.types.is_numeric_dtype(d[c]) or pd.api.types.is_bool_dtype(d[c]):
                    continue
                u = d[c].nunique(dropna=True)
                if 3 <= u <= max(3, len(d) // 2):
                    best = c
                    break
            if best is not None:
                g = d.groupby(best, dropna=True)[amount].sum().sort_values(ascending=False)
                top = g.head(3)
                share = float(top.sum() / g.sum()) * 100 if g.sum() else 0.0
                if len(g) > 3:
                    names = ", ".join(str(i) for i in top.index)
                    items.append({
                        "kind": "concentration", "column": str(best), "amount_column": str(amount),
                        "title": f"Biggest {best} values",
                        "text": f"The top 3 {best} values ({names}) make up {share:.0f}% of {amount}.",
                        "share_percent": _r(share, 1),
                        "top": [{"name": str(i), "value": _r(v)} for i, v in top.items()],
                    })

    # 3. month over month and date gaps
    dcol, parsed = _date_col(d)
    if dcol is not None:
        ok = parsed.notna()
        dates = parsed[ok]
        items.append({
            "kind": "date_range", "column": str(dcol),
            "title": "Date range",
            "text": f"{dcol} runs from {dates.min():%Y-%m-%d} to {dates.max():%Y-%m-%d}.",
            "from": dates.min().strftime("%Y-%m-%d"), "to": dates.max().strftime("%Y-%m-%d"),
        })
        months = dates.dt.to_period("M")
        measure = d.loc[ok, amount] if amount is not None else pd.Series(1.0, index=dates.index)
        by_month = measure.groupby(months).sum()
        if len(by_month) >= 3:
            last, prev = by_month.iloc[-1], by_month.iloc[-2]
            # the newest month may be only part of a month: say so instead of calling it a drop
            last_day = dates[months == months.max()].max()
            part = last_day.day < last_day.days_in_month
            if prev not in (0, None) and not (isinstance(prev, float) and math.isnan(prev)) and prev != 0:
                ch = float((last - prev) / abs(prev)) * 100
                what = amount if amount is not None else "rows"
                word = "higher" if ch > 0 else "lower"
                txt = f"{months.max()} {what} is {abs(ch):.0f}% {word} than {months.max() - 1}."
                if part:
                    txt += f" The file ends on {last_day:%Y-%m-%d}, so {months.max()} may be only part of a month."
                items.append({
                    "kind": "month_change", "column": str(dcol),
                    "title": "Month over month",
                    "text": txt, "month": str(months.max()), "previous_month": str(months.max() - 1),
                    "change_percent": _r(ch, 1), "last_month_may_be_partial": bool(part),
                })
        uniq = dates.dt.normalize().drop_duplicates().sort_values()
        if len(uniq) >= 20:
            gaps = uniq.diff().dt.days.dropna()
            med = float(gaps.median()) if len(gaps) else 1.0
            limit = max(7.0, 5 * med)
            if gaps.max() > limit:
                i = int(gaps.values.argmax())
                gs, ge = uniq.iloc[i], uniq.iloc[i + 1]
                items.append({
                    "kind": "date_gap", "column": str(dcol),
                    "title": "A gap in the dates",
                    "text": f"There are no rows between {gs:%Y-%m-%d} and {ge:%Y-%m-%d} ({int(gaps.max())} days). The source may have missed that time.",
                    "from": gs.strftime("%Y-%m-%d"), "to": ge.strftime("%Y-%m-%d"), "days": int(gaps.max()),
                })

    # 4. odd rows (far outside the usual range)
    if amount is not None:
        sv = d[amount].dropna()
        if len(sv) >= 20:
            q1, q3 = sv.quantile(0.25), sv.quantile(0.75)
            iqr = q3 - q1
            if iqr > 0:
                lo, hi = q1 - 3 * iqr, q3 + 3 * iqr
                bad = d[(d[amount] < lo) | (d[amount] > hi)]
                if len(bad):
                    top = bad.reindex(bad[amount].sub(sv.median()).abs().sort_values(ascending=False).index).head(5)
                    items.append({
                        "kind": "odd_rows", "column": str(amount),
                        "title": "Rows far outside the usual range",
                        "text": f"{len(bad)} rows have a {amount} far outside the usual range ({_fmt(lo)} to {_fmt(hi)}). They may be real, so they were not changed.",
                        "count": int(len(bad)), "usual_low": _r(lo), "usual_high": _r(hi),
                        "rows": [{"row": int(i) + 2, "value": _r(v)} for i, v in top[amount].items()],
                    })

    # 5. near duplicates (same everything except a row label)
    key = [c for c in d.columns if not _is_rowlabel(c, d[c])]
    if len(key) >= 2 and len(key) < d.shape[1]:
        n = int(d.duplicated(subset=key).sum())
        if 0 < n <= len(d) * 0.5 and d.duplicated().sum() == 0:
            items.append({
                "kind": "near_duplicates",
                "title": "Rows that repeat apart from their id",
                "text": f"{n} rows match another row in every column except an id column. They were kept. If they are recurring items such as rent or subscriptions, that is normal.",
                "count": n,
            })

    return {"items": items, "looked_at_rows": int(len(d)), "partial": partial}


def _fmt(x) -> str:
    x = _py(x)
    if x is None:
        return "n/a"
    if abs(x) >= 1000 or float(x).is_integer():
        return f"{x:,.0f}"
    return f"{x:,.2f}"


# ── compare with an earlier run (pipelines) ──────────────────────────────────
def compare_runs(now: dict, history: list[dict]) -> list[dict]:
    """Plain notes about how this run differs from earlier ones.

    `now` and each item of `history` is a snapshot() dict (newest history item first).
    Needs at least 4 earlier runs before it says anything about size, so a new pipeline never raises an alarm.
    """
    notes: list[dict] = []
    if now is None:
        return notes
    past = [h for h in history if h]
    if len(past) >= 4:
        rows = [h["rows"] for h in past[:8]]
        med = float(np.median(rows))
        lo, hi = min(rows), max(rows)
        spread = max(hi - lo, 0.05 * med)
        if med > 0 and (now["rows"] < lo - spread * 0.5 or now["rows"] > hi + spread * 0.5):
            ch = (now["rows"] - med) / med * 100
            notes.append({
                "kind": "rows",
                "text": f"{abs(ch):.0f}% {'more' if ch > 0 else 'fewer'} rows than usual. This run has {now['rows']:,}; the last {len(rows)} runs had {lo:,} to {hi:,}.",
            })
    last = past[0] if past else None
    if last:
        new_cols = [c for c in now["cols"] if c not in last["cols"]]
        gone = [c for c in last["cols"] if c not in now["cols"]]
        if new_cols:
            notes.append({"kind": "new_columns", "text": "New column" + ("s" if len(new_cols) > 1 else "") + " since the last run: " + ", ".join(new_cols[:5]) + "."})
        if gone:
            notes.append({"kind": "missing_columns", "text": "Column" + ("s" if len(gone) > 1 else "") + " no longer there: " + ", ".join(gone[:5]) + "."})
        for c, info in now["cols"].items():
            p = last["cols"].get(c)
            if not p or now["rows"] < 20 or last["rows"] < 20:
                continue
            n_pct = info["empty"] / max(now["rows"], 1) * 100
            p_pct = p["empty"] / max(last["rows"], 1) * 100
            if n_pct - p_pct >= 20:
                notes.append({"kind": "more_empty", "text": f"{c} is now {n_pct:.0f}% empty. It was {p_pct:.0f}% on the last run."})
        if len(notes) > 8:
            notes = notes[:8]
        a_now, a_prev = now["cols"], last["cols"]
        for c, info in a_now.items():
            p = a_prev.get(c)
            if p and info.get("kind") == "number" and p.get("kind") == "number" and p.get("sum") not in (None, 0) and info.get("sum") is not None:
                ch = (info["sum"] - p["sum"]) / abs(p["sum"]) * 100
                if abs(ch) >= 25 and len(past) >= 4:
                    notes.append({"kind": "total_change", "text": f"{c} total is {abs(ch):.0f}% {'higher' if ch > 0 else 'lower'} than on the last run."})
                    break
    return notes
