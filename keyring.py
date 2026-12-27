"""Per-workspace keys for saved credentials.

Before: one key (CRED_ENCRYPTION_KEY) locked every customer's saved logins.
Now: each workspace has its own data key. The data key is stored locked by the master key
(CRED_ENCRYPTION_KEY), and has a version number, so it can be rotated.

What this does:  one workspace's key cannot open another workspace's logins; a workspace can rotate its key
                 and the old key is destroyed once every login is re-locked with the new one.
What it does NOT: the master key still unlocks every workspace key, and our servers can read what they process.
                 This is not end-to-end encryption. The master key should move to a key service later.

Token format:  "k2.<version>.<fernet token>".  Anything else is an old token, locked by the master key directly.
"""
import base64
import os
import asyncio
from datetime import datetime

from cryptography.fernet import Fernet, InvalidToken
from pymongo.errors import DuplicateKeyError

PREFIX = "k2."

_dbf = None
_master: Fernet | None = None
_cache: dict = {}          # (str(org_id), version) -> Fernet


def init(db_getter, master_key: str):
    """db_getter: a function returning the database (so tests can swap it)."""
    global _dbf, _master
    _dbf = db_getter
    _master = Fernet(master_key.encode()) if master_key else None
    _cache.clear()


async def ensure_indexes():
    if _dbf is None or _d() is None:
        return
    try:
        await _d().org_keys.create_index([("orgId", 1), ("version", 1)], unique=True)
    except Exception as e:
        print(f"Could not ensure org_keys index: {e}")


def _d():
    return _dbf() if _dbf else None


def is_new_token(token: str) -> bool:
    return isinstance(token, str) and token.startswith(PREFIX)


def _need_master() -> Fernet:
    if _master is None:
        raise RuntimeError("CRED_ENCRYPTION_KEY not set")
    return _master


async def _load(org_id, version: int) -> Fernet:
    ck = (str(org_id), version)
    hit = _cache.get(ck)
    if hit:
        return hit
    doc = await _d().org_keys.find_one({"orgId": org_id, "version": version})
    if not doc or doc.get("status") == "destroyed" or not doc.get("wrapped"):
        raise RuntimeError("This workspace key is not available")
    raw = _need_master().decrypt(doc["wrapped"].encode())
    f = Fernet(raw)
    _cache[ck] = f
    return f


async def _active(org_id) -> tuple[int, Fernet]:
    """The newest usable key for a workspace. Creates the first one when there is none."""
    for _ in range(8):
        doc = await _d().org_keys.find_one({"orgId": org_id, "status": "active"}, sort=[("version", -1)])
        if doc:
            return doc["version"], await _load(org_id, doc["version"])
        if await _d().org_keys.find_one({"orgId": org_id}):
            await asyncio.sleep(0.05)      # a key just appeared (or a rotation is in progress): read it
            continue
        nxt = 1
        raw = Fernet.generate_key()
        try:
            await _d().org_keys.insert_one({
                "orgId": org_id, "version": nxt, "status": "active",
                "wrapped": _need_master().encrypt(raw).decode(), "createdAt": datetime.now(),
            })
        except DuplicateKeyError:
            continue      # another request created it first: read theirs
    raise RuntimeError("Could not create a workspace key")


async def encrypt_for_org(org_id, data: dict) -> str:
    import json
    if org_id is None:
        # No workspace (very old accounts): fall back to the master key, as before.
        return _need_master().encrypt(json.dumps(data).encode()).decode()
    ver, f = await _active(org_id)
    return f"{PREFIX}{ver}." + f.encrypt(json.dumps(data).encode()).decode()


_UNSET = object()


async def decrypt_for_org(org_id, token: str, *, expected_org=_UNSET) -> dict:
    """Opens a saved login. org_id is the workspace on the record that holds the token.
    expected_org is the workspace of whoever is asking. When given, the two must match, so a bug that hands
    one workspace another workspace's record cannot open it. Pass expected_org=None for a legacy user-scoped
    record; leave it out only for background jobs that act for the system."""
    import json
    if expected_org is not _UNSET and str(expected_org) != str(org_id):
        raise PermissionError("This saved login belongs to another workspace")
    if not is_new_token(token):
        return json.loads(_need_master().decrypt(token.encode()).decode())     # old token
    if org_id is None:
        raise RuntimeError("Workspace is unknown for this key")
    try:
        _, ver_s, body = token.split(".", 2)
        ver = int(ver_s)
    except ValueError:
        raise RuntimeError("Malformed credential token")
    f = await _load(org_id, ver)
    return json.loads(f.decrypt(body.encode()).decode())


async def status(org_id) -> dict:
    keys = await _d().org_keys.find({"orgId": org_id}).sort("version", 1).to_list(length=200)
    active = next((k for k in reversed(keys) if k.get("status") == "active"), None)
    counts: dict = {}
    legacy = 0
    total = 0
    async for c in _d().connections.find({"orgId": org_id, "credentialsEncrypted": {"$nin": ["", None]}}, {"credentialsEncrypted": 1}):
        total += 1
        t = c.get("credentialsEncrypted") or ""
        if is_new_token(t):
            v = t.split(".", 2)[1]
            counts[v] = counts.get(v, 0) + 1
        else:
            legacy += 1
    return {
        "activeVersion": active["version"] if active else None,
        "createdAt": active["createdAt"].isoformat() if active else None,
        "versions": [{"version": k["version"], "status": k.get("status"), "createdAt": k["createdAt"].isoformat()} for k in keys],
        "loginsSaved": total,
        "onActiveKey": counts.get(str(active["version"]), 0) if active else 0,
        "onOlderKey": sum(n for v, n in counts.items() if not active or v != str(active["version"])),
        "onMasterKeyOnly": legacy,
    }


async def rotate(org_id) -> dict:
    """New key, then re-lock every saved login with it. Old keys are destroyed only when nothing uses them any more."""
    old = await _d().org_keys.find({"orgId": org_id, "status": "active"}).to_list(length=50)
    last = await _d().org_keys.find_one({"orgId": org_id}, sort=[("version", -1)])
    nxt = (last["version"] + 1) if last else 1
    raw = Fernet.generate_key()
    await _d().org_keys.insert_one({
        "orgId": org_id, "version": nxt, "status": "active",
        "wrapped": _need_master().encrypt(raw).decode(), "createdAt": datetime.now(),
    })
    # From now on, new logins use the new key. Retire the older ones (still readable until re-locked).
    for k in old:
        await _d().org_keys.update_one({"_id": k["_id"]}, {"$set": {"status": "retired", "retiredAt": datetime.now()}})
    newf = await _load(org_id, nxt)
    moved, failed = 0, []
    async for c in _d().connections.find({"orgId": org_id, "credentialsEncrypted": {"$nin": ["", None]}}, {"credentialsEncrypted": 1}):
        tok = c["credentialsEncrypted"]
        if is_new_token(tok) and tok.split(".", 2)[1] == str(nxt):
            continue
        try:
            import json
            data = await decrypt_for_org(org_id, tok)
            fresh = f"{PREFIX}{nxt}." + newf.encrypt(json.dumps(data).encode()).decode()
            r = await _d().connections.update_one({"_id": c["_id"], "credentialsEncrypted": tok}, {"$set": {"credentialsEncrypted": fresh}})
            if r.modified_count == 1:
                moved += 1
            else:
                failed.append(str(c["_id"]))      # changed while we worked: leave the old key alive, try again later
        except Exception:
            failed.append(str(c["_id"]))
    destroyed = []
    if not failed:
        # Anything still locked by an older key (a login saved while we ran)? Keep those keys.
        still = set()
        async for c in _d().connections.find({"orgId": org_id, "credentialsEncrypted": {"$regex": "^k2\\."}}, {"credentialsEncrypted": 1}):
            still.add(int(c["credentialsEncrypted"].split(".", 2)[1]))
        for k in await _d().org_keys.find({"orgId": org_id, "status": "retired"}).to_list(length=200):
            if k["version"] not in still:
                await _d().org_keys.update_one({"_id": k["_id"]}, {"$set": {"status": "destroyed", "wrapped": None, "destroyedAt": datetime.now()}})
                _cache.pop((str(org_id), k["version"]), None)
                destroyed.append(k["version"])
    return {"newVersion": nxt, "reLocked": moved, "failed": failed, "oldKeysDestroyed": destroyed}


async def destroy_all(org_id) -> int:
    n = 0
    for k in await _d().org_keys.find({"orgId": org_id}).to_list(length=500):
        await _d().org_keys.update_one({"_id": k["_id"]}, {"$set": {"status": "destroyed", "wrapped": None, "destroyedAt": datetime.now()}})
        _cache.pop((str(org_id), k["version"]), None)
        n += 1
    return n
