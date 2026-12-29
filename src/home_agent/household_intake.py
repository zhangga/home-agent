"""Reviewed household operations. No photos, chats or stored recognition drafts."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from unicodedata import normalize

from .home_store import HouseholdStore, _clean_aliases, _normalize_key, format_iso, local_now

RECEIPT_TTL = 7 * 86400
MAX_ENTRIES = 50


def _text(value, field: str, maximum: int, *, required=False) -> str:
    if not isinstance(value, str) or not value.isprintable() or len(value) > maximum:
        raise ValueError(f"{field}须是 {maximum} 字内的单行文字。")
    value = value.strip()
    if required and not value:
        raise ValueError(f"请补充{field}。")
    return value


def _check_fields(data, allowed) -> None:
    if not isinstance(data, dict) or data.keys() - set(allowed):
        raise ValueError("只接受指定的业务字段，不要提交原文、附件或私人信息。")


def _ids(values, field, *, optional=False) -> list[int]:
    if (not isinstance(values, list) or len(values) > MAX_ENTRIES or (not optional and not values)
            or any(type(v) is not int or not 0 < v < 2**63 for v in values) or len(set(values)) != len(values)):
        raise ValueError(f"请核对{field}，需提供不重复的正整数编号。")
    return values


def _station_key(station: str) -> str:
    return "".join(normalize("NFKC", station).casefold().split())


def _code(raw) -> str:
    raw = _text(raw, "取件码", 36, required=True)
    code = normalize("NFKC", raw).upper().translate(str.maketrans("‐‑–—−", "-----"))
    code = "".join(code.split())
    if (not 2 <= len(code) <= 24 or not re.fullmatch(r"[A-Z0-9]+(?:-[A-Z0-9]+)*", code)
            or not any(c.isdigit() for c in code)):
        raise ValueError("请核对取件码，保留前导零和分段，只填字母、数字和短横线。")
    return code


def _deadline(value, now: datetime) -> str:
    value = _text(value, "取件截止时间", 32)
    if not value:
        return ""
    try:
        if len(value) == 10:
            return date.fromisoformat(value).isoformat()
        if not re.fullmatch(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::00)?(?:Z|[+-]\d\d:\d\d)?", value):
            raise ValueError
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo:
            stamp = stamp.astimezone(now.tzinfo).replace(tzinfo=None)
        return stamp.isoformat(timespec="minutes")
    except ValueError:
        raise ValueError("截止时间请按 YYYY-MM-DD 或 YYYY-MM-DDTHH:MM 填写，没写就留空。") from None


def _expiry(value) -> str:
    value = _text(value, "包装有效期", 10)
    if not value:
        return ""
    try:
        if len(value) == 7 and re.fullmatch(r"\d{4}-\d\d", value):
            date.fromisoformat(value + "-01")
            return value
        if len(value) == 10 and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise ValueError("请核对包装标注的有效期，填 YYYY-MM 或 YYYY-MM-DD，没看清就留空。")


def _fingerprint(station_key, code):
    return hashlib.sha256(f"{station_key}\0{code}".encode()).hexdigest()


def purge_pickup_receipts(conn, now: float) -> None:
    conn.execute("DELETE FROM collected_pickups WHERE collected_at<=?", (now - RECEIPT_TTL,))


def _check_room(conn, voice):
    if voice and not conn.execute(
        "SELECT 1 FROM household_state WHERE key='guest_mode' AND value='0'"
    ).fetchone():
        raise ValueError("访客模式下客厅暂停读写家庭物品、药盒和快递。")


class _Batch:
    """Build the same numbered result for a read-only preview and an atomic write."""

    def __init__(self, store, conn, now, *, save, actor, source):
        self.store, self.conn, self.now = store, conn, now
        self.save, self.actor, self.source = save, actor, source
        self.names = {}
        self.locations = {}
        self.parcels = {}
        self.medicines = set()

    def _lookup(self, name, aliases):
        if not self.names:
            for row in self.conn.execute("SELECT id,item_name,aliases_json,location,source FROM item_locations"):
                for key in [row["item_name"], *json.loads(row["aliases_json"])]:
                    self.names.setdefault(_normalize_key(key), {})[row["id"]] = row
        candidates = {}
        for value in [name, *aliases]:
            candidates.update(self.names.get(_normalize_key(value), {}))
        if len(candidates) > 1:
            raise ValueError("名称或别名匹配多件物品，请分开核对。")
        old = next(iter(candidates.values()), None)
        if old and _normalize_key(name) not in {
            _normalize_key(v) for v in [old["item_name"], *json.loads(old["aliases_json"])]
        }:
            raise ValueError("别名已被其他物品使用，请核对原名。")
        return old

    def item(self, entry, common_location, number):
        medicine = entry["kind"] == "medicine"
        allowed = {"kind", "item_name", "location", "aliases", "previous_location"}
        if medicine:
            allowed.update({"specification", "expires_on"})
        _check_fields(entry, allowed)
        name = _text(entry.get("item_name", ""), "物品名称", 60, required=True)
        location = _text(entry.get("location", common_location), "存放位置", 100, required=True)
        previous = _text(entry.get("previous_location", ""), "原位置", 100)
        aliases = entry.get("aliases", [])
        if not isinstance(aliases, list) or len(aliases) > 10:
            raise ValueError("别名最多 10 个。")
        aliases = _clean_aliases([_text(a, "别名", 40, required=True) for a in aliases])
        spec = _text(entry.get("specification", ""), "包装规格", 60)
        expires = _expiry(entry.get("expires_on", ""))
        old = self._lookup(name, aliases)
        canonical = old["item_name"] if old else name
        key = _normalize_key(canonical)
        if key in self.locations and self.locations[key] != location:
            raise ValueError("同一批中的相同物品有多个位置，请用不同名称区分。")
        result = {"item_name": canonical, "location": location}
        if aliases:
            result["aliases"] = aliases
        if medicine:
            result.update(specification=spec, expires_on=expires)
        if old and old["location"] != location:
            result["previous_location"] = old["location"]
            if previous != old["location"]:
                if self.save:
                    raise ValueError("原位置尚未核对或已发生变化，请重新预览，确认后传回 previous_location。")
                return dict(result, status="review")
        if previous and not old:
            raise ValueError("原物品已删除，请重新核对。")
        merged = _clean_aliases((json.loads(old["aliases_json"]) if old else []) + aliases)
        changed = not old or old["location"] != location or merged != json.loads(old["aliases_json"])
        status = "new" if not old else "updated" if changed else "unchanged"
        item_id = old["id"] if old else -number
        owner = "medicine" if medicine and (not old or old["source"] == "medicine") else self.source
        if changed and self.save:
            saved = self.store.write_location(
                self.conn, old, canonical, location, aliases, None, self.actor, owner,
            )
            item_id = saved["id"]
        self.locations[key] = location
        row = dict(id=item_id, item_name=canonical, location=location, aliases_json=json.dumps(merged),
                   source=owner if changed else old["source"])
        for value in [canonical, *merged]:
            self.names[_normalize_key(value)] = {item_id: row}
        if item_id > 0:
            result["item_id"] = item_id
        if medicine:
            identity = (item_id, spec, expires)
            existing = self.conn.execute(
                "SELECT id FROM medicine_batches WHERE item_id=? AND specification=? AND expires_on=?", identity,
            ).fetchone()
            if existing:
                result["batch_id"] = existing["id"]
            elif identity not in self.medicines:
                status = "new"
                if self.save:
                    result["batch_id"] = self.conn.execute(
                        "INSERT INTO medicine_batches(item_id,specification,expires_on) VALUES(?,?,?)", identity,
                    ).lastrowid
            self.medicines.add(identity)
        return dict(result, status=status)

    def pickup(self, entry):
        _check_fields(entry, {"kind", "station", "code", "deadline", "new_delivery"})
        station = _text(entry.get("station", ""), "取件点", 64, required=True)
        code = _code(entry.get("code", ""))
        deadline = _deadline(entry.get("deadline", ""), self.now)
        if type(entry.get("new_delivery", False)) is not bool:
            raise ValueError("请核对是否为重新使用相同取件码的新包裹。")
        key = _station_key(station)
        identity = (key, code)
        result = dict(station=station, code=code, deadline=deadline)
        old = self.parcels.get(identity) or self.conn.execute(
            "SELECT id,station,deadline FROM household_pickups WHERE station_key=? AND code=?", identity,
        ).fetchone()
        if old:
            if deadline and old["deadline"] and deadline != old["deadline"]:
                raise ValueError("同站点同码已有不同截止时间，请先核对原包裹。")
            result.update(station=old["station"], deadline=deadline or old["deadline"], status="unchanged")
            if old["id"]:
                result["pickup_id"] = old["id"]
            if deadline and not old["deadline"]:
                result["status"] = "updated"
                if self.save:
                    self.conn.execute("UPDATE household_pickups SET deadline=? WHERE id=?", (deadline, old["id"]))
            self.parcels[identity] = dict(result, id=old["id"])
            return result
        fingerprint = _fingerprint(key, code)
        receipt = self.conn.execute(
            "SELECT 1 FROM collected_pickups WHERE fingerprint=? AND collected_at>?",
            (fingerprint, self.now.timestamp() - RECEIPT_TTL),
        ).fetchone()
        if receipt and not entry.get("new_delivery"):
            return {"status": "collected", "station": station}
        pickup_id = None
        if self.save:
            self.conn.execute("DELETE FROM collected_pickups WHERE fingerprint=?", (fingerprint,))
            pickup_id = self.conn.execute(
                """INSERT INTO household_pickups(station,station_key,code,deadline,created_at)
                   VALUES(?,?,?,?,?)""", (station, key, code, deadline, format_iso(self.now)),
            ).lastrowid
            result["pickup_id"] = pickup_id
        self.parcels[identity] = dict(result, id=pickup_id)
        return dict(result, status="new")


class HouseholdIntake:
    """Household business state shared by the private assistant, room and local admin."""

    def __init__(self, store: HouseholdStore, *, source="admin", actor="家人", clock=local_now):
        self.store, self.source, self.actor, self.clock = store, source, actor, clock

    def intake(self, args: dict) -> dict:
        _check_fields(args, {"action", "entries", "location", "omit", "confirmed"})
        if args.get("action") not in ("preview", "save"):
            raise ValueError("请先预览或保存已核对的清单。")
        save = args["action"] == "save"
        if save and args.get("confirmed") is not True:
            raise ValueError("请先核对识别结果并确认可供全家使用。")
        entries = args.get("entries")
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_ENTRIES:
            raise ValueError("每批请提供 1–50 项。")
        omit = _ids(args.get("omit", []), "排除项", optional=True)
        if any(n > len(entries) for n in omit):
            raise ValueError("跳过的编号超出本次清单范围。")
        location = _text(args.get("location", ""), "统一位置", 100)
        now = self.clock()
        rows = []
        with self.store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE" if save else "BEGIN")
            _check_room(conn, self.source == "voice")
            batch = _Batch(self.store, conn, now, save=save, actor=self.actor, source=self.source)
            for number, entry in enumerate(entries, 1):
                if number in omit:
                    rows.append({"number": number, "status": "omitted"})
                    continue
                kind = entry.get("kind") if isinstance(entry, dict) else None
                try:
                    if kind in ("item", "medicine"):
                        result = batch.item(entry, location, number)
                    elif kind == "pickup":
                        result = batch.pickup(entry)
                    else:
                        raise ValueError("只支持物品、药盒和快递。")
                except ValueError as exc:
                    if save:
                        raise ValueError(f"第 {number} 项需核对，整批未保存。{exc}") from None
                    rows.append({"number": number, "status": "review", "issue": str(exc)})
                else:
                    rows.append({"number": number, "kind": kind, **result})
            if save:
                purge_pickup_receipts(conn, now.timestamp())
        counts = {s: sum(r["status"] == s for r in rows)
                  for s in ("new", "updated", "unchanged", "collected", "omitted", "review")}
        return {"saved": save, "entries": rows, "counts": counts}

    def pickups(self, args: dict) -> dict:
        _check_fields(args, {"action", "station", "include_codes", "scope", "pickup_ids"})
        action = args.get("action", "list")
        if action in ("collect", "delete"):
            return self._close_pickups(args, action)
        _check_fields(args, {"action", "station", "include_codes", "scope"})
        scope = args.get("scope", "pending")
        if action != "list" or scope not in ("pending", "due_today", "arrived_today"):
            raise ValueError("请核对快递操作或查询范围。")
        show = args.get("include_codes", False)
        if type(show) is not bool:
            raise ValueError("请明确是否需要取件码。")
        station = _station_key(_text(args.get("station", ""), "取件点", 64))
        now = self.clock()
        today = now.date().isoformat()
        with self.store._connect() as conn:
            conn.execute("BEGIN")
            _check_room(conn, self.source == "voice")
            fields = "id,station,station_key,deadline,created_at" + (",code" if show else "")
            rows = conn.execute(
                f"""SELECT {fields} FROM household_pickups WHERE (?='' OR station_key=?)
                   ORDER BY station_key,deadline='',deadline,id""", (station, station),
            ).fetchall()
        groups = {}
        for row in rows:
            due = row["deadline"]
            if scope == "due_today" and due[:10] != today:
                continue
            if scope == "arrived_today" and row["created_at"][:10] != today:
                continue
            ref = today if len(due) == 10 else now.replace(tzinfo=None).isoformat(timespec="minutes")
            item = {"id": row["id"], "deadline": due, "overdue": bool(due and due < ref),
                    "created_at": row["created_at"]}
            if show:
                item["code"] = row["code"]
            group = groups.setdefault(row["station_key"], {"station": row["station"], "pickups": []})
            group["pickups"].append(item)
        return {"groups": list(groups.values()), "count": sum(len(g["pickups"]) for g in groups.values())}

    def _close_pickups(self, args, action):
        _check_fields(args, {"action", "pickup_ids"})
        ids = _ids(args.get("pickup_ids"), "取件记录")
        now = int(self.clock().timestamp())
        with self.store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _check_room(conn, self.source == "voice")
            for pickup_id in ids:
                row = conn.execute("SELECT * FROM household_pickups WHERE id=?", (pickup_id,)).fetchone()
                if not row:
                    raise ValueError("有包裹已取或已删除，请重新查询。此次未更改任何包裹。")
                if action == "collect":
                    conn.execute("INSERT OR REPLACE INTO collected_pickups VALUES(?,?)",
                                 (_fingerprint(row["station_key"], row["code"]), now))
                conn.execute("DELETE FROM household_pickups WHERE id=?", (pickup_id,))
            purge_pickup_receipts(conn, now)
            remaining = conn.execute("SELECT count(*) FROM household_pickups").fetchone()[0]
        return {"action": action, "count": len(ids), "remaining": remaining}

    def medicines(self, args: dict) -> dict:
        _check_fields(args, {"action", "batch_id", "query"})
        action = args.get("action", "list")
        with self.store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE" if action == "delete" else "BEGIN")
            _check_room(conn, self.source == "voice")
            if action == "delete":
                _check_fields(args, {"action", "batch_id"})
                batch_id, = _ids([args.get("batch_id")], "药盒批次")
                row = conn.execute("SELECT item_id FROM medicine_batches WHERE id=?", (batch_id,)).fetchone()
                if not row:
                    raise ValueError("未找到该批药盒，请刷新后核对。")
                conn.execute("DELETE FROM medicine_batches WHERE id=?", (batch_id,))
                conn.execute("""DELETE FROM item_locations WHERE id=? AND source='medicine'
                               AND NOT EXISTS(SELECT 1 FROM medicine_batches WHERE item_id=?)""",
                             (row["item_id"], row["item_id"]))
                return {"deleted": True}
            _check_fields(args, {"action", "query"})
            if action != "list":
                raise ValueError("请查询或删除指定批次。")
            query = _normalize_key(_text(args.get("query", ""), "药盒关键词", 60))
            rows = conn.execute("""
                SELECT b.id AS batch_id,b.item_id,i.item_name,i.location,i.aliases_json,b.specification,b.expires_on
                FROM medicine_batches b JOIN item_locations i ON i.id=b.item_id
                ORDER BY b.expires_on='',b.expires_on,b.id
            """).fetchall()
        medicines = []
        for r in rows:
            labels = [r["item_name"], *json.loads(r["aliases_json"]), r["specification"], r["location"]]
            if not query or any(query in _normalize_key(t) for t in labels):
                medicines.append({k: r[k] for k in r.keys() if k != "aliases_json"})
        return {"batches": medicines}
