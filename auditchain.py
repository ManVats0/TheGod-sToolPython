"""A tamper-evident audit log.

Every audit entry of a workspace carries its position (seq), the fingerprint of the entry before it (prevHash)
and its own fingerprint (hash), a SHA-256 over the entry's contents. Changing or deleting an old entry breaks the chain,
and `verify` finds where.

What this does:  anyone who edits or removes an entry in the middle leaves a mark that `verify` reports. If you keep the
                 latest fingerprint somewhere else (the "checkpoint"), cutting off the end is caught too.
What it does NOT: someone with full write access to the database AND the code could rebuild the whole chain after
                 editing it. The checkpoint kept outside our database is what protects against that.
Entries written before this feature have no fingerprint; they are counted, not checked.
"""
import asyncio
import hashlib
import json
import random
from datetime import datetime

from pymongo.errors import DuplicateKeyError

GENESIS = "0" * 64
CORE = ("userId", "actorId", "actorType", "action", "category", "resourceType", "resourceId",
        "resourceName", "status", "severity", "correlationId")


def _canon(o) -> str:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def normalize(v):
    """Make a value look exactly like it will after a trip through the database (plain JSON types)."""
    return None if v is None else json.loads(json.dumps(v, default=str))


def ms(dt: datetime) -> datetime:
    return dt.replace(microsecond=(dt.microsecond // 1000) * 1000)


def payload_of(d: dict, seq: int, prev: str) -> dict:
    at = d["createdAt"]
    return {
        "seq": seq, "prev": prev, "org": str(d["orgId"]),
        "at": at.strftime("%Y-%m-%dT%H:%M:%S.") + f"{at.microsecond // 1000:03d}",
        **{k: d.get(k) for k in CORE},
        "changes": d.get("changes"), "metadata": d.get("metadata"),
    }


def hash_of(d: dict, seq: int, prev: str) -> str:
    return hashlib.sha256(_canon(payload_of(d, seq, prev)).encode("utf-8")).hexdigest()


async def ensure_indexes(db):
    try:
        # One "claim" per position. The unique _id makes two writers unable to take the same seq.
        await db.audit_chain_claims.create_index([("orgId", 1), ("seq", 1)], unique=True)
        await db.audit_logs.create_index([("orgId", 1), ("seq", 1)])
    except Exception as e:
        print(f"Could not ensure audit chain index: {e}")


async def write(db, doc: dict) -> None:
    """Insert one audit entry into its workspace's chain. Never loses the entry: if the chain cannot be extended
    after several tries, the entry is saved without a fingerprint."""
    org = doc.get("orgId")
    doc["createdAt"] = ms(doc["createdAt"])
    doc["metadata"] = normalize(doc.get("metadata")) or {}
    doc["changes"] = normalize(doc.get("changes"))
    if org is None:
        await db.audit_logs.insert_one(doc)
        return
    for attempt in range(40):
        last = await db.audit_logs.find_one({"orgId": org, "seq": {"$exists": True}}, sort=[("seq", -1)],
                                            projection={"seq": 1, "hash": 1})
        seq = (last["seq"] + 1) if last else 1
        prev = last["hash"] if last else GENESIS
        d = dict(doc)
        d["seq"], d["prevHash"] = seq, prev
        d["hash"] = hash_of(d, seq, prev)
        try:
            await db.audit_chain_claims.insert_one({"_id": f"{org}:{seq}", "orgId": org, "seq": seq})
        except DuplicateKeyError:
            await asyncio.sleep(random.random() * 0.02 * (attempt + 1))
            continue
        try:
            await db.audit_logs.insert_one(d)
        except Exception:
            await db.audit_chain_claims.delete_one({"_id": f"{org}:{seq}"})
            raise
        try:
            await db.audit_heads.update_one({"_id": str(org), "seq": {"$lt": seq}},
                                            {"$set": {"seq": seq, "hash": d["hash"], "at": d["createdAt"]}}, upsert=True)
        except DuplicateKeyError:
            pass          # a newer entry already moved the checkpoint
        except Exception as e:
            print(f"Audit checkpoint not updated: {e}")
        return
    print("⚠ Audit chain busy: entry saved without a fingerprint")
    await db.audit_logs.insert_one(doc)


async def verify(db, org, limit: int = 200000, anchor_seq: int | None = None, anchor_hash: str | None = None) -> dict:
    problems: list = []

    def bad(seq, why):
        if len(problems) < 50:
            problems.append({"seq": seq, "problem": why})

    checked, prev_seq, prev_hash, first_seq = 0, None, None, None
    cursor_seq, partial = 0, False
    anchor_ok = None
    while True:
        batch = await db.audit_logs.find({"orgId": org, "seq": {"$gt": cursor_seq}}).sort("seq", 1).limit(2000).to_list(length=2000)
        if not batch:
            break
        for d in batch:
            seq = d["seq"]
            if first_seq is None:
                first_seq = seq
                if seq != 1:
                    bad(1, f"entries 1 to {seq - 1} are missing")
                elif d.get("prevHash") != GENESIS:
                    bad(seq, "the first entry does not start the chain")
            elif seq != prev_seq + 1:
                bad(prev_seq + 1, f"{seq - prev_seq - 1} entr{'y is' if seq - prev_seq - 1 == 1 else 'ies are'} missing")
            if prev_hash is not None and d.get("prevHash") != prev_hash and seq == prev_seq + 1:
                bad(seq, "does not follow the entry before it")
            try:
                if hash_of(d, seq, d.get("prevHash")) != d.get("hash"):
                    bad(seq, "this entry was changed after it was written")
            except Exception:
                bad(seq, "this entry cannot be read")
            if anchor_seq is not None and seq == anchor_seq:
                anchor_ok = (d.get("hash") == anchor_hash)
            prev_seq, prev_hash = seq, d.get("hash")
            checked += 1
            cursor_seq = seq
            if checked >= limit:
                partial = True
                break
        if partial:
            break
    head = await db.audit_heads.find_one({"_id": str(org)})
    if not partial and head and (prev_seq is None or head["seq"] > prev_seq or (head["seq"] == prev_seq and head.get("hash") != prev_hash)):
        bad((prev_seq or 0) + 1, "the newest entries are missing or were replaced")
    if anchor_seq is not None and anchor_ok is None and not partial:
        bad(anchor_seq, "your checkpoint entry is missing")
    elif anchor_ok is False:
        bad(anchor_seq, "does not match your checkpoint: this entry was changed")
    unprotected = await db.audit_logs.count_documents({"orgId": org, "seq": {"$exists": False}})
    return {
        "ok": not problems, "checked": checked, "partial": partial, "problems": problems,
        "unprotectedEarlier": unprotected,
        "checkpoint": {"seq": prev_seq, "hash": prev_hash} if prev_seq else None,
        "checkpointMatched": anchor_ok if anchor_seq is not None else None,
    }


async def checkpoint(db, org) -> dict | None:
    """The newest chained entry of this workspace, read from the log itself (not from the shortcut pointer).
    Keep a copy somewhere the system cannot change: it is what catches a rebuilt chain."""
    cur = db.audit_logs.find({"orgId": org, "seq": {"$exists": True}}, {"seq": 1, "hash": 1}).sort("seq", -1).limit(1)
    async for d in cur:
        return {"seq": d["seq"], "hash": d["hash"]}
    return None
