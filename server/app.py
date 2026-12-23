#!/usr/bin/env python3
"""AnotherEidos private server + GM admin (stdlib only).

Game API mirrors the official protocol (docs/api-spec.md): responses are
ApiResponseBase{status, player, ret}; auth via API-TOKEN header issued at join.
GM admin at /gm (token in data/gm_admin_token.txt): search players by ID/name,
send mail with unit/equipment/item/currency rewards (claimed in-game via mail),
revoke unclaimed mail, audit log, gacha pool list + test draws.
All 284 world gacha housings + 20 equipment housings are enabled (private server).
"""
import gzip
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import sqlite3
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
import sys as _sys
if BASE not in _sys.path: _sys.path.insert(0, BASE)
DATA = os.path.join(BASE, "data")
MASTER_PATH = os.path.join(BASE, "master-bundle.json")
PORT = int(os.environ.get("AE_PORT", "2088"))
APP_VERSION = "5.21.0"

MASTER = json.load(open(MASTER_PATH, encoding="utf-8"))["ret"]
# Official catalog gap (verified 2026-12-22 against docs/catalog-keys.txt,
# 75,265 keys): master_unit_arts/battle_params reference
# sinbadknight@cc / sinbadthief@cc / saunerbeast@cc, but the official
# catalog only carries the base names (CharacterAnimation{Images,Data}/
# Unit/<base>), so the client logs Addressables InvalidKey for the @cc
# forms and there is no bundle to mirror from R2 -- the key itself is
# absent upstream. Alias those three to the base sprite in the served
# master so rank-2 art loads instead of erroring.
_CC_ALIAS = {"sinbadknight@cc": "sinbadknight",
             "sinbadthief@cc": "sinbadthief",
             "saunerbeast@cc": "saunerbeast"}
for _art in MASTER.get("master_unit_arts", []):
    if _art.get("pixel_art") in _CC_ALIAS:
        _art["pixel_art"] = _CC_ALIAS[_art["pixel_art"]]
for _unit in MASTER.get("master_units", []):
    for _bp in _unit.get("battle_params") or []:
        if _bp.get("file_name") in _CC_ALIAS:
            _bp["file_name"] = _CC_ALIAS[_bp["file_name"]]
# Expected bundle sizes from the official catalog manifest. The client
# verifies size/CRC per bundle; serving a cache file whose size differs
# (e.g. truncated by an old fetch bug) fails every retry and black-
# screens battle loading, so cache hits are validated against this map
# and refetched on mismatch (self-healing).
BUNDLE_SIZES = {}
try:
    with open(os.path.join(BASE, "bundle-sizes.json"), encoding="utf-8") as _f:
        BUNDLE_SIZES = {k: int(v) for k, v in json.load(_f).items()}
except Exception:
    BUNDLE_SIZES = {}
UNITS = {u["id"]: u for u in MASTER["master_units"]}
EQUIPS = {e["id"]: e for e in MASTER["master_equipments"]}
ITEMS = {i["id"]: i for i in MASTER["master_items"]}
# Master equipment EXP progression is cumulative per (rarity, limit_break).
EQUIP_EXPS = {}
for _ex in MASTER.get("master_equipment_exps", []):
    EQUIP_EXPS.setdefault((int(_ex.get("rarity") or 0),
                           int(_ex.get("limit_break") or 0)), []).append(
        (int(_ex.get("level") or 1), int(_ex.get("total") or 0)))
for _rows in EQUIP_EXPS.values():
    _rows.sort()
CHAPTERS = {c["id"]: c for c in MASTER["master_chapters"]}
# Client UserExpStaminaMaster.asset (masterdata bundle): cumulative
# TotalExp threshold per player level 1..120 (stamina max is 100 at every
# level). The client derives the displayed level ONLY from player.exp
# (UserDataCalculator.GetPlayerLevel(exp) over this table; UpdatePlayer
# never reads player.level), so player_obj must send cumulative exp.
USER_EXP_TOTAL = [
    0, 500, 1300, 2540, 3860, 5260, 6740, 8300, 9940, 11660, 13460, 15340,
    17300, 19340, 21460, 23660, 25940, 28300, 30740, 33260, 35860, 38540,
    41300, 44140, 47060, 50060, 53140, 56300, 59540, 62890, 66350, 69920,
    73600, 77390, 81290, 85490, 89990, 94790, 99890, 105290, 110990,
    116990, 123290, 129890, 136790, 143990, 151490, 159290, 167390,
    175790, 184490, 193490, 202990, 212990, 223490, 234490, 245990,
    257990, 270490, 283490, 296990, 310990, 325490, 340490, 355990,
    371990, 388990, 406990, 425990, 445990, 466990, 488990, 511990,
    535990, 560990, 586990, 613990, 641990, 670990, 700990, 731990,
    763990, 796990, 830990, 865990, 901990, 938990, 976990, 1015990,
    1055990, 1096990, 1138990, 1181990, 1225990, 1270990, 1316990,
    1363990, 1411990, 1460990, 1510990, 1561990, 1613990, 1667990,
    1723990, 1781990, 1841990, 1903990, 1967990, 1967990, 2033990,
    2101990, 2171990, 2244990, 2320990, 2399990, 2481990, 2566990,
    2654990, 2745990, 2839990,
]
REWARDS = {}
for r in MASTER["master_rewards"]:
    REWARDS.setdefault(r["reward_id"], []).append(r)
HOUSINGS = MASTER["master_world_gacha_housings"]
EQUIP_HOUSINGS = MASTER["master_equipment_gacha_housings"]
PIECE_SHOPS = {s["id"]: s for s in MASTER.get("master_piece_shops", [])}
EXCHANGE_ITEMS = {(e["event_id"], e["sort"]): e for e in MASTER.get("master_exchange_items", [])}
GALLERIES = MASTER.get("master_galleries", [])
# Growth-system master indexes (P1): unit promote rows are keyed
# rare*100 + stage*10 + 1 (e.g. rarity 3 stage 1 -> 311); skill level-up
# costs are per (class_id, rarity) with level{L}_item_id_k/num_k columns
# for L=2..7; equipment skill costs keyed by master_equipment_skill_levelup_id.
PROMOTIONS = {p["id"]: p for p in MASTER.get("master_unit_promotions", [])}
SKILL_LEVELUP = {(s["class_id"], s["rarity"]): s for s in MASTER.get("master_skill_level_up", [])}
EQUIP_SKILL_LEVELUP = {s["id"]: s for s in MASTER.get("master_equipment_skill_level_ups", [])}
LIMIT_BREAKS = {r["limit_break_num"]: r for r in MASTER.get("master_unit_limit_breaks", [])}
ETERNAL_RING_ITEM_ID = 30005  # 永遠のリング (master_items)
# Ether piece-coin item ids by rarity (master_items 160001 gold/6,
# 160002 silver/5, 160003 bronze/4); piece-shop prices are paid in the
# coin of the shop's rarity, and item_type 4/5/6 grants that coin.
ETHER_ITEM_BY_RARITY = {6: 160001, 5: 160002, 4: 160003}
ETHER_RARITY_BY_ITEM = {v: k for k, v in ETHER_ITEM_BY_RARITY.items()}

# Official gacha UP tables (built from official probability pages; see gacha_up.json).
GACHA_UP = {}
try:
    GACHA_UP = json.load(open(os.path.join(BASE, "gacha_up.json"), encoding="utf-8"))
except Exception:
    GACHA_UP = {}
WORLD_GROUPS = {1000 + i: h["housing_id"] for i, h in enumerate(HOUSINGS)}
EQUIP_GROUPS = {2000 + i: h["housing_id"] for i, h in enumerate(EQUIP_HOUSINGS)}
WORLD_GROUP_OF = {v: k for k, v in WORLD_GROUPS.items()}
EQUIP_GROUP_OF = {v: k for k, v in EQUIP_GROUPS.items()}


# Scout banner asset name = banner + "_JP.png"/"_EN.png"/"_TC.png"
# (ResourceManager.GetScoutBannerAssetName). The catalog only carries
# Housing_PickUP_179..291_single_* and Weapon_*_Single_* banners;
# housings without their own banner fall back to a known-good base so
# the scout screen never renders a white (null-sprite) banner block.
_WORLD_BANNER_OK = {f"Housing_PickUP_{n}_single" for n in range(179, 292)}
_EQUIP_BANNER_OK = {"Weapon_Constant_001_Single"} | {
    f"Weapon_PickUP_{n:03d}_Single" for n in range(9, 19)}


def banner_base(h, equip=False):
    hid = h["housing_id"]
    if equip:
        if hid.endswith("Constant_001"):
            base = "Weapon_Constant_001_Single"
        else:
            try:
                base = f"Weapon_PickUP_{int(hid.rsplit('_', 1)[1]):03d}_Single"
            except (ValueError, IndexError):
                base = "Weapon_Constant_001_Single"
        return base if base in _EQUIP_BANNER_OK else "Weapon_Constant_001_Single"
    base = hid + "_single"
    return base if base in _WORLD_BANNER_OK else "Housing_PickUP_291_single"


def gacha_detail(h, detail_number, equip=False, sort_id=None):
    # The client pairs adjacent same-housing entries into x1/x10
    # (UIScout.makePremiumGachaObjList sorts by sort_id, housing_id,
    # lottery_count), so every housing must ship BOTH details.
    x10 = detail_number >= 2
    if sort_id is None:
        sort_id = h.get("sort_id")
    return {"detail_number": detail_number,
            "next_detail_number": 0 if x10 else 2,
            "banner": banner_base(h, equip),
            "max_count": 0, "max_daily_count": 0,
            "lottery_count": 10 if x10 else 1,
            # Official wgacha/list capture 2026-12-22: Premium detail
            # ticket_id 20010 x1/x10, stone_qty 4/40 (not 100/1000).
            "ticket_id": 20010, "ticket_qty": 10 if x10 else 1,
            "stone_qty": 40 if x10 else 4,
            "housing_id": h["housing_id"], "point_item_id": "", "point_item_qty": "",
            "gacha_type": h.get("gacha_type") or "",
            "sort_id": sort_id if sort_id is not None else 5000,
            "ratio_url": h.get("ratio_url") or "https://anothereidos-r.info/news/"}


def gacha_groups(h, group_id, equip=False, sort_id=None):
    return [{"id": group_id, "banner": banner_base(h, equip),
             "scout_group": group_id,
             "start_date": "2020-01-01 00:00:00",
             "end_date": "2099-12-31 23:59:59",
             "detail": gacha_detail(h, n, equip, sort_id)} for n in (1, 2)]


def _weighted_pool(entry, table):
    """Returns (objects, weights) using official rates: rarity rate shared by roster,
    pickup rate added on top for that unit."""
    weights = {}
    if entry.get("unit_rates"):
        for i, r in entry["unit_rates"].items():
            if int(i) in table:
                weights[int(i)] = float(r)
        objs = [table[i] for i in weights]
        return objs, [weights[o["id"]] for o in objs]
    for rarity, ids in (entry.get("roster") or {}).items():
        rate = float((entry.get("rates") or {}).get(str(rarity), 0) or 0)
        if ids and rate > 0:
            share = rate / len(ids)
            for i in ids:
                if i in table:
                    weights[i] = weights.get(i, 0.0) + share
    for p in entry.get("pickup") or []:
        if p.get("id") in table:
            weights[p["id"]] = weights.get(p["id"], 0.0) + float(p.get("rate") or 0)
    objs = [table[i] for i in weights]
    return objs, [weights[o["id"]] for o in objs]

os.makedirs(DATA, exist_ok=True)
DB = sqlite3.connect(os.path.join(DATA, "ae.db"), check_same_thread=False, timeout=30)
DB.row_factory = sqlite3.Row
DB.execute("PRAGMA journal_mode=WAL")
DB.execute("PRAGMA busy_timeout=30000")
DB.execute("PRAGMA synchronous=NORMAL")
# Single shared connection: serialize all DB access (ThreadingHTTPServer).
DB_LOCK = threading.RLock()
LOG_LOCK = threading.Lock()
FETCH_SEM = threading.Semaphore(4)
FETCH_LOCKS = {}
FETCH_LOCKS_GUARD = threading.Lock()
DB.executescript("""
CREATE TABLE IF NOT EXISTS accounts(email TEXT PRIMARY KEY, pass_hash TEXT, habbit_token TEXT);
CREATE TABLE IF NOT EXISTS players(uuid TEXT PRIMARY KEY, email TEXT, name TEXT, hero_name TEXT,
  level INT DEFAULT 1, exp INT DEFAULT 0, stamina INT DEFAULT 120, doller INT DEFAULT 0,
  dvs INT DEFAULT 0, token TEXT, created_at TEXT, last_login TEXT);
CREATE TABLE IF NOT EXISTS player_units(id INTEGER PRIMARY KEY AUTOINCREMENT, uuid TEXT, unit_id INT,
  exp INT DEFAULT 0, bonds INT DEFAULT 0, possession INT DEFAULT 1, promotion_num INT DEFAULT 0,
  limit_break_num INT DEFAULT 0, skill_levels TEXT DEFAULT '1,1,1', favorite INT DEFAULT 0, created_at TEXT);
CREATE TABLE IF NOT EXISTS player_equipments(id INTEGER PRIMARY KEY AUTOINCREMENT, uuid TEXT,
  master_equipment_id INT, level INT DEFAULT 1, exp INT DEFAULT 0,
  limit_break_num INT DEFAULT 0, favorite INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS player_items(uuid TEXT, item_id INT, qty INT DEFAULT 0, PRIMARY KEY(uuid,item_id));
CREATE TABLE IF NOT EXISTS mails(id INTEGER PRIMARY KEY AUTOINCREMENT, uuid TEXT, title TEXT, description TEXT,
  icon TEXT DEFAULT '', created_at TEXT, limit_date TEXT, received_date TEXT, revoked INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS mail_items(id INTEGER PRIMARY KEY AUTOINCREMENT, mail_id INT, kind TEXT, ref_id INT, qty INT);
CREATE TABLE IF NOT EXISTS quest_progress(uuid TEXT, chapter_id INT, status INT DEFAULT 0, PRIMARY KEY(uuid,chapter_id));
CREATE TABLE IF NOT EXISTS gacha_counts(uuid TEXT, housing_id TEXT, total INT DEFAULT 0, PRIMARY KEY(uuid,housing_id));
CREATE TABLE IF NOT EXISTS announcements(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, body TEXT, tab INT DEFAULT 1, priority INT DEFAULT 1, created_at TEXT, valid INT DEFAULT 1);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, action TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS parties(uuid TEXT, number INT, name TEXT DEFAULT '', unit_list TEXT DEFAULT '',
  equipment_list TEXT DEFAULT '', PRIMARY KEY(uuid,number));
CREATE TABLE IF NOT EXISTS player_piece_coins(uuid TEXT, rarity INT, amount INT DEFAULT 0, PRIMARY KEY(uuid,rarity));
CREATE TABLE IF NOT EXISTS piece_shop_purchases(uuid TEXT, shop_id INT, count INT DEFAULT 0, PRIMARY KEY(uuid,shop_id));
CREATE TABLE IF NOT EXISTS item_exchanges(uuid TEXT, event_id INT, sort INT, count INT DEFAULT 0, PRIMARY KEY(uuid,event_id,sort));
CREATE TABLE IF NOT EXISTS friendships(uuid TEXT, friend_uuid TEXT, status INT DEFAULT 0, updated_at TEXT, PRIMARY KEY(uuid,friend_uuid));
CREATE TABLE IF NOT EXISTS login_bonus_state(uuid TEXT, bonus_id INT, stamp INT DEFAULT 0,
  last_date TEXT DEFAULT '', PRIMARY KEY(uuid,bonus_id));
""")
for _col, _decl in (("lang", "TEXT DEFAULT 'en'"), ("stamina_ts", "INT DEFAULT 0")):
    try:
        DB.execute(f"ALTER TABLE players ADD COLUMN {_col} {_decl}")
    except sqlite3.OperationalError:
        pass
try:
    DB.execute("ALTER TABLE player_units ADD COLUMN like_val INT DEFAULT 100")
except sqlite3.OperationalError:
    pass
try:
    DB.execute("ALTER TABLE player_units ADD COLUMN art_set_id INT DEFAULT 0")
except sqlite3.OperationalError:
    pass
try:
    DB.execute("ALTER TABLE player_equipments ADD COLUMN skill_level INT DEFAULT 1")
except sqlite3.OperationalError:
    pass
try:
    DB.execute("ALTER TABLE player_equipments ADD COLUMN exp INT DEFAULT 0")
except sqlite3.OperationalError:
    pass
# Migrations for ApiPlayer profile fields (added 2026-12-21 bug scan).
for _col, _decl in (("partner_id", "INT DEFAULT 0"), ("partner_rank", "INT DEFAULT 0"),
                    ("supporter_id", "INT DEFAULT 0"), ("supporter_equipment_id", "INT DEFAULT 0"),
                    ("players_comment", "TEXT DEFAULT ''"), ("bg_image", "INT DEFAULT 0")):
    try:
        DB.execute(f"ALTER TABLE players ADD COLUMN {_col} {_decl}")
    except sqlite3.OperationalError:
        pass
# Quest status enum migration (2026-12-21 residual-risk fix): client
# StageStatus is {CLOSE=0, OPEN_NEW=1, OPEN=2, STAR1=3, STAR2=4, STAR3=5,
# STAR4=6}, but older server builds stored raw star counts (win=1..3) and
# 0 for "started". Those are the only values old code could write, so
# 1/2/3 unambiguously mean cleared with that many stars -> +2, and 0 means
# started-but-not-cleared -> OPEN(2). Guarded by PRAGMA user_version so it
# runs exactly once; new writes already use the client enum.
if DB.execute("PRAGMA user_version").fetchone()[0] < 1:
    DB.execute("UPDATE quest_progress SET status=CASE "
               "WHEN status=0 THEN 2 "
               "WHEN status IN (1,2,3) THEN status+2 "
               "ELSE status END")
    DB.execute("PRAGMA user_version=1")
# Party/unit semantics migration (2026-12-22): parties.unit_list and
# players.partner_id/supporter_id are UnitIDs (master unit_id), not
# player_units row ids (ConnectManager.UpdateParties feeds the CSV to
# IntArrayToUnitIDs; UIParty looks characters up by UnitID and dies on
# a miss -> black party screen). Older builds and the test-account
# script stored row ids. Translate row ids to unit_ids where the value
# is not itself a valid unit_id; also repair empty skill_levels, which
# makes the client's Int32.Parse throw and abort unit registration.
if DB.execute("PRAGMA user_version").fetchone()[0] < 2:
    DB.execute("UPDATE player_units SET skill_levels='1,1,1' "
               "WHERE skill_levels IS NULL OR skill_levels=''")
    _row_to_unit = {}
    for _r in DB.execute("SELECT id, uuid, unit_id FROM player_units"):
        _row_to_unit[(_r["uuid"], _r["id"])] = _r["unit_id"]

    def _fix_unit_ref(uuid_, v):
        try:
            v = int(v)
        except (TypeError, ValueError):
            return 0
        if v in UNITS:
            return v
        return _row_to_unit.get((uuid_, v), 0)

    for _r in DB.execute("SELECT uuid, number, unit_list FROM parties").fetchall():
        _fixed = []
        for _tok in (_r["unit_list"] or "").split(","):
            _tok = _tok.strip()
            if not _tok:
                continue
            _uid = _fix_unit_ref(_r["uuid"], _tok)
            if _uid:
                _fixed.append(str(_uid))
        _new = ",".join(_fixed)
        if _new != (_r["unit_list"] or ""):
            DB.execute("UPDATE parties SET unit_list=? WHERE uuid=? AND number=?",
                       (_new, _r["uuid"], _r["number"]))
    for _r in DB.execute("SELECT uuid, partner_id, supporter_id FROM players").fetchall():
        _sets, _vals = [], []
        for _f in ("partner_id", "supporter_id"):
            _old = _r[_f] or 0
            if _old:
                _new = _fix_unit_ref(_r["uuid"], _old)
                if _new != _old:
                    _sets.append(f"{_f}=?")
                    _vals.append(_new)
        if _sets:
            DB.execute(f"UPDATE players SET {','.join(_sets)} WHERE uuid=?", (*_vals, _r["uuid"]))
    DB.execute("PRAGMA user_version=2")
DB.commit()


def safe_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def audit(action, detail):
    DB.execute("INSERT INTO audit(ts,action,detail) VALUES(?,?,?)", (now(), action, json.dumps(detail, ensure_ascii=False)))
    DB.commit()


def status_ok():
    return {"status": 200, "error": "", "servertime": int(time.time() * 1000), "apierr": "0",
            "maintenance": 0, "versions": {"App": APP_VERSION, "addressables": {"target": "addressable_01", "version": "2"}},
            "request_uninstall": 0}


def status_err(code="E-0001-01", msg=""):
    s = status_ok()
    s.update({"status": 400, "error": msg, "apierr": code})
    return s


def _col(p, name, default=0):
    try:
        v = p[name]
    except (IndexError, KeyError):
        return default
    return default if v is None else v


def piece_coins_obj(uuid):
    """ApiResponsePieceCoin[]: ether balances by rarity (4 bronze/5 silver/6 gold).
    Official capture 2026-12-22: pieceCoin is [] when the player has no
    balance; only send the three rarity rows once any balance exists."""
    have = {r["rarity"]: r["amount"] for r in
            DB.execute("SELECT * FROM player_piece_coins WHERE uuid=?", (uuid,))}
    if not any(have.get(r, 0) > 0 for r in (4, 5, 6)):
        return []
    return [{"rarity": r, "current_amount": have.get(r, 0)} for r in (4, 5, 6)]


def add_piece_coin(uuid, rarity, qty):
    rarity, qty = safe_int(rarity), safe_int(qty)
    if rarity not in (4, 5, 6) or qty == 0:
        return
    DB.execute("INSERT INTO player_piece_coins(uuid,rarity,amount) VALUES(?,?,?) "
               "ON CONFLICT(uuid,rarity) DO UPDATE SET amount=MAX(0,amount+excluded.amount)",
               (uuid, rarity, qty))


def piece_coin_balance(uuid, rarity):
    r = DB.execute("SELECT amount FROM player_piece_coins WHERE uuid=? AND rarity=?",
                   (uuid, safe_int(rarity))).fetchone()
    return r["amount"] if r else 0


def player_obj(p):
    # exp on the wire is cumulative (see USER_EXP_TOTAL); players.exp in
    # the DB is the within-level remainder maintained by battle_end, and
    # GM-set levels may have exp=0, so send threshold(level)+remainder.
    level = max(1, min(safe_int(p["level"], 1), len(USER_EXP_TOTAL)))
    total_exp = USER_EXP_TOTAL[level - 1] + max(0, safe_int(p["exp"]))
    # Field order matters for the client's JsonUtility envelope parse
    # (Newtonsoft is used for only one response type; see ApiRequest
    # Post MoveNext): uuid/token applied on device but exp-onward did
    # not (home Lv1/0/0, stamina formula with recovery_time=0), so
    # int/string fields go first and long/ulong/array fields last.
    # recovery_time is epoch MILLISECONDS (CommonScene.updateStamina).
    return {"uuid": p["uuid"], "token": p["token"] or "", "name": p["name"] or "", "hero_name": p["hero_name"] or "",
            "level": p["level"], "stamina": effective_stamina(p), "doller": p["doller"],
            "partner_rank": _col(p, "partner_rank"),
            "supporter_equipment_id": _col(p, "supporter_equipment_id") or None, "lang": _col(p, "lang", "en") or "en", "invalid_expiring": None,
            "players_comment": _col(p, "players_comment", ""), "last_login": p["last_login"] or "",
            "invalid": 0, "msg": "", "created_at": p["created_at"] or "", "debug_time_shift_sec": 0,
            "bg_image": _col(p, "bg_image"),
            # Numeric long/ulong, official form. Root cause of the
            # Lv1/0/0 home display was NOT parsing: callbackConnect-
            # Complete skips UpdatePlayer when base_address equals
            # mSelectLauncherServerAddress, and our repack had
            # launcherUrl == apiServerUrl. Fixed in the client
            # BuildConfiguration (launcher ae.slayyou.cv vs api IP).
            "exp": total_exp, "recovery_time": int(time.time() * 1000),
            "dvs": p["dvs"], "dvs_payment": 0,
            "partner_id": _col(p, "partner_id"), "supporter_id": _col(p, "supporter_id"),
            "pieceCoin": piece_coins_obj(p["uuid"])}


def get_player_by_token(token):
    if not token:
        return None
    return DB.execute("SELECT * FROM players WHERE token=?", (token,)).fetchone()


def grant(uuid, kind, ref_id, qty):
    """Grant a reward to a player. Returns list of ApiResponseAttachedItem-like dicts."""
    out = []
    qty = safe_int(qty)
    if qty <= 0:
        return out
    qty = min(qty, 1000000)
    if kind == "unit":
        if ref_id not in UNITS:
            return out
        row = DB.execute("SELECT * FROM player_units WHERE uuid=? AND unit_id=?", (uuid, ref_id)).fetchone()
        if row:
            DB.execute("UPDATE player_units SET possession=possession+?, bonds=bonds+? WHERE id=?", (qty, qty, row["id"]))
        else:
            DB.execute("INSERT INTO player_units(uuid,unit_id,possession,like_val,created_at) VALUES(?,?,?,?,?)", (uuid, ref_id, qty, 100, now()))
        out.append({"id": 0, "item_id": ref_id, "qty": qty, "expiring": ""})
    elif kind == "equipment":
        if ref_id not in EQUIPS:
            return out
        for _ in range(qty):
            DB.execute("INSERT INTO player_equipments(uuid,master_equipment_id) VALUES(?,?)", (uuid, ref_id))
        out.append({"id": 0, "item_id": ref_id, "qty": qty, "expiring": ""})
    elif kind == "item":
        if ref_id not in ITEMS:
            return out
        DB.execute("INSERT INTO player_items(uuid,item_id,qty) VALUES(?,?,?) ON CONFLICT(uuid,item_id) DO UPDATE SET qty=qty+excluded.qty",
                   (uuid, ref_id, qty))
        out.append({"id": 0, "item_id": ref_id, "qty": qty, "expiring": ""})
    elif kind == "doller":
        DB.execute("UPDATE players SET doller=doller+? WHERE uuid=?", (qty, uuid))
        out.append({"id": 0, "item_id": 3, "qty": qty, "expiring": ""})
    elif kind == "dvs":
        DB.execute("UPDATE players SET dvs=dvs+? WHERE uuid=?", (qty, uuid))
        out.append({"id": 0, "item_id": 1, "qty": qty, "expiring": ""})
    DB.commit()
    return out


def _default_art_set_id(unit_id, promotion_num):
    # Client treats art_set_id=0 as "unset": it falls back to
    # GetFirstArtDataByUnitId(unit, promotion, type=0), which returns
    # null for units whose rank art has no type-0 row (12 units) and
    # aborts unit registration; it also fires a change_art per unit.
    # Always send the real master art_set_id instead.
    m = UNITS.get(unit_id) or {}
    params = m.get("battle_params") or []
    if not params:
        return 0
    idx = min(max(safe_int(promotion_num), 0), len(params) - 1)
    return safe_int(params[idx].get("art_set_id"))


def _norm_skill_levels(v):
    # Client does skill_levels.Split(',') + Int32.Parse per part;
    # an empty string throws and aborts UpdateUnits mid-list.
    parts = []
    for p in str(v or "").split(","):
        try:
            parts.append(str(int(p)))
        except ValueError:
            parts.append("1")
    while len(parts) < 3:
        parts.append("1")
    return ",".join(parts[:3])


def _norm_created_at(v):
    if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
        return datetime.fromtimestamp(int(v), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return v or ""


def unit_obj(r):
    # ApiResponseUnitData.like is the likability value actually stored on
    # the unit; like_status follows the master fav thresholds (30/50/100).
    # Do not clamp to 100: that hid gifts below max intimacy and made the
    # interaction-gift flow impossible to verify on the seeded account.
    like = max(0, min(100, safe_int(_col(r, "like_val", 100), 100)))
    like_status = 3 if like >= 100 else 2 if like >= 50 else 1 if like >= 30 else 0
    art = _col(r, "art_set_id") or _default_art_set_id(r["unit_id"], r["promotion_num"])
    return {"id": r["id"], "unit_id": r["unit_id"], "art_set_id": art, "like": like, "exp": r["exp"], "bonds": r["bonds"],
            "possession": r["possession"], "promotion_num": r["promotion_num"], "limit_break_num": r["limit_break_num"],
            "skill_levels": _norm_skill_levels(r["skill_levels"]), "favorite": r["favorite"], "like_status": like_status,
            "created_at": _norm_created_at(r["created_at"])}


def unit_exstills_obj(uuid):
    """ApiResponseExStillData[] for every master_still whose unlock
    condition the player meets. This list is the ONLY lock input for
    Interaction CG: UIInteractStillPanel.UpdateLock looks up
    GetStillOpenData(CharacterData.StillGID) (= master_still
    character_base_id) for an entry with still_no == master_still
    number; possession/like/gallery data are never consulted there,
    they only feed the "To Unlock" popup text. Returning only the
    exchange-item stills (163/859) therefore left every intimacy CG
    locked even at Intimacy 100 (2026-12-22 Limrun C line).
    Conditions by master_still shape (859 rows): favorite_id (281)
    = own that unit with like>=100 (unit_id, when set, must also be
    owned); item_id (163) = own the exchange item, or own the
    character (deliberate over-unlock like gallery: 126/163 item_ids
    are not master_items at all and the memory-exchange shop is a
    stub, so those CG would be permanently unreachable otherwise);
    chapter_id (415) = chapter cleared (quest_progress status>=3)."""
    like_by_unit = {}
    like_by_favorite = {}
    owned_still_gids = set()
    for r in DB.execute("SELECT unit_id, like_val FROM player_units WHERE uuid=?", (uuid,)):
        like = safe_int(_col(r, "like_val"))
        like_by_unit[r["unit_id"]] = max(like_by_unit.get(r["unit_id"], 0), like)
        gid = (UNITS.get(r["unit_id"]) or {}).get("still_gid")
        if gid:
            owned_still_gids.add(gid)
        # Forms of one character share master favorite_id (e.g. units
        # 1/2 both favorite 1); intimacy may sit on either form's row.
        fav = (UNITS.get(r["unit_id"]) or {}).get("favorite_id")
        if fav:
            like_by_favorite[fav] = max(like_by_favorite.get(fav, 0), like)
    owned_items = {r["item_id"] for r in DB.execute(
        "SELECT item_id FROM player_items WHERE uuid=? AND qty>0", (uuid,))}
    cleared = {r["chapter_id"] for r in DB.execute(
        "SELECT chapter_id FROM quest_progress WHERE uuid=? AND status>=3", (uuid,))}
    out = []
    for i, s in enumerate(MASTER.get("master_still", [])):
        if s.get("favorite_id"):
            ok = max(like_by_unit.get(s["favorite_id"], -1),
                     like_by_favorite.get(s["favorite_id"], -1)) >= 100
            if s.get("unit_id"):
                ok = ok and s["unit_id"] in like_by_unit
        elif s.get("item_id"):
            ok = (s["item_id"] in owned_items
                  or s["character_base_id"] in owned_still_gids)
            if s.get("unit_id"):
                ok = ok and s["unit_id"] in like_by_unit
        elif s.get("chapter_id"):
            ok = s["chapter_id"] in cleared
        elif s.get("unit_id"):
            ok = s["unit_id"] in like_by_unit
        else:
            ok = False
        if ok:
            out.append({"id": i + 1, "unit_id": s["character_base_id"],
                        "still_no": s["number"]})
    return out


def _friend_unit_obj(uuid, unit_id):
    """ApiResponseFriendUnit for a player's partner/supporter UnitID."""
    row = None
    if safe_int(unit_id):
        row = DB.execute("SELECT * FROM player_units WHERE uuid=? AND unit_id=?",
                         (uuid, safe_int(unit_id))).fetchone()
    if row is None:
        row = DB.execute("SELECT * FROM player_units WHERE uuid=? ORDER BY id LIMIT 1",
                         (uuid,)).fetchone()
    if row is None:
        return {"id": 0, "unit_id": 0, "art_set_id": 0, "like": 0, "like_status": 0,
                "exp": 0, "bonds": 0, "possession": 0, "promotion_num": 0,
                "limit_break_num": 0, "skill_levels": "1,1,1", "set_skill": 0}
    u = unit_obj(row)
    return {"id": u["id"], "unit_id": u["unit_id"], "art_set_id": u["art_set_id"],
            "like": u["like"], "like_status": u["like_status"], "exp": u["exp"],
            "bonds": u["bonds"], "possession": u["possession"],
            "promotion_num": u["promotion_num"],
            "limit_break_num": u["limit_break_num"],
            "skill_levels": u["skill_levels"], "set_skill": 0}


def _friend_equipment_obj(p):
    """ApiResponseFriendEquipment for supporter_equipment_id (row id)."""
    row = None
    eq_id = _col(p, "supporter_equipment_id")
    if safe_int(eq_id):
        row = DB.execute("SELECT * FROM player_equipments WHERE uuid=? AND id=?",
                         (p["uuid"], safe_int(eq_id))).fetchone()
    if row is None:
        row = DB.execute("SELECT * FROM player_equipments WHERE uuid=? ORDER BY id LIMIT 1",
                         (p["uuid"],)).fetchone()
    if row is None:
        return {"id": 0, "master_equipment_id": 0, "group_id": 0, "rarity": 0,
                "limit_break_num": 0, "experience": 0, "level": 0, "skill_level": 0}
    e = equipment_obj(row)
    return {"id": e["id"], "master_equipment_id": e["master_equipment_id"],
            "group_id": e["group_id"], "rarity": e["rarity"],
            "limit_break_num": e["limit_break_num"], "experience": e["experience"],
            "level": e["level"], "skill_level": _col(row, "skill_level", 1)}


def _friend_status(uuid, friend_uuid):
    r = DB.execute("SELECT status FROM friendships WHERE uuid=? AND friend_uuid=?",
                   (uuid, friend_uuid)).fetchone()
    return r["status"] if r else 0


def _friend_player_obj(p):
    """ApiResponseFriendPlayer (DiffableCs field-for-field)."""
    cnt = DB.execute("SELECT COUNT(*) c FROM player_units WHERE uuid=?",
                     (p["uuid"],)).fetchone()["c"]
    return {"uuid": p["uuid"], "name": p["name"] or "", "level": p["level"],
            "partner_id": _col(p, "partner_id"), "supporter_id": _col(p, "supporter_id"),
            "players_comment": _col(p, "players_comment", ""), "unit_count": cnt,
            "last_login": p["last_login"] or "", "created_at": p["created_at"] or "",
            "partner": _friend_unit_obj(p["uuid"], _col(p, "partner_id")),
            "supporter": _friend_unit_obj(p["uuid"], _col(p, "supporter_id")),
            "supporter_equipment": _friend_equipment_obj(p)}


def friend_list_obj(uuid):
    """ApiResponseFriendData[]: union of outgoing/incoming relations.
    status: 1=follow, 2=block (ApiFriendUpdate constants); remove deletes."""
    others = {r["friend_uuid"] for r in DB.execute(
        "SELECT friend_uuid FROM friendships WHERE uuid=?", (uuid,))}
    others |= {r["uuid"] for r in DB.execute(
        "SELECT uuid FROM friendships WHERE friend_uuid=?", (uuid,))}
    out = []
    for other in sorted(others):
        op = DB.execute("SELECT * FROM players WHERE uuid=?", (other,)).fetchone()
        if op is None:
            continue
        out.append({"friend_uuid": other,
                    "status_to_another": _friend_status(uuid, other),
                    "status_from_another": _friend_status(other, uuid),
                    "last_support_time": "1970-01-01 00:00:00",
                    "player": _friend_player_obj(op)})
    return out


def recommended_player_obj(uuid, op):
    """ApiResponseRecommendedPlayerData (friend/find + supporter list)."""
    return {"uuid": op["uuid"], "name": op["name"] or "", "level": op["level"],
            "partner_id": _col(op, "partner_id"), "supporter_id": _col(op, "supporter_id"),
            "supporter_equipment_id": _col(op, "supporter_equipment_id"),
            "last_login": op["last_login"] or "", "created_at": op["created_at"] or "",
            "supporter": _friend_unit_obj(op["uuid"], _col(op, "supporter_id")),
            "supporter_equipment": _friend_equipment_obj(op),
            "partner": _friend_unit_obj(op["uuid"], _col(op, "partner_id")),
            "friend_info": {"friend_uuid": op["uuid"],
                            "status_to_another": _friend_status(uuid, op["uuid"]),
                            "status_from_another": _friend_status(op["uuid"], uuid),
                            "last_support_time": "1970-01-01 00:00:00"}}


def recommended_players_obj(uuid, limit=20):
    rows = DB.execute("SELECT * FROM players WHERE uuid!=? ORDER BY last_login DESC LIMIT ?",
                      (uuid, limit * 2)).fetchall()
    out = []
    for op in rows:
        if _friend_status(uuid, op["uuid"]) == 2:  # blocked by me: never recommend
            continue
        out.append(recommended_player_obj(uuid, op))
        if len(out) >= limit:
            break
    return out


def grant_typed(uuid, item_type, item_id, amount):
    """Grant by master item_type (piece-shop/exchange rows).
    1=item (3=doller, 1/2=dvs, ether items also credit piece coins),
    2=unit, 3=equipment, 4/5/6=piece coin of that rarity.
    Returns (received, units, equipments, items) in client shapes."""
    received, units, equips, items = [], [], [], []
    amount = safe_int(amount)
    if amount <= 0:
        return received, units, equips, items
    if item_type in (4, 5, 6):
        add_piece_coin(uuid, item_type, amount)
        DB.commit()
        received.append({"item_id": ETHER_ITEM_BY_RARITY[item_type], "qty": amount})
    elif item_type == 2 and item_id in UNITS:
        grant(uuid, "unit", item_id, amount)
        row = DB.execute("SELECT * FROM player_units WHERE uuid=? AND unit_id=?", (uuid, item_id)).fetchone()
        if row:
            units.append(unit_obj(row))
        received.append({"item_id": item_id, "qty": amount})
    elif item_type == 3 and item_id in EQUIPS:
        grant(uuid, "equipment", item_id, amount)
        for row in DB.execute("SELECT * FROM player_equipments WHERE uuid=? AND master_equipment_id=? ORDER BY id DESC LIMIT ?",
                              (uuid, item_id, amount)):
            equips.append(equipment_obj(row))
        received.append({"item_id": item_id, "qty": amount})
    elif item_type == 1:
        if item_id == 3:
            grant(uuid, "doller", 3, amount)
        elif item_id in (1, 2):
            grant(uuid, "dvs", 1, amount)
        elif item_id in ETHER_RARITY_BY_ITEM:
            add_piece_coin(uuid, ETHER_RARITY_BY_ITEM[item_id], amount)
            DB.commit()
        elif item_id in ITEMS:
            grant(uuid, "item", item_id, amount)
        elif item_id in UNITS:
            return grant_typed(uuid, 2, item_id, amount)
        elif item_id in EQUIPS:
            return grant_typed(uuid, 3, item_id, amount)
        else:
            return received, units, equips, items
        received.append({"item_id": item_id, "qty": amount})
        items.append({"id": 0, "item_id": item_id, "expiring": "", "qty": amount})
    return received, units, equips, items


def item_balance(uuid, item_id):
    if item_id == 3:
        r = DB.execute("SELECT doller FROM players WHERE uuid=?", (uuid,)).fetchone()
        return r["doller"] if r else 0
    if item_id in (1, 2):
        r = DB.execute("SELECT dvs FROM players WHERE uuid=?", (uuid,)).fetchone()
        return r["dvs"] if r else 0
    if item_id in ETHER_RARITY_BY_ITEM:
        return piece_coin_balance(uuid, ETHER_RARITY_BY_ITEM[item_id])
    r = DB.execute("SELECT qty FROM player_items WHERE uuid=? AND item_id=?", (uuid, item_id)).fetchone()
    return r["qty"] if r else 0


def spend_item(uuid, item_id, qty):
    """Deduct qty of item_id if affordable; returns True on success."""
    qty = safe_int(qty)
    if qty <= 0:
        return True
    if item_balance(uuid, item_id) < qty:
        return False
    if item_id == 3:
        DB.execute("UPDATE players SET doller=doller-? WHERE uuid=?", (qty, uuid))
    elif item_id in (1, 2):
        DB.execute("UPDATE players SET dvs=dvs-? WHERE uuid=?", (qty, uuid))
    elif item_id in ETHER_RARITY_BY_ITEM:
        add_piece_coin(uuid, ETHER_RARITY_BY_ITEM[item_id], -qty)
    else:
        DB.execute("UPDATE player_items SET qty=qty-? WHERE uuid=? AND item_id=?", (qty, uuid, item_id))
    DB.commit()
    return True


def pay_costs(uuid, costs):
    """Atomically pay [(item_id, qty), ...]: verify every balance first
    (duplicates aggregated), then spend. Returns the post-payment
    ApiResponseItemData balances for the paid items, or None if any
    cost is unaffordable (nothing spent)."""
    agg = {}
    for iid, qty in costs:
        iid, qty = safe_int(iid), safe_int(qty)
        if iid > 0 and qty > 0:
            agg[iid] = agg.get(iid, 0) + qty
    for iid, qty in agg.items():
        if item_balance(uuid, iid) < qty:
            return None
    for iid, qty in agg.items():
        spend_item(uuid, iid, qty)
    return [{"id": 0, "item_id": iid, "expiring": "", "qty": item_balance(uuid, iid)}
            for iid in agg]


STAMINA_MAX = 100
STAMINA_RECOVER_MS = 360000  # client updateStamina: +1 per 360000ms


def effective_stamina(p):
    """Stamina including time recovery. players.stamina is the value at
    stamina_ts (epoch ms); below the 100 cap it regains 1 per 6 minutes.
    Over-cap values (GM/starter 120+) never decay. player_obj sends the
    effective value with recovery_time=now (official capture shape), so
    the client display ticks from the right base."""
    base = safe_int(p["stamina"])
    ts = _col(p, "stamina_ts")
    if base >= STAMINA_MAX or not ts:
        return base
    gained = max(0, int(time.time() * 1000) - safe_int(ts)) // STAMINA_RECOVER_MS
    return min(STAMINA_MAX, base + gained)


def spend_stamina(uuid, cost):
    """Materialize recovery, then deduct cost. Private server: never
    block a stage on stamina -- refill to the 120 baseline first when
    short (existing quest/start policy), then deduct for real so the
    top bar moves. Returns the new stamina."""
    cost = safe_int(cost)
    p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
    cur = effective_stamina(p) if p else 0
    if cost > 0 and cur < cost:
        cur = 120
    cur = max(0, cur - cost)
    DB.execute("UPDATE players SET stamina=?, stamina_ts=? WHERE uuid=?",
               (cur, int(time.time() * 1000), uuid))
    DB.commit()
    return cur


def pay_gacha_cost(uuid, body, count):
    """Deduct scout cost per official detail (stone 4/draw, ticket
    20010 x1/draw). cost_type is "STONE"/"TICKET" (ApiExecuteGacha2);
    absent cost_type defaults to STONE. Returns False if unaffordable
    (nothing spent) so the caller can 400 instead of free-drawing."""
    if str(body.get("cost_type") or "STONE").upper().startswith("TICKET"):
        return spend_item(uuid, 20010, count)
    return spend_item(uuid, 1, 4 * count)


def login_bonus_sheets(uuid, stamp, bonus_id=2):
    """ApiResponseLoginSheets[] for master_login_bonuses id=2 (the only
    sheet in master: 30 squares, rewards_pack_id=2). Shape per official
    join capture 2026-12-22."""
    packs = sorted((r for r in MASTER.get("master_login_rewards_packs", [])
                    if r.get("pack_id") == 2), key=lambda r: r.get("square") or 0)
    sheet = [{"id": 0, "master_login_bonus_id": bonus_id,
              "stamp_square_num": r.get("square") or 0,
              "rewards_pack_rec_id": r["id"],
              "acquired": 1 if (r.get("square") or 0) <= stamp else 0,
              "acquired_count": 1 if (r.get("square") or 0) <= stamp else 0,
              "updated_at": now().replace(" ", "T") + ".000000Z"}
             for r in packs]
    return [{"master_login_bonus_id": bonus_id, "login_sheet": sheet}]


def claim_login_bonus(uuid):
    """Grant today's login-bonus square once per JST calendar day.
    Returns (doller, dvs, items, acquired_sheets, sheets). After square
    30 the sheet repeats from square 1 (master repeat_count=0, type=0
    permanent sheet; private-server assumption)."""
    today = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d")
    row = DB.execute("SELECT * FROM login_bonus_state WHERE uuid=? AND bonus_id=2",
                     (uuid,)).fetchone()
    stamp = row["stamp"] if row else 0
    if row and row["last_date"] == today:
        return 0, 0, [], [], login_bonus_sheets(uuid, stamp)
    stamp = stamp % 30 + 1
    pack = next((r for r in MASTER.get("master_login_rewards_packs", [])
                 if r.get("pack_id") == 2 and r.get("square") == stamp), None)
    doller = dvs = 0
    items = []
    if pack:
        for k in range(1, 6):
            iid, qty = safe_int(pack.get(f"item_id_{k}")), safe_int(pack.get(f"qty_{k}"))
            if iid <= 0 or qty <= 0:
                continue
            if iid == 3:
                doller += qty
                grant(uuid, "doller", 3, qty)
            elif iid in (1, 2):
                dvs += qty
                grant(uuid, "dvs", 1, qty)
            else:
                grant(uuid, "item", iid, qty)
            items.append({"id": 0, "item_id": iid, "expiring": None, "qty": qty})
    DB.execute("INSERT INTO login_bonus_state(uuid,bonus_id,stamp,last_date) VALUES(?,2,?,?) "
               "ON CONFLICT(uuid,bonus_id) DO UPDATE SET stamp=excluded.stamp, "
               "last_date=excluded.last_date", (uuid, stamp, today))
    DB.commit()
    sheets = login_bonus_sheets(uuid, stamp)
    acquired = [{"master_login_bonus_id": 2,
                 "login_sheet": [s for s in sheets[0]["login_sheet"]
                                 if s["stamp_square_num"] == stamp]}]
    return doller, dvs, items, acquired, sheets


def _row_costs(row, id_key, num_key):
    """[(item_id, qty)] from a master row's numbered cost columns
    (k=1..6); id_key/num_key are format strings with one {} slot."""
    out = []
    for k in range(1, 7):
        iid = safe_int((row or {}).get(id_key.format(k)))
        qty = safe_int((row or {}).get(num_key.format(k)))
        if iid > 0 and qty > 0:
            out.append((iid, qty))
    return out


def _unit_row(uuid, cid):
    """Resolve a unit cid (player_units row id, falling back to unit_id)."""
    cid = safe_int(cid)
    row = DB.execute("SELECT * FROM player_units WHERE uuid=? AND id=?", (uuid, cid)).fetchone()
    if row is None:
        row = DB.execute("SELECT * FROM player_units WHERE uuid=? AND unit_id=?", (uuid, cid)).fetchone()
    return row


def _equip_row(uuid, cid):
    """Resolve an equipment cid (player_equipments row id, falling back
    to master_equipment_id)."""
    cid = safe_int(cid)
    row = DB.execute("SELECT * FROM player_equipments WHERE uuid=? AND id=?", (uuid, cid)).fetchone()
    if row is None:
        row = DB.execute("SELECT * FROM player_equipments WHERE uuid=? AND master_equipment_id=? ORDER BY id",
                         (uuid, cid)).fetchone()
    return row


def draw_units(count, housing_id=None):
    entry = GACHA_UP.get(housing_id) if housing_id else None
    if entry and entry.get("kind") == "world":
        pool, w = _weighted_pool(entry, UNITS)
        if pool:
            got = random.choices(pool, weights=w, k=count)
            if count >= 10 and not any(u["rarity"] >= 5 for u in got):
                hi = [(u, ww) for u, ww in zip(pool, w) if u["rarity"] >= 5]
                if hi:
                    got[-1] = random.choices([u for u, _ in hi], weights=[ww for _, ww in hi], k=1)[0]
            return got
    pool = list(UNITS.values())
    weights = {7: 1, 6: 3, 5: 10, 4: 20, 3: 25, 2: 22, 1: 19, 0: 5}
    w = [weights.get(u["rarity"], 5) for u in pool]
    got = random.choices(pool, weights=w, k=count)
    if count >= 10 and not any(u["rarity"] >= 5 for u in got):
        hi = [u for u in pool if u["rarity"] >= 5]
        got[-1] = random.choice(hi)
    return got


def draw_equips(count, housing_id=None):
    entry = GACHA_UP.get(housing_id) if housing_id else None
    if entry and entry.get("kind") == "equipment":
        pool, w = _weighted_pool(entry, EQUIPS)
        if pool:
            return random.choices(pool, weights=w, k=count)
    pool = list(EQUIPS.values())
    weights = {6: 4, 5: 16, 4: 30, 3: 50}
    w = [weights.get(e["rarity"], 10) for e in pool]
    return random.choices(pool, weights=w, k=count)


def quest_obj(r):
    # ApiResponseQuestData.supporter_player_uuid is int.
    return {"id": 0, "chapter_id": r["chapter_id"], "status": r["status"],
            "supporter_player_uuid": "", "supporter_unit_id": 0, "unit_list": "", "s4_challenge": 0}


def battle_quest_obj(r):
    # ApiResponseBattleStartData/BattleEndData.supporter_player_uuid is string.
    return {"id": 0, "chapter_id": r["chapter_id"], "status": r["status"],
            "supporter_player_uuid": "", "supporter_unit_id": 0, "unit_list": ""}


def equipment_obj(r):
    """ApiResponseEquipmentData: master stat block merged with player row."""
    m = EQUIPS.get(r["master_equipment_id"]) or {}
    total_exp = max(0, safe_int(_col(r, "exp", 0)))
    level = equipment_level(m, safe_int(r["limit_break_num"]), total_exp)
    return {"id": r["id"], "master_equipment_id": r["master_equipment_id"],
            "group_id": m.get("group_id", 0), "rarity": m.get("rarity", 0),
            "limit_break_num": r["limit_break_num"], "experience": total_exp, "level": level,
            "favorite": r["favorite"], "base_unlock_level": m.get("hp_unlock_level", 0),
            "add_hp_fixed": m.get("add_hp_fixed", 0), "add_hp_ratio": m.get("add_hp_ratio", 0),
            "attack_fixed": m.get("attack_fixed", 0), "attack_ratio": m.get("attack_ratio", 0),
            "attack_unlock_level": m.get("attack_unlock_level", 0),
            "defense_fixed": m.get("defense_fixed", 0), "defense_ratio": m.get("defense_ratio", 0),
            "defense_unlock_level": m.get("defense_unlock_level", 0),
            "speed_fixed": m.get("speed_fixed", 0), "speed_ratio": m.get("speed_ratio", 0),
            "speed_unlock_level": m.get("speed_unlock_level", 0),
            "regist_magic": m.get("resist_magic", 0), "regist_unlock_level": m.get("resist_unlock_level", 0),
            "block_count": m.get("block_count", 0), "block_unlock_level": m.get("block_unlock_level", 0),
            "cost": m.get("cost", 0), "cost_unlock_level": m.get("cost_unlock_level", 0),
            "sp_ratio": m.get("sp_ratio", 0), "start_sp": m.get("start_sp", 0), "add_sp": m.get("add_sp", 0),
            "attack_range": m.get("attack_range_l", 0), "status_flag": 0,
            "status_unlock_level": m.get("status_unlock_level", 0),
            "status_attack1": m.get("status_attack1", 0), "param1": m.get("param1", 0),
            "status_attack1_unlock_level": 0, "attack2": m.get("status_attack2", 0),
            "param2": m.get("param2", 0), "status_attack2_unlock_level": 0,
            "status_attack3": m.get("status_attack3", 0), "param3": m.get("param3", 0),
            "status_attack3_unlock_level": 0, "status_attack_ratio": m.get("status_attack_ratio", 0),
            "max_status_attack_count": m.get("max_status_attack_count", 0),
            "master_equipment_skill_id": m.get("master_equipment_skill_id", 0),
            "skill_level": _col(r, "skill_level", 1) or 1, "deleted": 0, "created_at": ""}


def equipment_level(m, limit_break, total_exp):
    """Derive the equipment level from cumulative EXP and its rarity table."""
    rows = EQUIP_EXPS.get((safe_int(m.get("rarity")), safe_int(limit_break))) or []
    level = 1
    for candidate, threshold in rows:
        if total_exp >= threshold:
            level = candidate
        else:
            break
    max_level = safe_int(m.get("max_equipment_level")) or (rows[-1][0] if rows else 1)
    return max(1, min(level, max_level))


STARTER_UNIT_IDS = [i for i in (1, 2, 3, 4, 5) if i in UNITS]


def ensure_starter_units(uuid):
    """New players need a roster or home/party screens have nothing to show."""
    n = DB.execute("SELECT COUNT(*) c FROM player_units WHERE uuid=?", (uuid,)).fetchone()["c"]
    if n == 0:
        for uid in STARTER_UNIT_IDS:
            grant(uuid, "unit", uid, 1)


def ensure_player_defaults(uuid):
    """Idempotently fill new-player defaults the client flow depends on:
    non-empty hero_name, partner/supporter pointing at the first starter
    UnitID, and a default party number=1 whose unit_list is the starter
    UnitIDs as CSV. unit_list/partner_id/supporter_id are UnitIDs
    (master unit_id), NOT player_units row ids: the client feeds the
    CSV to IntArrayToUnitIDs and looks characters up by UnitID
    (UIParty dies on a miss -> black party screen). Existing player
    choices are never overwritten; only empty/zero fields are filled."""
    ensure_starter_units(uuid)
    # Private-server starter ether so the piece shop is usable from a new
    # account; only seeded once (no existing coin rows).
    if not DB.execute("SELECT 1 FROM player_piece_coins WHERE uuid=?", (uuid,)).fetchone():
        for rarity in (4, 5, 6):
            add_piece_coin(uuid, rarity, 100)
    starter_rows = [r["unit_id"] for r in DB.execute(
        "SELECT unit_id FROM player_units WHERE uuid=? AND unit_id IN (%s) ORDER BY unit_id"
        % ",".join("?" * len(STARTER_UNIT_IDS)), (uuid, *STARTER_UNIT_IDS))] \
        if STARTER_UNIT_IDS else []
    if not starter_rows:
        # Older accounts may own units (gacha/GM) without ever receiving
        # starters; fall back to their first owned units so partner/party
        # defaults still land somewhere valid.
        starter_rows = [r["unit_id"] for r in DB.execute(
            "SELECT unit_id FROM player_units WHERE uuid=? ORDER BY id LIMIT 5", (uuid,))]
    p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
    if p is None:
        return
    sets, vals = [], []
    if not (p["hero_name"] or ""):
        sets.append("hero_name=?")
        vals.append(p["name"] or "可爱的你")
    if starter_rows:
        if not _col(p, "partner_id"):
            sets.append("partner_id=?")
            vals.append(starter_rows[0])
        if not _col(p, "partner_rank"):
            sets.append("partner_rank=?")
            vals.append(1)
        if not _col(p, "supporter_id"):
            sets.append("supporter_id=?")
            vals.append(starter_rows[0])
    if sets:
        DB.execute(f"UPDATE players SET {','.join(sets)} WHERE uuid=?", (*vals, uuid))
    if starter_rows:
        unit_csv = ",".join(str(i) for i in starter_rows)
        row = DB.execute("SELECT * FROM parties WHERE uuid=? AND number=1", (uuid,)).fetchone()
        if row is None:
            DB.execute("INSERT INTO parties(uuid,number,name,unit_list,equipment_list) "
                       "VALUES(?,1,'',?,'')", (uuid, unit_csv))
        elif not (row["unit_list"] or ""):
            DB.execute("UPDATE parties SET unit_list=? WHERE uuid=? AND number=1",
                       (unit_csv, uuid))
        # Parties 2-4 must also carry a unit in storage (official DB
        # shape: unit_list "1" on a new account), not just in the
        # party_rows() response mask: the client seeds its edit list
        # once and blocks sortie while any of the four is empty.
        for n in (2, 3, 4):
            row = DB.execute("SELECT * FROM parties WHERE uuid=? AND number=?",
                             (uuid, n)).fetchone()
            if row is None:
                DB.execute("INSERT INTO parties(uuid,number,name,unit_list,equipment_list) "
                           "VALUES(?,?,?,?,'')", (uuid, n, f"party{n}", str(starter_rows[0])))
            elif not [v for v in str(row["unit_list"] or "").split(",")
                      if v.strip() not in ("", "0")]:
                DB.execute("UPDATE parties SET unit_list=? WHERE uuid=? AND number=?",
                           (str(starter_rows[0]), uuid, n))
    DB.commit()


def party_fallback_unit(uuid):
    """UnitID used to fill an otherwise-empty party: partner if owned,
    else the first owned unit, else 1 (official new-account shape)."""
    owned = [r["unit_id"] for r in DB.execute(
        "SELECT unit_id FROM player_units WHERE uuid=? ORDER BY id", (uuid,))]
    prow = DB.execute("SELECT partner_id FROM players WHERE uuid=?", (uuid,)).fetchone()
    partner = safe_int(prow["partner_id"]) if prow else 0
    if partner in owned:
        return str(partner)
    return str(owned[0]) if owned else "1"


def party_rows(uuid):
    """ApiResponsePartyData[4], official shape (capture 2026-12-22):
    every row name=partyN, unit_list = owned UnitIDs CSV (no zero
    padding), equipment_list "" when none. Officially all four parties
    carry a unit ("1" on a new account): the client checks ALL four
    edit parties before sortie (UserDataManager.CheckShowEmptyParty-
    Dialog -> IsEmptyParty(1..4) over KeepPartyData.EditUnitPartyList,
    seeded from these rows), so any empty slot pops "You have a party
    with no units." and blocks sortie/return. Empty or unowned-only
    parties therefore carry the fallback owned unit; returning fewer
    than 4 rows black-screens UIParty (missing-slot NRE), so always 4."""
    owned = {r["unit_id"] for r in DB.execute(
        "SELECT unit_id FROM player_units WHERE uuid=?", (uuid,))}
    fallback = party_fallback_unit(uuid)
    by_num = {}
    for r in DB.execute("SELECT * FROM parties WHERE uuid=? ORDER BY number", (uuid,)):
        units = [v.strip() for v in str(r["unit_list"] or "").split(",")
                 if v.strip() not in ("", "0") and safe_int(v.strip()) in owned]
        equips = [v.strip() for v in str(r["equipment_list"] or "").split(",") if v.strip() not in ("", "0")]
        by_num[r["number"]] = {"name": r["name"] or f"party{r['number']}", "number": r["number"],
                               "unit_list": ",".join(units) or fallback,
                               "equipment_list": ",".join(equips)}
    return [by_num.get(n, {"name": f"party{n}", "number": n,
                            "unit_list": fallback, "equipment_list": ""})
            for n in (1, 2, 3, 4)]


def grant_reward_id(uuid, reward_id):
    """Grant a master reward_id; returns ApiResponseRewardData list. -1/unknown = none."""
    out = []
    if not reward_id or reward_id < 0:
        return out
    for r in REWARDS.get(reward_id, []):
        item_id, qty = r["item_id"], r["item_qty"]
        if item_id in (1, 2):
            grant(uuid, "dvs", 1, qty)
        elif item_id == 3:
            grant(uuid, "doller", 3, qty)
        elif item_id in UNITS:
            grant(uuid, "unit", item_id, qty)
        elif item_id in EQUIPS:
            grant(uuid, "equipment", item_id, qty)
        else:
            grant(uuid, "item", item_id, qty)
        out.append({"item_id": item_id, "qty": qty})
    return out


def master_with_announcements(host):
    try:
        rows=DB.execute("SELECT * FROM announcements WHERE valid=1 ORDER BY id DESC").fetchall()
    except Exception:
        rows=[]
    if not rows: return MASTER
    base=f"http://{host}" if host else "http://213.111.160.71:2088"
    anns=[]
    for r in rows:
        url=f"{base}/announce/{r['id']}"
        anns.append({"id":100000+r["id"],"update_date":r["created_at"],"tab":r["tab"],"priority":r["priority"],
          "valid_period_start":r["created_at"],"valid_period_end":"2099-12-31 14:59:59",
          "title_ja":r["title"],"title_en":r["title"],"title_zh":r["title"],
          "url_ja":url,"url_en":url,"url_zh":url})
    m=dict(MASTER); m["master_announcements"]=anns+list(MASTER.get("master_announcements",[]))
    return m


_RATE={}
# --- Lightweight open-source auth: PocketBase (single binary, SQLite) ---
# + TryCap/capd PoW captcha. Config in data/auth_config.json (600, not in
# git): {pb_url,pb_admin_email,pb_admin_password,cap_url,cap_site_key,
# cap_secret}. Absent config => local-only (contract tests / fallback).
# Game client /api/login shape unchanged; legacy sha256 accounts lazily
# migrate to PocketBase on first successful login.
_AUTH_CFG=None
_PB_TOKEN={"v":"","exp":0}
def auth_cfg():
    global _AUTH_CFG
    if _AUTH_CFG is None:
        try: _AUTH_CFG=json.load(open(os.path.join(DATA,"auth_config.json")))
        except Exception: _AUTH_CFG={}
    return _AUTH_CFG
def _http_json(url, body=None, headers=None, timeout=8):
    import urllib.request as _u
    req=_u.Request(url, data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type":"application/json",**(headers or {})},
        method="POST" if body is not None else "GET")
    try:
        with _u.urlopen(req,timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except Exception as e:
        try: return e.code, json.loads(e.read() or b"{}")
        except Exception: return 0, {}
def _pb_super_token(cfg):
    if _PB_TOKEN["v"] and _PB_TOKEN["exp"]>time.time(): return _PB_TOKEN["v"]
    code,d=_http_json(cfg["pb_url"]+"/api/collections/_superusers/auth-with-password",
        {"identity":cfg["pb_admin_email"],"password":cfg["pb_admin_password"]})
    if code==200 and d.get("token"):
        _PB_TOKEN["v"]=d["token"]; _PB_TOKEN["exp"]=time.time()+3600; return d["token"]
    return ""
def pb_auth(email,pw):
    cfg=auth_cfg()
    if not cfg.get("pb_url"): return None
    code,d=_http_json(cfg["pb_url"]+"/api/collections/users/auth-with-password",
        {"identity":email,"password":pw})
    return code==200
def pb_create(email,pw):
    cfg=auth_cfg()
    if not cfg.get("pb_url"): return True
    tok=_pb_super_token(cfg)
    if not tok: return False
    code,d=_http_json(cfg["pb_url"]+"/api/collections/users/records",
        {"email":email,"password":pw,"passwordConfirm":pw},
        {"Authorization":tok})
    return code in (200,201) or "already exists" in json.dumps(d) or code==400 and "email" in json.dumps(d)
def cap_verify(token):
    cfg=auth_cfg()
    if not cfg.get("cap_url"): return True
    if not token: return False
    code,d=_http_json(f"{cfg['cap_url']}/{cfg['cap_site_key']}/siteverify",
        {"secret":cfg["cap_secret"],"response":token,"action":"register"})
    return code==200 and d.get("success") is True
def rate_ok(key, limit, window):
    import time as _t
    nowt=_t.time(); lst=[t for t in _RATE.get(key,[]) if nowt-t<window]
    if len(lst)>=limit: _RATE[key]=lst; return False
    lst.append(nowt); _RATE[key]=lst; return True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        try:
            path = re.sub(r"([?&]token=)[^&]*", r"\1<redacted>", self.path)
            line = f"{now()} {self.client_address[0]} {self.command} {path} UA={self.headers.get('User-Agent','')[:60]}\n"
            log_path = os.path.join(DATA, "access.log")
            with LOG_LOCK:
                try:
                    if os.path.getsize(log_path) > 10 * 1024 * 1024:
                        for i in (2, 1):
                            src = f"{log_path}.{i}"
                            if os.path.exists(src):
                                os.replace(src, f"{log_path}.{i + 1}")
                        os.replace(log_path, log_path + ".1")
                except OSError:
                    pass
                with open(log_path, "a") as f:
                    f.write(line)
        except Exception:
            pass

    protocol_version = "HTTP/1.1"
    timeout = 120

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        if len(body) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body, compresslevel=6)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body_json(self):
        n = safe_int(self.headers.get("Content-Length"), 0)
        if n <= 0:
            return {}
        if n > 5 * 1024 * 1024:
            # Drain and reject oversized bodies (game/GM payloads are small).
            remaining = n
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 1 << 20))
                if not chunk:
                    break
                remaining -= len(chunk)
            return {"__too_large__": True}
        try:
            raw = self.rfile.read(n) or b"{}"
            self._raw_body = raw
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def resp(self, ret, player=None, code=200, err=None, ret_raw=False):
        # ret is a JSON OBJECT on the wire. Every ApiResponse*Base subclass
        # hides ApiResponseBase.ret (string) with a typed ret object
        # (ApiResponsePartyBase.ret: ApiResponseParty{parties}, etc.) and
        # ApiRequest deserializes the whole envelope into that subclass
        # (JsonUtility, JsonConvert only for ApiHome); the official master
        # capture likewise has ret as an object (docs/client-flow-analysis
        # -2026-12-21.md). Sending ret as a JSON string leaves the typed
        # ret null: quest callback NREs on ret.quests (stage status never
        # applied -> tutorial lock), UpdateParties(null) leaves the party
        # dict empty (PartyScene/UIParty black screen), and player values
        # are lost (Lv1/0/0, stamina 0/recovery 0). ret_raw is kept as a
        # no-op for call-site compatibility.
        # player must likewise always be the full player object on any
        # response the client may apply: callbackConnectComplete calls
        # UpdatePlayer(res.player) for every non-master success, so an
        # empty {} player wipes exp/doller/dvs/stamina to defaults.
        if player is None:
            player = get_player_by_token(self.headers.get("API-TOKEN"))
        # NEVER send player:null on a success response. Device evidence
        # v1.3 (2026-12-22): callbackConnectComplete unconditionally
        # reads res.player.token (SetToken) before the launcher/master
        # branches, so item/quest responses with player:null crashed
        # the login chain into Communication Error loops. The earlier
        # Lv1/0/0 was the launcher==api address collision skipping
        # UpdatePlayer entirely, not JsonUtility zeroing; with the
        # addresses split (v1.3) full player objects apply correctly.
        # Quest-flow debug log (request body + ret only; no tokens logged).
        if "/quest" in self.path:
            try:
                with open(os.path.join(DATA, "quest-debug.log"), "a") as f:
                    f.write(f"{now()} {self.command} {self.path} code={code} "
                            f"body={json.dumps(getattr(self, '_req_body', None), ensure_ascii=False)[:2000]} "
                            f"ret={json.dumps(ret, ensure_ascii=False)[:4000]}\n")
            except Exception:
                pass
        self.send_json({"player": player_obj(player) if player else None,
                        "status": err or status_ok(), "ret": ret}, code)

    def gm_auth(self):
        token_file = os.path.join(DATA, "gm_admin_token.txt")
        want = open(token_file).read().strip() if os.path.exists(token_file) else ""
        got = self.headers.get("X-GM-TOKEN") or parse_qs(urlparse(self.path).query).get("token", [""])[0]
        return bool(want) and hmac.compare_digest(got, want)

    def _dispatch(self):
        try:
            self.route()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            # Client went away mid-response (slow mobile link, app
            # backgrounded): a write timeout on a bundle stream is not
            # a server fault, so close quietly instead of logging a
            # traceback and attempting a 500 on a dead socket.
            self.close_connection = True
        except Exception:
            try:
                with open(os.path.join(DATA, "error.log"), "a") as f:
                    f.write(f"{now()} {self.command} {self.path}\n{traceback.format_exc()}\n")
            except Exception:
                pass
            try:
                self.send_json({"status": status_err("E-500", "internal error"), "player": {}, "ret": None}, 500)
            except Exception:
                self.close_connection = True

    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def do_HEAD(self):
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_OPTIONS(self):
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def route(self):
        u = urlparse(self.path)
        path = u.path.rstrip("/") or "/"
        while "//" in path:
            path = path.replace("//", "/")
        q = parse_qs(u.query)
        body = self.body_json() if self.command == "POST" else {}
        self._req_body = body
        if body.get("__too_large__"):
            return self.send_json({"status": status_err("E-413", "body too large"), "player": {}, "ret": None}, 413)
        # Serialize DB-touching API/GM routes; downloads stay parallel.
        if path.startswith(("/api/", "/apiext/", "/master/", "/gm/api/")):
            with DB_LOCK:
                return self.route_api(path, q, body)
        return self.route_api(path, q, body)

    def route_api(self, path, q, body):
        u = urlparse(self.path)

        # ---------- dl.slayyou.cv download domain: redirect to R2 public bucket ----------
        # (bundle paths /cd/... are served by the proxy cache below, not redirected)
        if (self.headers.get("Host") or "").startswith("dl.") and not path.startswith(("/cd/", "/cdn/")):
            loc = "https://pub-38dbe19f8ef54ca9a1c509ed3497afec.r2.dev" + u.path
            if u.query:
                loc += "?" + u.query
            self.send_response(302)
            self.send_header("Location", loc)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        # ---------- on-demand CDN proxy + catalog ----------
        if (path.startswith("/cdn/") or path.startswith("/cd/")) and path.endswith(".bundle"):
            platform = "StandaloneWindows64" if "StandaloneWindows64" in path else "Android"
            return self.serve_bundle(path.rsplit("/", 1)[-1], platform)
        if path in ("/addressable/catalog_2.9.4.hash", "/addressable/catalog_2.9.4.bin"):
            # Serve catalog directly: 302->R2 stalls for some clients
            # (Limrun 2026-12-22 stuck at disclaimer retrying bin).
            fname = path.rsplit("/", 1)[-1]
            ctype = "text/plain" if fname.endswith(".hash") else "application/octet-stream"
            return self.serve_file(os.path.join(DATA, fname), ctype)
        if path == "/addressable/win/catalog_2.9.4.hash":
            return self.serve_file(os.path.join(DATA, "catalog_win_2.9.4.hash"), "text/plain")
        if path == "/addressable/win/catalog_2.9.4.bin":
            return self.serve_file(os.path.join(DATA, "catalog_win_2.9.4.bin"), "application/octet-stream")

        if path.startswith("/announce/"):
            try: aid=int(path.rsplit("/",1)[-1])
            except Exception: aid=0
            r=DB.execute("SELECT * FROM announcements WHERE id=? AND valid=1",(aid,)).fetchone()
            import html as _h
            title=_h.escape(r["title"]) if r else "公告"
            body=_h.escape(r["body"]).replace("\n","<br>") if r else "公告不存在"
            page=f"<!DOCTYPE html><html lang='zh'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>{title}</title><style>body{{font-family:sans-serif;margin:20px;line-height:1.7;background:#111;color:#eee}}h1{{font-size:22px}}</style></head><body><h1>{title}</h1><div>{body}</div></body></html>".encode()
            self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8"); self.send_header("Content-Length",str(len(page))); self.end_headers(); self.wfile.write(page); return
        if path == "/register" and self.command == "GET":
            page=REGISTER_HTML.encode()
            self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8"); self.send_header("Content-Length",str(len(page))); self.end_headers(); self.wfile.write(page); return
        if path.startswith("/cap/"):
            # Proxy Cap widget calls to local capd (public via AE port).
            cfg=auth_cfg()
            if not cfg.get("cap_url"): return self.send_json({"error":"cap not configured"},503)
            import urllib.request as _u, urllib.error as _ue
            sub=path[len("/cap/"):]
            url=f"{cfg['cap_url']}/{cfg['cap_site_key']}/{sub}"
            raw=self._raw_body if hasattr(self,"_raw_body") else b""
            req=_u.Request(url,data=raw if self.command=="POST" else None,
                headers={"Content-Type":self.headers.get("Content-Type","application/json"),
                         "X-Forwarded-For":self.client_address[0]},
                method=self.command)
            try:
                with _u.urlopen(req,timeout=15) as r:
                    data=r.read(); code=r.status; ctype=r.headers.get("Content-Type","application/json")
            except _ue.HTTPError as e:
                data=e.read(); code=e.code; ctype=e.headers.get("Content-Type","application/json") if e.headers else "application/json"
            except Exception:
                return self.send_json({"error":"cap unavailable"},502)
            self.send_response(code); self.send_header("Content-Type",ctype)
            self.send_header("Content-Length",str(len(data))); self.end_headers()
            self.wfile.write(data); return
        if path == "/register" and self.command == "POST":
            import re as _re, time as _t
            email=(body.get("email") or "").strip().lower(); pw=body.get("password") or ""
            ip=self.client_address[0]
            if not _re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$",email) or len(email)>128:
                return self.send_json({"error":"邮箱格式不对"},400)
            if len(pw)<6 or len(pw)>128: return self.send_json({"error":"密码需6-128位"},400)
            if not cap_verify(body.get("cap_token") or ""):
                if not rate_ok(f"capfail:{ip}",10,600):
                    return self.send_json({"error":"验证失败次数过多，10分钟后再试"},429)
                return self.send_json({"error":"人机验证未通过，刷新重试"},400)
            if not rate_ok(f"reg:{ip}",5,3600):
                return self.send_json({"error":"注册太频繁，稍后再试"},429)
            if DB.execute("SELECT 1 FROM accounts WHERE email=? COLLATE NOCASE",(email,)).fetchone():
                return self.send_json({"error":"邮箱已注册，直接登录游戏"},400)
            if not pb_create(email,pw):
                return self.send_json({"error":"注册服务暂不可用，稍后再试"},502)
            DB.execute("INSERT INTO accounts VALUES(?,?,?)",(email,hashlib.sha256(pw.encode()).hexdigest(),secrets.token_hex(16)))
            DB.commit(); return self.send_json({"ok":True})
        # ---------- GM ----------
        if path == "/gm":
            return self.send_gm_page()
        if path.startswith("/gm/api/"):
            if not self.gm_auth():
                return self.send_json({"error": "unauthorized"}, 401)
            return self.gm_api(path, q, body)

        # ---------- game API ----------
        if path == "/download/addressable/index.html":
            # ApiHeartBeat: client pings this; answer 200 so it sees us alive.
            data = b"<!DOCTYPE html><html><body>ok</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path.startswith("/payment/") or path == "/ott" or path.startswith("/web/"):
            # Payment stubs (private server: no real charging, shape only).
            return self.resp({"next_url": "", "product_id": "", "amount": "0",
                              "status": "stub", "error": ""})
        if path == "/api/applist":
            # Official shape (habxbit.com/api/applist): bare object, no status/ret wrapper.
            return self.send_json({
                "launcher_version": "1.0.2.0", "launcher_request_uninstall": 0, "maintenance": 0,
                "apps": [{"id": "1", "name": "アナザーエイドスR", "version": APP_VERSION,
                          "identifier": "com.fancx.anadosr", "is_show": 1, "maintenance": 0,
                          "download_url": "https://pub-38dbe19f8ef54ca9a1c509ed3497afec.r2.dev/anothereidos/client/AnotherEidos-private-test.apk",
                          "created_at": None, "updated_at": "2026-12-21T00:00:00.000000Z",
                          "request_uninstall": 0}]})
        if path == "/api/login":
            email = (body.get("email") or "").strip().lower()
            pw = body.get("password") or ""
            if not email or not pw:
                return self.send_json({"status": status_err(), "player": {}, "ret": None, "token": "", "error": "missing"}, 400)
            import re as _re
            if not _re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email) or len(email)>128:
                return self.send_json({"status": status_err(), "player": {}, "ret": None, "token": "", "error": "bad email"}, 400)
            ip=self.client_address[0]
            row = DB.execute("SELECT * FROM accounts WHERE email=? COLLATE NOCASE", (email,)).fetchone()
            h = hashlib.sha256(pw.encode()).hexdigest()
            if pb_auth(email,pw):
                if row is None:
                    DB.execute("INSERT INTO accounts VALUES(?,?,?)",(email,h,secrets.token_hex(16))); DB.commit()
                    row = DB.execute("SELECT * FROM accounts WHERE email=? COLLATE NOCASE", (email,)).fetchone()
            elif row is not None and row["pass_hash"] == h:
                pb_create(email,pw)  # lazy-migrate legacy account to PocketBase
            elif row is None:
                if not rate_ok(f"fail:{ip}:{email}",10,600):
                    return self.send_json({"status": status_err(), "player": {}, "ret": None, "token": "", "error": "too many attempts"}, 429)
                return self.send_json({"status": status_err(), "player": {}, "ret": None, "token": "", "error": "未注册，请先打开网页注册 /register (not registered)"}, 400)
            elif row["pass_hash"] != h:
                if not rate_ok(f"fail:{ip}:{email}",10,600):
                    return self.send_json({"status": status_err(), "player": {}, "ret": None, "token": "", "error": "too many attempts"}, 429)
                return self.send_json({"status": status_err(), "player": {}, "ret": None, "token": "", "error": "bad password"}, 400)
            # Rotate habbit_token on each login (old token stops working).
            tok = secrets.token_hex(16)
            DB.execute("UPDATE accounts SET habbit_token=? WHERE email=?", (tok, email))
            DB.commit()
            return self.send_json({"status": status_ok(), "player": {}, "ret": None, "token": tok, "error": ""})

        if path == "/api/player/create":
            # ApiCreate {name, habbit_token} -> ApiResponseCreate{units,parties}
            acc = DB.execute("SELECT * FROM accounts WHERE habbit_token=?", (body.get("habbit_token") or "",)).fetchone()
            if not acc:
                return self.resp(None, code=400, err=status_err())
            p = DB.execute("SELECT * FROM players WHERE email=?", (acc["email"],)).fetchone()
            if p is None:
                p = self._create_player(acc["email"], (body.get("name") or "可爱的你")[:32])
            elif body.get("name"):
                nm = str(body["name"])[:32]
                DB.execute("UPDATE players SET name=?, hero_name=? WHERE uuid=?", (nm, nm, p["uuid"]))
                DB.commit()
            ensure_player_defaults(p["uuid"])
            p = DB.execute("SELECT * FROM players WHERE uuid=?", (p["uuid"],)).fetchone()
            units = [unit_obj(r) for r in DB.execute("SELECT * FROM player_units WHERE uuid=?", (p["uuid"],))]
            # CreatePlayer callback feeds ret.parties to UpdateParties;
            # it must already contain all 4 slots (see party_rows).
            return self.resp({"units": units, "parties": party_rows(p["uuid"])}, p)

        if path == "/apiext/check_exist_user":
            # Client SetUUID comes only from this response (ConnectUserCheck),
            # so a brand-new account must already get a uuid here; returning
            # "" leaves the client calling /api/player//... forever. Allocate
            # the player shell now (create later just sets the name).
            acc = DB.execute("SELECT * FROM accounts WHERE habbit_token=?",
                             (body.get("habbit_token") or "",)).fetchone()
            if not acc:
                return self.resp({"uuid": ""})
            p = DB.execute("SELECT * FROM players WHERE email=?", (acc["email"],)).fetchone()
            if p is None:
                p = self._create_player(acc["email"], "可爱的你")
                ensure_player_defaults(p["uuid"])
                p = DB.execute("SELECT * FROM players WHERE uuid=?", (p["uuid"],)).fetchone()
            # Full player object, not {}: callbackConnectComplete applies
            # UpdatePlayer(res.player) on this success too, and {} would
            # wipe exp/doller/dvs/stamina to defaults.
            return self.resp({"uuid": p["uuid"]}, p)

        if path == "/api/join":
            acc = DB.execute("SELECT * FROM accounts WHERE habbit_token=?", (body.get("habbit_token") or "",)).fetchone()
            if not acc:
                return self.resp(None, code=400, err=status_err())
            p = DB.execute("SELECT * FROM players WHERE email=?", (acc["email"],)).fetchone()
            if p is None:
                p = self._create_player(acc["email"], "可爱的你")
            ensure_player_defaults(p["uuid"])
            # Keep existing token: rotating on every join kicks other
            # sessions of the same account (E-401 bad token on writes).
            if not p["token"]:
                DB.execute("UPDATE players SET token=?, last_login=? WHERE uuid=?", (secrets.token_hex(16), now(), p["uuid"]))
                DB.commit()
                p = DB.execute("SELECT * FROM players WHERE uuid=?", (p["uuid"],)).fetchone()
            # Official join lang echoes into player.lang; accept en/ja/zh.
            if body.get("lang") in ("en", "ja", "zh"):
                DB.execute("UPDATE players SET lang=? WHERE uuid=?",
                           (body["lang"], p["uuid"]))
                DB.commit()
            lb_doller, lb_dvs, lb_items, lb_acquired, lb_sheets = claim_login_bonus(p["uuid"])
            p = DB.execute("SELECT * FROM players WHERE uuid=?", (p["uuid"],)).fetchone()
            items = [{"id": 0, "item_id": r["item_id"], "expiring": None, "qty": r["qty"]}
                     for r in DB.execute("SELECT * FROM player_items WHERE uuid=?", (p["uuid"],))]
            ret = {"items": items, "login_bonus_doller": lb_doller, "login_bonus_dvs": lb_dvs,
                   "login_bonus_items": lb_items,
                   "acquired_login_bonus": lb_acquired, "login_sheets": lb_sheets,
                   "subscription_doller": 0, "subscription_dvs": 0,
                   "subscription_items": [], "distribution_doller": 0, "distribution_dvs": 0,
                   "distribution_items": [], "distribution_units": [],
                   "return_stamina_info": []}
            return self.resp(ret, p)

        if path == "/master/bundle":
            p = get_player_by_token(self.headers.get("API-TOKEN"))
            return self.resp(master_with_announcements(self.headers.get("Host") or ""), p, ret_raw=True)

        parts = path.split("/")
        # /api/player/{uuid}/...
        if len(parts) >= 4 and parts[1] == "api" and parts[2] == "player":
            uuid = parts[3]
            p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            if p is None:
                # Tolerate an empty/unknown uuid segment (client built the
                # URL before SetUUID): resolve the player from API-TOKEN and
                # treat the remaining segments as the sub-path.
                p = get_player_by_token(self.headers.get("API-TOKEN"))
                if p is None:
                    return self.resp(None, code=400, err=status_err())
                uuid = p["uuid"]
                sub = "/".join(parts[3:])
                return self.player_api(p, sub, body, q)
            # Auth: client sends API-TOKEN issued at join. Reject mismatches;
            # a missing header is tolerated only for read-only GETs so older
            # clients do not hard-break, writes always require the token.
            tok = self.headers.get("API-TOKEN") or ""
            if tok and not hmac.compare_digest(tok, p["token"] or ""):
                return self.resp(None, code=401, err=status_err("E-401", "bad token"))
            if not tok and self.command != "GET":
                return self.resp(None, code=401, err=status_err("E-401", "missing token"))
            sub = "/".join(parts[4:])
            return self.player_api(p, sub, body, q)

        # Include the token's player if any: an empty {} player applied
        # by the client would wipe displayed exp/currency/stamina.
        _p = get_player_by_token(self.headers.get("API-TOKEN"))
        return self.send_json({"status": status_err("E-404", "not found"),
                               "player": player_obj(_p) if _p else {}, "ret": None}, 404)

    def _create_player(self, email, name):
        for _ in range(10):
            uuid = secrets.token_urlsafe(6)[:8]
            try:
                DB.execute("INSERT INTO players(uuid,email,name,hero_name,doller,dvs,token,created_at,last_login) VALUES(?,?,?,?,?,?,?,?,?)",
                           (uuid, email, name, name, 100000, 10000, secrets.token_hex(16), now(), now()))
                DB.commit()
                return DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            except sqlite3.IntegrityError:
                DB.rollback()
        raise RuntimeError("uuid allocation failed")

    def player_api(self, p, sub, body, q):
        uuid = p["uuid"]
        if sub == "home":
            return self.resp({"give_delayed_items": []}, p)
        if sub == "":
            # ApiPlayer update: {name,hero_name,partner_id,partner_rank,
            # supporter_id,supporter_equipment_id,players_comment,bg_image}
            if self.command == "POST" and body:
                sets, vals = [], []
                for field in ("name", "hero_name", "players_comment"):
                    if isinstance(body.get(field), str) and body[field]:
                        sets.append(f"{field}=?")
                        vals.append(body[field][:64])
                for field in ("partner_id", "partner_rank", "supporter_id",
                              "supporter_equipment_id", "bg_image"):
                    if body.get(field) is not None:
                        sets.append(f"{field}=?")
                        vals.append(safe_int(body[field]))
                if sets:
                    DB.execute(f"UPDATE players SET {','.join(sets)} WHERE uuid=?", (*vals, uuid))
                    DB.commit()
                    p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            return self.resp({}, p)
        if sub == "unit":
            units = [unit_obj(r) for r in DB.execute("SELECT * FROM player_units WHERE uuid=? ORDER BY id", (uuid,))]
            return self.resp({"units": units}, p)
        if sub == "equipment":
            equips = [equipment_obj(r) for r in
                      DB.execute("SELECT * FROM player_equipments WHERE uuid=? ORDER BY id", (uuid,))]
            return self.resp({"equipments": equips}, p)
        if sub == "item":
            items = [{"id": 0, "item_id": r["item_id"], "expiring": "", "qty": r["qty"]}
                     for r in DB.execute("SELECT * FROM player_items WHERE uuid=?", (uuid,))]
            return self.resp({"items": items}, p)
        if sub == "party":
            # ApiParty: GET_ALL returns {parties:[ApiResponsePartyData]};
            # UPDATE posts {parties:[{number,name,unit_list,equipment_list}]}.
            if self.command == "POST" and body.get("parties") is not None:
                # unit_list entries are UnitIDs. Defensively translate
                # any value that is one of this player's row ids (old
                # data written by earlier builds) and drop unknowns,
                # so a bad CSV can never black-screen the party scene.
                row_to_unit = {r["id"]: r["unit_id"] for r in DB.execute(
                    "SELECT id, unit_id FROM player_units WHERE uuid=?", (uuid,))}

                def _fix_csv(csv):
                    out = []
                    for tok in str(csv or "").split(","):
                        tok = tok.strip()
                        if not tok:
                            continue
                        v = safe_int(tok, -1)
                        if v in UNITS:
                            out.append(str(v))
                        elif v in row_to_unit:
                            out.append(str(row_to_unit[v]))
                    return ",".join(out)

                for pt in body.get("parties") or []:
                    DB.execute(
                        "INSERT INTO parties(uuid,number,name,unit_list,equipment_list) VALUES(?,?,?,?,?) "
                        "ON CONFLICT(uuid,number) DO UPDATE SET name=excluded.name, "
                        "unit_list=excluded.unit_list, equipment_list=excluded.equipment_list",
                        (uuid, safe_int(pt.get("number")), pt.get("name") or "",
                         # Never store an empty party: the client blocks
                         # sortie while any edit party is empty, and it
                         # does not re-seed from this response in-session.
                         _fix_csv(pt.get("unit_list")) or party_fallback_unit(uuid),
                         pt.get("equipment_list") or ""))
                DB.commit()
            if self.command != "POST":
                ensure_player_defaults(uuid)
            return self.resp({"parties": party_rows(uuid)}, p)
        if sub == "quest" and self.command != "POST":
            prog = {r["chapter_id"]: r["status"] for r in
                    DB.execute("SELECT * FROM quest_progress WHERE uuid=?", (uuid,))}
            rows = [quest_obj({"chapter_id": cid, "status": st}) for cid, st in prog.items()]
            # Unlocked-but-unplayed stages need a row too. The client only
            # enables chapter buttons at status>=OPEN(2) (UIQuest
            # ShowChapterDetail set_interactable); OPEN_NEW(1) is a local
            # transient for the symbol-open animation, so the server must
            # report OPEN(2) or the stage stays unclickable.
            for cid, ch in CHAPTERS.items():
                if cid in prog:
                    continue
                pre = safe_int(ch.get("clear_open_stage_id"))
                if pre == 0 or prog.get(pre, 0) >= 3:
                    rows.append(quest_obj({"chapter_id": cid, "status": 2}))
            return self.resp({"quests": rows}, p)
        if sub in ("quest", "quest/start", "battle/start"):
            # ApiBattleStart.SendParamater = {data:{chapter_id,party_num,
            # supporter_player_uuid,supporter_unit_id,star4_challenge}}
            data = body.get("data") or body
            if "win_flag" in data:
                return self.battle_end(p, data)
            chapter_id = safe_int(data.get("chapter_id"))
            if chapter_id not in CHAPTERS:
                return self.resp(None, p, code=400, err=status_err())
            cost = safe_int(CHAPTERS[chapter_id].get("stamina"))
            if cost > 0:
                spend_stamina(uuid, cost)
            # Client StageStatus: OPEN=2 once a stage is entered; never
            # downgrade a cleared stage (STAR1..3 = 3..5) on re-entry.
            DB.execute("INSERT INTO quest_progress(uuid,chapter_id,status) VALUES(?,?,2) "
                       "ON CONFLICT(uuid,chapter_id) DO UPDATE SET status=MAX(status,2)",
                       (uuid, chapter_id))
            DB.commit()
            r = DB.execute("SELECT * FROM quest_progress WHERE uuid=? AND chapter_id=?",
                           (uuid, chapter_id)).fetchone()
            p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            q = battle_quest_obj(r)
            # Echo the requested supporter and the party's unit list
            # (client does not read these today, but official-shaped
            # responses keep other client builds safe).
            q["supporter_player_uuid"] = str(data.get("supporter_player_uuid") or "")
            q["supporter_unit_id"] = safe_int(data.get("supporter_unit_id"))
            party_row = DB.execute("SELECT unit_list FROM parties WHERE uuid=? AND number=?",
                                   (uuid, safe_int(data.get("party_num")) or 1)).fetchone()
            q["unit_list"] = (party_row["unit_list"] if party_row else "") or ""
            return self.resp({"quest": [q]}, p)
        if sub in ("quest/finish", "quest/end", "battle/end"):
            return self.battle_end(p, body.get("data") or body)
        if sub == "mail/list":
            mails = []
            for m in DB.execute("SELECT * FROM mails WHERE uuid=? AND revoked=0 ORDER BY id DESC", (uuid,)):
                items = [{"id": it["id"], "item_id": it["ref_id"], "qty": it["qty"], "expiring": ""}
                         for it in DB.execute("SELECT * FROM mail_items WHERE mail_id=?", (m["id"],))]
                mails.append({"id": m["id"], "title": m["title"], "icon": m["icon"], "description": m["description"],
                              "created_at": m["created_at"], "limit_date": m["limit_date"],
                              "received_date": m["received_date"] or "", "items": items})
            return self.resp({"mails": mails}, p)
        if sub == "mail/recieve":
            got = []
            for mid in body.get("ids") or []:
                m = DB.execute("SELECT * FROM mails WHERE id=? AND uuid=? AND revoked=0", (mid, uuid)).fetchone()
                if not m or m["received_date"]:
                    continue
                for it in DB.execute("SELECT * FROM mail_items WHERE mail_id=?", (mid,)):
                    got += grant(uuid, it["kind"], it["ref_id"], it["qty"])
                DB.execute("UPDATE mails SET received_date=? WHERE id=?", (now(), mid))
            DB.commit()
            p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            return self.resp({"items": got}, p)
        if sub == "mail/delete":
            for mid in body.get("ids") or []:
                DB.execute("DELETE FROM mails WHERE id=? AND uuid=?", (mid, uuid))
                DB.execute("DELETE FROM mail_items WHERE mail_id=?", (mid,))
            DB.commit()
            return self.resp({}, p)
        if sub == "wgacha/list":
            groups = [g for i, h in enumerate(HOUSINGS)
                      for g in gacha_groups(h, WORLD_GROUP_OF[h["housing_id"]],
                                            sort_id=h.get("sort_id") if h.get("sort_id") is not None else 5000 + i)]
            infos = [{"housing_id": h["housing_id"], "start_date": "2020-01-01 00:00:00", "end_date": "2099-12-31 23:59:59"}
                     for h in HOUSINGS]
            return self.resp({"groups": groups, "infos": infos}, p)
        if sub == "wgacha":
            # ApiResponseGacha2{infos: Gacha2Info[{id,gacha_housing_id,count}]}
            counts = {r["housing_id"]: r["total"] for r in
                      DB.execute("SELECT * FROM gacha_counts WHERE uuid=?", (uuid,))}
            infos = [{"id": WORLD_GROUP_OF[h["housing_id"]], "gacha_housing_id": h["housing_id"],
                      "count": counts.get(h["housing_id"], 0)} for h in HOUSINGS]
            return self.resp({"infos": infos}, p)
        if sub == "wgacha/execute":
            housing_id = body.get("housing_id") or WORLD_GROUPS.get(safe_int(body.get("group_id")))
            if housing_id not in WORLD_GROUP_OF:
                # Unknown group (e.g. the old client-side 0/0 from a
                # missing x10 detail): fail loudly instead of silently
                # drawing from the whole roster, which hangs the
                # client's result flow.
                return self.resp(None, p, code=400, err=status_err("E-GACHA", "unknown gacha group"))
            detail_number = safe_int(body.get("detail_number"), 1)
            count = 10 if detail_number >= 2 else 1
            if body.get("cost_type") and "10" in str(body.get("cost_type")):
                count = 10
            if body.get("count"):
                count = max(1, min(10, safe_int(body["count"], 1)))
            if not pay_gacha_cost(uuid, body, count):
                return self.resp(None, p, code=400, err=status_err("E-GACHA", "insufficient cost"))
            units = draw_units(count, housing_id)
            objs = []
            for un in units:
                grant(uuid, "unit", un["id"], 1)
                r = DB.execute("SELECT * FROM player_units WHERE uuid=? AND unit_id=?", (uuid, un["id"])).fetchone()
                objs.append(unit_obj(r))
            DB.execute("INSERT INTO gacha_counts(uuid,housing_id,total) VALUES(?,?,?) ON CONFLICT(uuid,housing_id) DO UPDATE SET total=total+excluded.total",
                       (uuid, housing_id or "", count))
            DB.commit()
            ret = {"Winning_ids": [u["id"] for u in units], "units": objs, "items": [], "gacha_infos": [],
                   "bonus_items": [], "next_detail": detail_number}
            p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            return self.resp(ret, p)
        if sub == "equipment_gacha/list" or sub == "equipment_gacha":
            groups = [g for i, h in enumerate(EQUIP_HOUSINGS)
                      for g in gacha_groups(h, EQUIP_GROUP_OF[h["housing_id"]], equip=True,
                                            sort_id=h.get("sort_id") if h.get("sort_id") is not None else 5000 + i)]
            return self.resp({"groups": groups}, p)
        if sub == "equipment_gacha/execute":
            housing_id = body.get("housing_id") or EQUIP_GROUPS.get(safe_int(body.get("group_id")))
            if housing_id not in EQUIP_GROUP_OF:
                return self.resp(None, p, code=400, err=status_err("E-GACHA", "unknown gacha group"))
            count = 10 if safe_int(body.get("detail_number"), 1) >= 2 else 1
            if body.get("count"):
                count = max(1, min(10, safe_int(body["count"], 1)))
            if not pay_gacha_cost(uuid, body, count):
                return self.resp(None, p, code=400, err=status_err("E-GACHA", "insufficient cost"))
            equips = draw_equips(count, housing_id)
            objs = []
            for e in equips:
                grant(uuid, "equipment", e["id"], 1)
                r = DB.execute("SELECT * FROM player_equipments WHERE uuid=? AND master_equipment_id=? "
                               "ORDER BY id DESC LIMIT 1", (uuid, e["id"])).fetchone()
                if r:
                    objs.append(equipment_obj(r))
            DB.execute("INSERT INTO gacha_counts(uuid,housing_id,total) VALUES(?,?,?) ON CONFLICT(uuid,housing_id) DO UPDATE SET total=total+excluded.total",
                       (uuid, housing_id or "", count))
            DB.commit()
            p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            return self.resp({"Winning_ids": [e["id"] for e in equips], "equipments": objs, "items": [],
                              "bonus_items": [], "piece_coins": [], "effect_params": []}, p)
        if sub == "stamina_recover":
            DB.execute("UPDATE players SET stamina=120, stamina_ts=? WHERE uuid=?",
                       (int(time.time() * 1000), uuid))
            DB.commit()
            return self.resp({}, DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone())
        if sub == "lang":
            if body.get("lang") in ("en", "ja", "zh"):
                DB.execute("UPDATE players SET lang=? WHERE uuid=?", (body["lang"], uuid))
                DB.commit()
                p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            return self.resp({}, p)
        if sub == "friend":
            return self.resp({"friends": friend_list_obj(uuid)}, p)
        if sub == "product":
            # Official capture: products/shops are master id lists of
            # open rows (client joins against master_products/shops).
            # Listing them is display-only; purchases stay stubbed
            # (no real charging, no free grant of paid products).
            # Category-1 stone packs only: master marks all 171
            # products open, but official listed 28 (server time
            # windows); the 159 category-2 packs are mostly expired
            # event packs and would flood the shop.
            return self.resp({
                "products": [r["id"] for r in MASTER.get("master_products", [])
                             if r.get("open") and r.get("category_id") == 1],
                "subscription_info": [],
                "shops": [r["id"] for r in MASTER.get("master_shops", []) if r.get("open")]}, p)
        if sub == "unit/exstills":
            # ApiResponseExStill{unit_exstills}: every unlocked still
            # (intimacy/item/chapter conditions, see unit_exstills_obj).
            # This is the sole Interaction CG lock input client-side.
            return self.resp({"unit_exstills": unit_exstills_obj(uuid)}, p)
        if sub == "equipment/exstills":
            return self.resp({"equipment_exstills": []}, p)
        if sub == "unit/exp_up":
            # ApiUnitExpUp.SendParamater={data:[{id,use_items:[{item_id,qty}]}]}
            # id is player_units.id (fallback: unit_id). Exp per item =
            # master_items.param if >0 else 100 (private-server assumption).
            units_out, items_out = [], []
            for entry in body.get("data") or []:
                row = DB.execute("SELECT * FROM player_units WHERE uuid=? AND id=?",
                                 (uuid, entry.get("id"))).fetchone()
                if row is None:
                    row = DB.execute("SELECT * FROM player_units WHERE uuid=? AND unit_id=?",
                                     (uuid, entry.get("id"))).fetchone()
                if row is None:
                    continue
                gain = 0
                for use in entry.get("use_items") or []:
                    iid, qty = safe_int(use.get("item_id")), safe_int(use.get("qty"))
                    have = DB.execute("SELECT qty FROM player_items WHERE uuid=? AND item_id=?",
                                      (uuid, iid)).fetchone()
                    use_qty = min(qty, have["qty"] if have else 0)
                    if use_qty:
                        DB.execute("UPDATE player_items SET qty=qty-? WHERE uuid=? AND item_id=?",
                                   (use_qty, uuid, iid))
                    gain += use_qty * ((ITEMS.get(iid) or {}).get("param") or 100)
                    left = DB.execute("SELECT qty FROM player_items WHERE uuid=? AND item_id=?",
                                      (uuid, iid)).fetchone()
                    items_out.append({"id": 0, "item_id": iid, "expiring": "",
                                      "qty": left["qty"] if left else 0})
                DB.execute("UPDATE player_units SET exp=exp+? WHERE id=?", (gain, row["id"]))
                DB.commit()
                units_out.append(unit_obj(DB.execute(
                    "SELECT * FROM player_units WHERE id=?", (row["id"],)).fetchone()))
            return self.resp({"units": units_out, "items": items_out}, p)
        if sub == "equipment/exp_up":
            # Material EXP is master_items.param per copy; the preview's
            # gold cost is floor(gain * 1.1). Store EXP cumulatively and
            # derive the level from master_equipment_exps.
            equips_out, items_out = [], []
            money = safe_int(p["doller"])
            for entry in body.get("data") or []:
                row = DB.execute("SELECT * FROM player_equipments WHERE uuid=? AND id=?",
                                 (uuid, entry.get("id"))).fetchone()
                if row is None:
                    continue
                m = EQUIPS.get(row["master_equipment_id"]) or {}
                uses = []
                gain = 0
                for use in entry.get("use_items") or []:
                    iid, qty = safe_int(use.get("item_id")), safe_int(use.get("qty"))
                    param = safe_int((ITEMS.get(iid) or {}).get("param"))
                    if qty <= 0 or param <= 0:
                        continue
                    have = DB.execute("SELECT qty FROM player_items WHERE uuid=? AND item_id=?",
                                      (uuid, iid)).fetchone()
                    use_qty = min(qty, have["qty"] if have else 0)
                    if use_qty:
                        uses.append((iid, use_qty))
                        gain += use_qty * param
                cost = gain * 110 // 100
                old_exp = max(0, safe_int(_col(row, "exp", 0)))
                max_rows = EQUIP_EXPS.get((safe_int(m.get("rarity")),
                                           safe_int(row["limit_break_num"]))) or []
                at_max = bool(max_rows) and old_exp >= max_rows[-1][1]
                if not uses or not gain or money < cost or at_max:
                    equips_out.append(equipment_obj(row))
                    continue
                for iid, use_qty in uses:
                    DB.execute("UPDATE player_items SET qty=qty-? WHERE uuid=? AND item_id=?",
                               (use_qty, uuid, iid))
                    left = DB.execute("SELECT qty FROM player_items WHERE uuid=? AND item_id=?",
                                      (uuid, iid)).fetchone()
                    items_out.append({"id": 0, "item_id": iid, "expiring": "",
                                      "qty": left["qty"] if left else 0})
                new_exp = old_exp + gain
                if max_rows:
                    new_exp = min(new_exp, max_rows[-1][1])
                new_level = equipment_level(m, safe_int(row["limit_break_num"]), new_exp)
                money -= cost
                DB.execute("UPDATE player_equipments SET level=?, exp=? WHERE id=?",
                           (new_level, new_exp, row["id"]))
                DB.execute("UPDATE players SET doller=? WHERE uuid=?", (money, uuid))
                DB.commit()
                r = DB.execute("SELECT * FROM player_equipments WHERE id=?",
                               (row["id"],)).fetchone()
                equips_out.append(equipment_obj(r))
            return self.resp({"equipments": equips_out, "items": items_out}, p)
        # ---- shape-correct stubs for remaining known client sub-paths ----
        if sub == "friend/find":
            # ApiFriendSearch.SendParamater={target_uuid}; empty target
            # falls back to recommendations so the screen is never blank
            # on a small private server.
            target = str(body.get("target_uuid") or "").strip()
            if target and target != uuid:
                op = DB.execute("SELECT * FROM players WHERE uuid=?", (target,)).fetchone()
                found = [recommended_player_obj(uuid, op)] if op else []
                return self.resp({"recommended_players": found}, p)
            return self.resp({"recommended_players": recommended_players_obj(uuid)}, p)
        if sub == "supporter/recommendation":
            return self.resp({"recommended_players": recommended_players_obj(uuid)}, p)
        if sub == "friend/update_status":
            # ApiFriendUpdate.SendParameter={others:[{uuid,status}]}
            # status 1=follow, 0=remove, 2=block.
            for ent in body.get("others") or []:
                if not isinstance(ent, dict):
                    continue
                other = str(ent.get("uuid") or "").strip()
                st = safe_int(ent.get("status"), -1)
                if not other or other == uuid or st not in (0, 1, 2):
                    continue
                if DB.execute("SELECT 1 FROM players WHERE uuid=?", (other,)).fetchone() is None:
                    continue
                if st == 0:
                    DB.execute("DELETE FROM friendships WHERE uuid=? AND friend_uuid=?",
                               (uuid, other))
                else:
                    DB.execute("INSERT INTO friendships(uuid,friend_uuid,status,updated_at) "
                               "VALUES(?,?,?,?) ON CONFLICT(uuid,friend_uuid) "
                               "DO UPDATE SET status=excluded.status, updated_at=excluded.updated_at",
                               (uuid, other, st, now()))
            DB.commit()
            return self.resp({"friends": friend_list_obj(uuid)}, p)
        if sub == "habxbit_token":
            return self.resp({"token": ""}, p)
        if sub == "unit/set_favorite":
            row = DB.execute("SELECT * FROM player_units WHERE uuid=? AND id=?",
                             (uuid, safe_int(body.get("id")))).fetchone()
            if row:
                DB.execute("UPDATE player_units SET favorite=? WHERE id=?",
                           (1 if body.get("favorite") else 0, row["id"]))
                DB.commit()
                row = DB.execute("SELECT * FROM player_units WHERE id=?", (row["id"],)).fetchone()
                return self.resp({"units": [unit_obj(row)]}, p)
            return self.resp({"units": []}, p)
        if sub == "equipment/set_favorite":
            row = DB.execute("SELECT * FROM player_equipments WHERE uuid=? AND id=?",
                             (uuid, safe_int(body.get("id")))).fetchone()
            if row:
                DB.execute("UPDATE player_equipments SET favorite=? WHERE id=?",
                           (1 if body.get("favorite") else 0, row["id"]))
                DB.commit()
                row = DB.execute("SELECT * FROM player_equipments WHERE id=?", (row["id"],)).fetchone()
                return self.resp({"equipments": [equipment_obj(row)]}, p)
            return self.resp({"equipments": []}, p)
        if sub in ("unit/enhance_likability2", "enhance_likability") or re.fullmatch(r"unit/\d+/enhance_likability", sub):
            # Gift/likability: accept exp_up-style {data:[{id,use_items}]}
            # plus flat {id|unit_id, item_id, qty} variants. Five present
            # boxes (master_items 30000..30004) store their likability gain
            # in param: green1 / blue3 / purple5 / yellow10 / orange100.
            # The affinity value is capped at 100 and items are deducted.
            entries = body.get("data") or [body]
            if isinstance(entries, dict):
                entries = [entries]
            _m = re.fullmatch(r"unit/(\d+)/enhance_likability", sub)
            if _m and isinstance(entries, list) and entries and isinstance(entries[0], dict) and not entries[0].get("unit_id") and not entries[0].get("id"):
                entries = [dict(entries[0], id=int(_m.group(1)))]
            units_out, items_out = [], []
            for ent in entries:
                if not isinstance(ent, dict):
                    continue
                row_id = safe_int(ent.get("id") or ent.get("unit_row_id"))
                row = DB.execute("SELECT * FROM player_units WHERE uuid=? AND id=?", (uuid, row_id)).fetchone()
                if row is None and ent.get("unit_id"):
                    row = DB.execute("SELECT * FROM player_units WHERE uuid=? AND unit_id=?",
                                     (uuid, safe_int(ent.get("unit_id")))).fetchone()
                if row is None:
                    continue
                use_items = ent.get("use_items") or ent.get("items") or []
                if not use_items and ent.get("item_id"):
                    use_items = [{"item_id": ent.get("item_id"), "qty": ent.get("qty") or ent.get("count") or 1}]
                gain = 0
                for ui in use_items:
                    iid, qty = safe_int(ui.get("item_id")), safe_int(ui.get("qty") or ui.get("count") or 1)
                    if iid <= 0 or qty <= 0 or not spend_item(uuid, iid, qty):
                        continue
                    _gift = ITEMS.get(iid) or {}
                    per = (safe_int(_gift.get("param"))
                           or safe_int(_gift.get("param2")) or 10)
                    gain += per * qty
                    items_out.append({"id": 0, "item_id": iid, "expiring": "", "qty": item_balance(uuid, iid)})
                if gain:
                    DB.execute("UPDATE player_units SET like_val=MIN(100, like_val+?) WHERE id=?", (gain, row["id"]))
                    DB.commit()
                row = DB.execute("SELECT * FROM player_units WHERE id=?", (row["id"],)).fetchone()
                units_out.append(unit_obj(row))
            if not units_out:
                units_out = [unit_obj(r) for r in DB.execute("SELECT * FROM player_units WHERE uuid=? ORDER BY id", (uuid,))]
            # ApiResponsePresent{units,items,unit_exstills}: client
            # UpdateStillOpenDatas(unit_exstills) unlocks CG in place
            # when a gift/ring pushes intimacy to 100.
            return self.resp({"units": units_out, "items": items_out,
                              "unit_exstills": unit_exstills_obj(uuid),
                              "win": True}, p)
        if sub in ("unit/change_art", "unit/set_art"):
            # ApiChangeArt.SendParamater = {data:[{id, art_set_id}]};
            # the real client path is unit/set_art (metadata literal).
            # id is the UnitID. Persist the chosen art so the client
            # does not fall back (and re-fire change_art) every login.
            out = []
            for ent in body.get("data") or []:
                uid = safe_int(ent.get("id"))
                DB.execute("UPDATE player_units SET art_set_id=? WHERE uuid=? AND unit_id=?",
                           (safe_int(ent.get("art_set_id")), uuid, uid))
                row = DB.execute("SELECT * FROM player_units WHERE uuid=? AND unit_id=?",
                                 (uuid, uid)).fetchone()
                if row:
                    out.append(unit_obj(row))
            DB.commit()
            return self.resp({"units": out}, p)
        # ---- unit/equipment growth (P1) ----
        # Real client paths embed the row id: unit/{cid}/break_limit,
        # unit/{cid}/promote, unit/{cid}/enhance_skill,
        # equipment/{cid}/promote, equipment/{cid}/enhance_skill
        # (GetApi concatenates "api/player/"+uuid+"/unit/"+cid+"/...").
        # Legacy flat names (unit/limit_break etc.) are accepted too,
        # with cid taken from the body. Costs come from the master
        # tables; the unit level gate on promote is intentionally not
        # enforced (private-server assumption, same class as the
        # stamina refill on quest/start).
        _seg = sub.split("/")
        _cid = None
        _growth = None
        if len(_seg) == 3 and _seg[0] in ("unit", "equipment"):
            _cid, _growth = _seg[1], (_seg[0], _seg[2])
        elif sub in ("unit/limit_break", "unit/promote", "unit/skill_levelup"):
            _growth = ("unit", {"unit/limit_break": "break_limit", "unit/promote": "promote",
                                "unit/skill_levelup": "enhance_skill"}[sub])
            _cid = body.get("id") or body.get("unit_id") or body.get("cid")
        elif sub in ("equipment/promote", "equipment/skill_levelup", "equipment/limit_break"):
            _growth = ("equipment", {"equipment/promote": "promote", "equipment/skill_levelup": "enhance_skill",
                                     "equipment/limit_break": "promote"}[sub])
            _cid = body.get("id") or body.get("equipment_id") or body.get("cid")
        if _growth and _growth[0] == "unit" and _growth[1] == "break_limit":
            row = _unit_row(uuid, _cid)
            if row is None:
                return self.resp(None, p, code=400, err=status_err())
            nxt = safe_int(row["limit_break_num"]) + 1
            lrow = LIMIT_BREAKS.get(nxt)
            if lrow is None:
                return self.resp(None, p, code=400, err=status_err())
            rarity = min(7, max(0, safe_int((UNITS.get(row["unit_id"]) or {}).get("rarity"))))
            required = safe_int(lrow.get(f"required_s{rarity}"))
            use_items = (body.get("data") or {}).get("use_items") or body.get("use_items") or []
            costs = [(3, safe_int(lrow.get(f"doller_s{rarity}")))]
            total_qty = 0
            for ui in use_items:
                if isinstance(ui, dict):
                    costs.append((ui.get("item_id"), ui.get("qty")))
                    total_qty += safe_int(ui.get("qty"))
            if total_qty < required:
                return self.resp(None, p, code=400, err=status_err())
            items_out = pay_costs(uuid, costs)
            if items_out is None:
                return self.resp(None, p, code=400, err=status_err())
            prob = lrow.get(f"prob_s{rarity}")
            win = random.random() < (float(prob) if prob is not None else 1.0)
            if win:
                DB.execute("UPDATE player_units SET limit_break_num=? WHERE id=?", (nxt, row["id"]))
                DB.commit()
            row = DB.execute("SELECT * FROM player_units WHERE id=?", (row["id"],)).fetchone()
            p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            return self.resp({"units": [unit_obj(row)], "items": items_out, "win": win}, p)
        if _growth and _growth[0] == "unit" and _growth[1] == "promote":
            row = _unit_row(uuid, _cid)
            if row is None:
                return self.resp(None, p, code=400, err=status_err())
            m = UNITS.get(row["unit_id"]) or {}
            stage = safe_int(row["promotion_num"]) + 1
            prow = PROMOTIONS.get(safe_int(m.get("rarity")) * 100 + stage * 10 + 1)
            if prow is None:
                return self.resp(None, p, code=400, err=status_err())
            items_out = pay_costs(uuid, _row_costs(prow, "item_id_{}", "need_num_{}"))
            if items_out is None:
                return self.resp(None, p, code=400, err=status_err())
            DB.execute("UPDATE player_units SET promotion_num=? WHERE id=?", (stage, row["id"]))
            DB.commit()
            row = DB.execute("SELECT * FROM player_units WHERE id=?", (row["id"],)).fetchone()
            p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            return self.resp({"units": [unit_obj(row)], "items": items_out}, p)
        if _growth and _growth[0] == "unit" and _growth[1] == "enhance_skill":
            row = _unit_row(uuid, _cid)
            if row is None:
                return self.resp(None, p, code=400, err=status_err())
            m = UNITS.get(row["unit_id"]) or {}
            srow = SKILL_LEVELUP.get((safe_int(m.get("class_id")), safe_int(m.get("rarity"))))
            if srow is None:
                return self.resp(None, p, code=400, err=status_err())
            incs = body.get("enhance_skill_levels") or (body.get("data") or {}).get("enhance_skill_levels") or []
            cur = [safe_int(x, 1) for x in _norm_skill_levels(row["skill_levels"]).split(",")]
            costs, new_levels = [], list(cur)
            for i in range(3):
                inc = safe_int(incs[i]) if i < len(incs) else 0
                target = min(7, cur[i] + max(0, inc))
                for lv in range(cur[i] + 1, target + 1):
                    costs += _row_costs(srow, f"level{lv}_item_id_{{}}", f"level{lv}_item_num_{{}}")
                new_levels[i] = target
            items_out = pay_costs(uuid, costs)
            if items_out is None:
                return self.resp(None, p, code=400, err=status_err())
            DB.execute("UPDATE player_units SET skill_levels=? WHERE id=?",
                       (",".join(str(x) for x in new_levels), row["id"]))
            DB.commit()
            row = DB.execute("SELECT * FROM player_units WHERE id=?", (row["id"],)).fetchone()
            p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            return self.resp({"units": [unit_obj(row)], "items": items_out}, p)
        if _growth and _growth[0] == "equipment" and _growth[1] == "promote":
            row = _equip_row(uuid, _cid)
            if row is None:
                return self.resp(None, p, code=400, err=status_err())
            cap = 5
            cur_lb = safe_int(row["limit_break_num"])
            if cur_lb >= cap:
                return self.resp(None, p, code=400, err=status_err())
            # Equipment promote consumes duplicate copies of the same
            # master equipment (master_equipment_limit_breaks is empty,
            # so there is no item-cost table); body.promote lists the
            # equipment row ids to consume. With none listed, one
            # duplicate is consumed automatically; with no duplicate
            # available the private server still advances one step
            # (bounded by the cap) instead of hard-blocking the UI.
            consumed = 0
            for eid in body.get("promote") or []:
                erow = DB.execute("SELECT * FROM player_equipments WHERE uuid=? AND id=? AND master_equipment_id=?",
                                  (uuid, safe_int(eid), row["master_equipment_id"])).fetchone()
                if erow is not None and erow["id"] != row["id"]:
                    DB.execute("DELETE FROM player_equipments WHERE id=?", (erow["id"],))
                    consumed += 1
            if consumed == 0:
                dup = DB.execute("SELECT id FROM player_equipments WHERE uuid=? AND master_equipment_id=? AND id<>? ORDER BY id LIMIT 1",
                                 (uuid, row["master_equipment_id"], row["id"])).fetchone()
                if dup is not None:
                    DB.execute("DELETE FROM player_equipments WHERE id=?", (dup["id"],))
                    consumed = 1
            DB.execute("UPDATE player_equipments SET limit_break_num=? WHERE id=?",
                       (min(cap, cur_lb + max(1, consumed)), row["id"]))
            DB.commit()
            row = DB.execute("SELECT * FROM player_equipments WHERE id=?", (row["id"],)).fetchone()
            return self.resp({"equipments": [equipment_obj(row)], "items": []}, p)
        if _growth and _growth[0] == "equipment" and _growth[1] == "enhance_skill":
            row = _equip_row(uuid, _cid)
            if row is None:
                return self.resp(None, p, code=400, err=status_err())
            em = EQUIPS.get(row["master_equipment_id"]) or {}
            srow = EQUIP_SKILL_LEVELUP.get(safe_int(em.get("master_equipment_skill_levelup_id")))
            if srow is None:
                return self.resp(None, p, code=400, err=status_err())
            add = safe_int(body.get("enhance_skill_levels") or (body.get("data") or {}).get("enhance_skill_levels") or 1)
            cur = _col(row, "skill_level", 1) or 1
            target = min(safe_int(em.get("max_skill_level")) or 7, cur + max(0, add))
            costs = []
            for lv in range(cur + 1, target + 1):
                costs += _row_costs(srow, f"level{lv}_item_id_{{}}", f"level{lv}_item_num_{{}}")
            items_out = pay_costs(uuid, costs)
            if items_out is None:
                return self.resp(None, p, code=400, err=status_err())
            DB.execute("UPDATE player_equipments SET skill_level=? WHERE id=?", (target, row["id"]))
            DB.commit()
            row = DB.execute("SELECT * FROM player_equipments WHERE id=?", (row["id"],)).fetchone()
            p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            return self.resp({"equipments": [equipment_obj(row)], "items": items_out}, p)
        if sub == "unit/eternal_ring":
            # ApiUseEternalRing{data:[{id, eternal_ring_id}]}: consumes
            # one eternal ring (master item 30005) and maxes likability.
            units_out, items_out = [], []
            for ent in body.get("data") or [body]:
                if not isinstance(ent, dict):
                    continue
                row = _unit_row(uuid, ent.get("id") or ent.get("unit_id"))
                if row is None:
                    continue
                ring_id = safe_int(ent.get("eternal_ring_id") or ent.get("item_id") or ETERNAL_RING_ITEM_ID)
                if ring_id > 0 and not spend_item(uuid, ring_id, 1):
                    continue
                DB.execute("UPDATE player_units SET like_val=100 WHERE id=?", (row["id"],))
                DB.commit()
                row = DB.execute("SELECT * FROM player_units WHERE id=?", (row["id"],)).fetchone()
                units_out.append(unit_obj(row))
                if ring_id > 0:
                    items_out.append({"id": 0, "item_id": ring_id, "expiring": "", "qty": item_balance(uuid, ring_id)})
            if not units_out:
                units_out = [unit_obj(r) for r in DB.execute("SELECT * FROM player_units WHERE uuid=? ORDER BY id", (uuid,))]
            # ApiResponsePresent shape as enhance_likability above.
            return self.resp({"units": units_out, "items": items_out,
                              "unit_exstills": unit_exstills_obj(uuid),
                              "win": True}, p)
        if sub == "piece_shops":
            # ApiResponsePieceShops{piece_shops:[{id,remain}]} from master;
            # shop_type 0 rows are coin definitions, not purchasable shops.
            bought = {r["shop_id"]: r["count"] for r in
                      DB.execute("SELECT * FROM piece_shop_purchases WHERE uuid=?", (uuid,))}
            rows = []
            for s in MASTER.get("master_piece_shops", []):
                if not s.get("open") or not s.get("shop_type"):
                    continue
                remain = max(0, safe_int(s.get("max_count")) - bought.get(s["id"], 0)) if s.get("max_count") else 0
                rows.append({"id": s["id"], "remain": remain})
            return self.resp({"piece_shops": rows}, p)
        if sub in ("piece_shops/buy", "piece_shops/exchange", "exchange_coin", "piece_shops/exchange_coin"):
            # ApiExchangeCoin{master_piece_shop_id,count}; also accept
            # {data:{...}} / {id|piece_shop_id} variants. Price is paid in
            # the piece coin of the shop's rarity; grants follow items[].
            data = body.get("data") or body
            shop_id = safe_int(data.get("master_piece_shop_id") or data.get("piece_shop_id") or data.get("id"))
            count = max(1, safe_int(data.get("count") or 1))
            shop = PIECE_SHOPS.get(shop_id)
            if shop is None or not shop.get("shop_type"):
                return self.resp(None, p, code=400, err=status_err())
            bought = DB.execute("SELECT count FROM piece_shop_purchases WHERE uuid=? AND shop_id=?",
                                (uuid, shop_id)).fetchone()
            bought_n = bought["count"] if bought else 0
            if shop.get("max_count") and bought_n + count > safe_int(shop["max_count"]):
                return self.resp(None, p, code=400, err=status_err())
            cost = safe_int(shop.get("price")) * count
            if piece_coin_balance(uuid, shop.get("rarity")) < cost:
                return self.resp(None, p, code=400, err=status_err())
            add_piece_coin(uuid, shop.get("rarity"), -cost)
            DB.execute("INSERT INTO piece_shop_purchases(uuid,shop_id,count) VALUES(?,?,?) "
                       "ON CONFLICT(uuid,shop_id) DO UPDATE SET count=count+excluded.count",
                       (uuid, shop_id, count))
            DB.commit()
            received, units_out, equips_out, items_out = [], [], [], []
            for it in shop.get("items") or []:
                r_, u_, e_, i_ = grant_typed(uuid, safe_int(it.get("item_type")), safe_int(it.get("item_id")),
                                             safe_int(it.get("amount")) * count)
                received += r_; units_out += u_; equips_out += e_; items_out += i_
            p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            return self.resp({"pieceCoins": piece_coins_obj(uuid), "items": items_out,
                              "units": {"units": units_out, "items": items_out},
                              "equipments": {"equipments": equips_out, "pieceCoins": piece_coins_obj(uuid)},
                              "receivedItems": received}, p)
        if sub in ("item/use_char_exchange", "item/use_char_select", "item/use"):
            return self.resp({"items": [], "units": []}, p)
        if sub == "gallery":
            # ApiResponseGallery{galleries:Int32[]}: unlock by owning the
            # gallery's unit (item_id galleries also require that item).
            # Deliberate private-server over-unlock vs official master
            # thresholds (3315 galleries: lock_no 1 own=1392, 2 rank=
            # 556, 5 bonds100/200=1332, 7/8 exchange item=35): rank/
            # bonds gates are not enforced so owned characters' CG is
            # viewable for preservation. There is no standalone Gallery
            # menu entry in this client: GalleryScene/UIGallery.Init
            # take a unit_id (per-character, via character list/detail),
            # and this endpoint is only called from GalleryScene.
            owned_units = {r["unit_id"] for r in DB.execute("SELECT unit_id FROM player_units WHERE uuid=?", (uuid,))}
            owned_items = {r["item_id"] for r in DB.execute("SELECT item_id FROM player_items WHERE uuid=? AND qty>0", (uuid,))}
            unlocked = [g["id"] for g in GALLERIES
                        if g.get("unit_id") in owned_units
                        and (not g.get("item_id") or g["item_id"] in owned_items)]
            return self.resp({"galleries": unlocked}, p)
        if sub in ("exchange_info", "item_exchanges"):
            done = {(r["event_id"], r["sort"]): r["count"] for r in
                    DB.execute("SELECT * FROM item_exchanges WHERE uuid=?", (uuid,))}
            rows = [{"id": e["sort"], "event_id": e["event_id"], "sort": e["sort"],
                     "exchanged_count": done.get((e["event_id"], e["sort"]), 0)}
                    for e in MASTER.get("master_exchange_items", [])]
            return self.resp({"item_exchanges": rows}, p)
        if sub in ("exchange/do", "exchange", "exchange_info/do"):
            # ApiExchange{data:{event_id,sort,count}} -> ApiResponseExchange.
            data = body.get("data") or body
            event_id, sort = safe_int(data.get("event_id")), safe_int(data.get("sort"))
            count = max(1, safe_int(data.get("count") or 1))
            ex = EXCHANGE_ITEMS.get((event_id, sort))
            if ex is None:
                return self.resp(None, p, code=400, err=status_err())
            done_row = DB.execute("SELECT count FROM item_exchanges WHERE uuid=? AND event_id=? AND sort=?",
                                  (uuid, event_id, sort)).fetchone()
            done_n = done_row["count"] if done_row else 0
            if ex.get("max_exchange_count") and done_n + count > safe_int(ex["max_exchange_count"]):
                return self.resp(None, p, code=400, err=status_err())
            if not spend_item(uuid, safe_int(ex.get("necessary_item_id")),
                              safe_int(ex.get("necessary_item_qty")) * count):
                return self.resp(None, p, code=400, err=status_err())
            DB.execute("INSERT INTO item_exchanges(uuid,event_id,sort,count) VALUES(?,?,?,?) "
                       "ON CONFLICT(uuid,event_id,sort) DO UPDATE SET count=count+excluded.count",
                       (uuid, event_id, sort, count))
            DB.commit()
            received, units_out, equips_out, items_out = grant_typed(
                uuid, safe_int(ex.get("item_type")), safe_int(ex.get("reward_item_id")),
                safe_int(ex.get("reward_item_qty")) * count)
            p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            return self.resp({"pieceCoins": piece_coins_obj(uuid), "items": items_out,
                              "units": {"units": units_out, "items": items_out},
                              "equipments": {"equipments": equips_out, "pieceCoins": piece_coins_obj(uuid)},
                              "receivedItems": received}, p)
        if sub in ("exchange/get_coin", "exchange_memory", "exchange/get_equipment"):
            return self.resp({"pieceCoins": piece_coins_obj(uuid), "items": []}, p)
        if sub.startswith("purchases/"):
            # Payment boundary (decided 2026-12-22): shape-only stub.
            # No real charging and NO free grant of paid products --
            # granting here would desync the client's receipt/webview
            # flow; currency needs are covered by starter dvs, login
            # bonus, mail/GM grants and free piece-shop ether.
            return self.resp({"next_url": "", "product_id": "", "amount": "0",
                              "status": "stub", "error": ""}, p)
        if sub == "login_bonus":
            row = DB.execute("SELECT stamp FROM login_bonus_state WHERE uuid=? AND bonus_id=2",
                             (uuid,)).fetchone()
            return self.resp({"login_sheets": login_bonus_sheets(uuid, row["stamp"] if row else 0),
                              "subscription_info": []}, p)
        if sub in ("clear_login_sheets", "dragon_vein_list"):
            return self.resp({}, p)
        return self.resp({}, p)

    def battle_end(self, p, data):
        """ApiBattleEnd: {data:{chapter_id,win_flag,damage_flag,dead_flag,
        party_num,item_id,count}} -> ApiResponseBattleEnd{quest,units,items,
        reward_details,new_units}. Stars: win=1, +1 if damage_flag==0,
        +1 if dead_flag==0, capped 3. Stored status uses the client
        StageStatus enum {CLOSE=0, OPEN_NEW=1, OPEN=2, STAR1=3, STAR2=4,
        STAR3=5, STAR4=6}: a win writes 2+stars, a loss leaves the stage
        OPEN(2); status never decreases, so a cleared stage (>=3) is what
        satisfies the next stage's master clear_open_stage_id unlock.
        Rewards: normal always on win, first on first clear, s2 at
        >=2 stars, s3 at 3 stars."""
        uuid = p["uuid"]
        chapter_id = safe_int(data.get("chapter_id"))
        ch = CHAPTERS.get(chapter_id)
        if ch is None:
            return self.resp(None, p, code=400, err=status_err())
        prev = DB.execute("SELECT * FROM quest_progress WHERE uuid=? AND chapter_id=?",
                          (uuid, chapter_id)).fetchone()
        prev_status = prev["status"] if prev else 0
        win = bool(data.get("win_flag"))
        stars = 0
        if win:
            stars = 1 + (0 if data.get("damage_flag") else 1) + (0 if data.get("dead_flag") else 1)
        status = max(prev_status, 2 + stars if win else 2)
        DB.execute("INSERT INTO quest_progress(uuid,chapter_id,status) VALUES(?,?,?) "
                   "ON CONFLICT(uuid,chapter_id) DO UPDATE SET status=excluded.status",
                   (uuid, chapter_id, status))
        DB.commit()
        # Skip sweep: count=skip_count, item_id=30 (skip ticket), and
        # no quest/start precedes it (server quest-debug 2026-12-22:
        # finish chapter 2320120 item_id=30 count=1), so stamina and
        # tickets are deducted here or not at all -- that was the
        # "stamina 939 unchanged after sweep" report. Normal battles
        # send count=0 and already paid stamina at quest/start.
        skip_count = max(0, min(99, safe_int(data.get("count"))))
        if skip_count > 0:
            spend_stamina(uuid, safe_int(ch.get("stamina")) * skip_count)
            if safe_int(data.get("item_id")):
                spend_item(uuid, safe_int(data.get("item_id")), skip_count)
        details = {"normal": [], "rare": [], "anyone": [], "s2": [], "s3": [],
                   "first": [], "first_s3": [], "first_s4": [], "lottery_ticket": []}
        if win:
            # Repeatable buckets grant once per sweep; first-clear
            # buckets only on the first clear as before.
            for _ in range(max(1, skip_count)):
                details["normal"] += grant_reward_id(uuid, ch.get("reward_id"))
                details["rare"] += grant_reward_id(uuid, ch.get("rare_reward_id"))
                details["anyone"] += grant_reward_id(uuid, ch.get("anyone_reward_id"))
                if stars >= 2:
                    details["s2"] += grant_reward_id(uuid, ch.get("s2_reward_id"))
                if stars >= 3:
                    details["s3"] += grant_reward_id(uuid, ch.get("s3_reward_id"))
            if prev_status < 3:
                details["first"] = grant_reward_id(uuid, ch.get("first_reward_id"))
            if stars >= 3 and prev_status < 5:
                details["first_s3"] = grant_reward_id(uuid, ch.get("first_s3_reward_id"))
            # Bonds: official gallery text says bonds grow by clearing
            # battles with the unit; +1 per clear to the sortie party
            # (rate is a private-server assumption, no master table).
            party_row = DB.execute("SELECT unit_list FROM parties WHERE uuid=? AND number=?",
                                   (uuid, safe_int(data.get("party_num")) or 1)).fetchone()
            for tok in str(party_row["unit_list"] if party_row else "").split(","):
                if tok.strip().isdigit():
                    DB.execute("UPDATE player_units SET bonds=bonds+? WHERE uuid=? AND unit_id=?",
                               (max(1, skip_count), uuid, int(tok)))
            DB.commit()
        if win:
            gain = safe_int(ch.get("user_exp")) * max(1, skip_count)
            if gain > 0:
                DB.execute("UPDATE players SET exp=exp+? WHERE uuid=?", (gain, uuid))
                DB.commit()
                p2 = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
                level, exp = p2["level"], p2["exp"]
                while exp >= level * 100 and level < len(USER_EXP_TOTAL):
                    exp -= level * 100
                    level += 1
                if (level, exp) != (p2["level"], p2["exp"]):
                    DB.execute("UPDATE players SET level=?, exp=? WHERE uuid=?", (level, exp, uuid))
                    DB.commit()
        items = [{"id": 0, "item_id": d["item_id"], "expiring": "", "qty": d["qty"]}
                 for v in details.values() for d in v]
        r = DB.execute("SELECT * FROM quest_progress WHERE uuid=? AND chapter_id=?",
                       (uuid, chapter_id)).fetchone()
        p2 = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
        return self.resp({"quest": battle_quest_obj(r), "units": [], "items": items,
                          "reward_details": details, "new_units": []}, p2)

    # ---------- GM API ----------
    def gm_api(self, path, q, body):
        if path == "/gm/api/players":
            kw = (q.get("q", [""])[0]).strip()
            rows = DB.execute("SELECT * FROM players WHERE uuid LIKE ? OR name LIKE ? OR email LIKE ? ORDER BY created_at DESC LIMIT 50",
                              (f"%{kw}%", f"%{kw}%", f"%{kw}%")).fetchall()
            return self.send_json({"players": [{"uuid": r["uuid"], "name": r["name"], "level": r["level"],
                                                "doller": r["doller"], "dvs": r["dvs"], "email": r["email"]} for r in rows]})
        if path.startswith("/gm/api/players/"):
            uuid = path.rsplit("/", 1)[-1]
            p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            if not p:
                return self.send_json({"error": "not found"}, 404)
            units = [{"unit_id": r["unit_id"], "name": (UNITS.get(r["unit_id"]) or {}).get("char_title", ""),
                      "rarity": (UNITS.get(r["unit_id"]) or {}).get("rarity"), "possession": r["possession"]}
                     for r in DB.execute("SELECT * FROM player_units WHERE uuid=?", (uuid,))]
            equips = [{"id": r["id"], "master_equipment_id": r["master_equipment_id"], "level": r["level"]}
                      for r in DB.execute("SELECT * FROM player_equipments WHERE uuid=?", (uuid,))]
            items = [{"item_id": r["item_id"], "name": (ITEMS.get(r["item_id"]) or {}).get("name", ""), "qty": r["qty"]}
                     for r in DB.execute("SELECT * FROM player_items WHERE uuid=?", (uuid,))]
            mails = [{"id": m["id"], "title": m["title"], "received": bool(m["received_date"]), "revoked": bool(m["revoked"])}
                     for m in DB.execute("SELECT * FROM mails WHERE uuid=? ORDER BY id DESC LIMIT 30", (uuid,))]
            return self.send_json({"player": {"uuid": p["uuid"], "name": p["name"], "level": p["level"],
                                              "doller": p["doller"], "dvs": p["dvs"], "email": p["email"]},
                                   "units": units, "equipments": equips, "items": items, "mails": mails})
        if path == "/gm/api/catalog":
            kind = q.get("kind", ["unit"])[0]
            kw = (q.get("q", [""])[0]).strip()
            src = {"unit": UNITS, "equipment": EQUIPS, "item": ITEMS}.get(kind, UNITS)
            out = []
            for i, v in src.items():
                name = v.get("name") or v.get("char_title") or ""
                if kw and kw not in str(i) and kw not in str(name):
                    continue
                out.append({"id": i, "name": name, "rarity": v.get("rarity")})
                if len(out) >= 60:
                    break
            return self.send_json({"results": out})
        if path == "/gm/api/mail" and self.command == "POST":
            uuid = body.get("uuid") or ""
            p = DB.execute("SELECT * FROM players WHERE uuid=?", (uuid,)).fetchone()
            if not p:
                return self.send_json({"error": "player not found"}, 404)
            items = body.get("items") or []
            if not items:
                return self.send_json({"error": "no items"}, 400)
            days = max(1, min(3650, safe_int(body.get("expire_days"), 30)))
            cur = DB.execute("INSERT INTO mails(uuid,title,description,created_at,limit_date) VALUES(?,?,?,?,?)",
                             (uuid, body.get("title") or "GM 奖励", body.get("description") or "",
                              now(), (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")))
            mid = cur.lastrowid
            for it in items:
                if it.get("kind") not in ("unit", "equipment", "item", "doller", "dvs"):
                    continue
                DB.execute("INSERT INTO mail_items(mail_id,kind,ref_id,qty) VALUES(?,?,?,?)",
                           (mid, it.get("kind"), safe_int(it.get("id")),
                            max(1, min(1000000, safe_int(it.get("qty"), 1)))))
            DB.commit()
            audit("mail_send", {"mail_id": mid, "uuid": uuid, "items": items})
            return self.send_json({"ok": True, "mail_id": mid})
        if path.startswith("/gm/api/mail/") and path.endswith("/revoke"):
            mid = safe_int(path.split("/")[-2], -1)
            m = DB.execute("SELECT * FROM mails WHERE id=?", (mid,)).fetchone()
            if not m or m["received_date"]:
                return self.send_json({"error": "cannot revoke"}, 400)
            DB.execute("UPDATE mails SET revoked=1 WHERE id=?", (mid,))
            DB.commit()
            audit("mail_revoke", {"mail_id": mid})
            return self.send_json({"ok": True})
        if path == "/gm/api/gacha/pools":
            def pool_info(h):
                e = GACHA_UP.get(h["housing_id"], {})
                return {"housing_id": h["housing_id"], "gacha_type": h["gacha_type"],
                        "source": e.get("source"), "rates": e.get("rates"),
                        "pickup": e.get("pickup"), "roster_counts": {k: len(v) for k, v in (e.get("roster") or {}).items()}}
            return self.send_json({"world": [pool_info(h) for h in HOUSINGS],
                                   "equipment": [pool_info(h) for h in EQUIP_HOUSINGS]})
        if path == "/gm/api/gacha/test" and self.command == "POST":
            uuid = body.get("uuid") or ""
            if not DB.execute("SELECT 1 FROM players WHERE uuid=?", (uuid,)).fetchone():
                return self.send_json({"error": "player not found"}, 404)
            count = max(1, min(100, safe_int(body.get("count"), 10)))
            units = draw_units(count, body.get("housing_id"))
            for un in units:
                grant(uuid, "unit", un["id"], 1)
            audit("gacha_test", {"uuid": uuid, "housing_id": body.get("housing_id"), "got": [u["id"] for u in units]})
            return self.send_json({"ok": True, "got": [{"id": u["id"], "rarity": u["rarity"]} for u in units]})
        if path == "/gm/api/announcements" and self.command == "GET":
            rows=[dict(r) for r in DB.execute("SELECT * FROM announcements ORDER BY id DESC")]
            return self.send_json({"announcements": rows})
        if path == "/gm/api/announcements" and self.command == "POST":
            title=(body.get("title") or "").strip()[:200]; text=(body.get("body") or "").strip()[:20000]
            if not title: return self.send_json({"error":"title required"},400)
            cur=DB.execute("INSERT INTO announcements(title,body,tab,priority,created_at) VALUES(?,?,?,?,?)",
                           (title,text,int(body.get("tab") or 1),int(body.get("priority") or 1),now()))
            DB.execute("INSERT INTO audit(ts,action,detail) VALUES(?,?,?)",(now(),"announce",title))
            DB.commit(); return self.send_json({"ok":True,"id":cur.lastrowid})
        if path.startswith("/gm/api/announcements/") and path.endswith("/delete") and self.command == "POST":
            aid=int(path.split("/")[4]); DB.execute("UPDATE announcements SET valid=0 WHERE id=?",(aid,)); DB.commit()
            return self.send_json({"ok":True})
        if path == "/gm/api/audit":
            rows = DB.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 50").fetchall()
            return self.send_json({"audit": [{"ts": r["ts"], "action": r["action"], "detail": r["detail"]} for r in rows]})
        return self.send_json({"error": "not found"}, 404)

    def serve_file(self, fp, ctype, fd=None):
        # Open the fd FIRST: once open, a concurrent LRU eviction unlinking
        # the path cannot break this response (the inode stays readable).
        # Checking exists()/getsize() before open() raced with eviction and
        # produced FileNotFoundError -> HTTP 500.
        if fd is None:
            try:
                fd = os.open(fp, os.O_RDONLY)
            except FileNotFoundError:
                return self.send_json({"error": "not found"}, 404)
        with os.fdopen(fd, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            # Range support so UnityWebRequest can resume large bundle
            # downloads instead of restarting (and timing out) from zero.
            rng = self.headers.get("Range") or ""
            m = re.match(r"bytes=(\d+)-(\d*)$", rng.strip())
            if m and fp.endswith(".bundle"):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
                end = min(end, size - 1)
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(206)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(end - start + 1))
                self.end_headers()
                f.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = f.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
                return
            if fp.endswith(".bundle"):
                # Stream bundles in chunks from the open fd (no whole-file
                # read, no second open that could race eviction).
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                return
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if len(data) > 1024 * 1024 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            data = gzip.compress(data, compresslevel=6)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def serve_bundle(self, fname, platform="Android"):
        """Direct proxy via Cloudflare: 302 to R2 edge mirror. No server disk cache."""
        if "/" in fname or ".." in fname or platform not in ("Android", "StandaloneWindows64"):
            return self.send_json({"error": "bad name"}, 400)
        if platform != "Android":
            return self.send_json({"error": "windows bundles via official CDN"}, 410)
        self.send_response(302)
        self.send_header("Location", "https://pub-38dbe19f8ef54ca9a1c509ed3497afec.r2.dev/anothereidos/cdn/bundles/" + fname)
        self.send_header("Content-Length", "0")
        self.end_headers()
    def evict_cache(self, cache_dir):
        cap = int(os.environ.get("AE_CACHE_MB", "400")) * 1024 * 1024
        files = []
        total = 0
        for n in os.listdir(cache_dir):
            if n.endswith(".part"):
                continue  # in-progress fetch of another thread; never evict
            p = os.path.join(cache_dir, n)
            try:
                st = os.stat(p)
            except OSError:
                continue  # concurrently evicted/renamed; skip
            if os.path.isfile(p):
                files.append((st.st_mtime, st.st_size, p))
                total += st.st_size
        files.sort()
        # Battle-critical bundles are needed by every sortie; evicting
        # them forces a blocking refetch mid-load, so they go last.
        _battle = ("stagedata", "visualmap", "hexchip", "battleeventscriptdata",
                   "monoscripts", "battlesefilelist")
        files.sort(key=lambda t: (any(k in os.path.basename(t[2]) for k in _battle), t[0]))
        for _, size, p in files:
            if total <= cap:
                break
            try:
                os.remove(p)
                total -= size
            except OSError:
                pass

    def send_gm_page(self):
        html = GM_HTML
        body = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


REGISTER_HTML = """<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>AnotherEidos 私服注册</title>
<style>body{font-family:sans-serif;background:#111;color:#eee;margin:24px}input,button{display:block;margin:10px 0;padding:10px;width:280px;max-width:90%}button{background:#c9a227;border:0;font-weight:bold}</style>
<script src="https://cdn.jsdelivr.net/npm/cap-widget@0.1.69"></script></head>
<body><h2>AnotherEidos 私服注册</h2><p>注册成功后在游戏里用相同邮箱密码登录，送10000龙脉石。</p>
<input id="email" placeholder="邮箱"><input id="pw" type="password" placeholder="密码（至少6位）">
<cap-widget id="cap" data-cap-api-endpoint="/cap/" data-cap-action="register"></cap-widget>
<button onclick="reg()">注册</button><div id="msg"></div>
<script>let capToken='';
document.getElementById('cap').addEventListener('solve',e=>{capToken=e.detail.token});
async function reg(){if(!capToken){document.getElementById('msg').textContent='请先完成人机验证';return}
 let r=await fetch('/register',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email:document.getElementById('email').value,password:document.getElementById('pw').value,cap_token:capToken})});
 let d=await r.json();document.getElementById('msg').textContent=d.ok?'注册成功，去游戏登录吧！':d.error;
 if(!d.ok){capToken='';document.getElementById('cap').reset&&document.getElementById('cap').reset()}}
</script></body></html>"""


GM_HTML = """<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8"><title>AnotherEidos GM</title>
<style>body{font-family:sans-serif;margin:16px}input,select,button{margin:2px;padding:6px}table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:4px 8px}.box{border:1px solid #ddd;padding:10px;margin:10px 0}</style></head>
<body><h2>AnotherEidos GM 后台</h2>
<div class="box">管理员令牌 <input id="tok" type="password" size="40"> <button onclick="saveTok()">保存</button></div>
<div class="box"><h3>玩家</h3><input id="q" placeholder="ID 或名字"><button onclick="searchPlayers()">搜索</button><div id="players"></div><div id="pdetail"></div></div>
<div class="box"><h3>发邮件奖励（指定 ID，游戏内邮箱领取）</h3>
目标ID <input id="m_uuid" size="14"> 标题 <input id="m_title" value="GM 奖励"> 有效期天 <input id="m_days" value="30" size="4"><br>
说明 <input id="m_desc" size="50"><br>
奖励：<select id="i_kind"><option value="unit">角色</option><option value="equipment">装备</option><option value="item">道具</option><option value="doller">金币doller</option><option value="dvs">龍脈石dvs</option></select>
<input id="i_q" placeholder="搜名称/ID"> <button onclick="searchCatalog()">搜索</button> <span id="cat"></span><br>
ID <input id="i_id" size="8"> 数量 <input id="i_qty" value="1" size="5"> <button onclick="addItem()">加入奖励</button>
<div id="cart"></div><button onclick="sendMail()">发送邮件</button> <span id="mailres"></span></div>
<div class="box"><h3>抽卡</h3><button onclick="loadPools()">加载卡池（全部已开启）</button> <span id="pools"></span><br>
目标ID <input id="g_uuid" size="14"> 次数 <input id="g_n" value="10" size="4"> <button onclick="testDraw()">测试抽卡并发放</button> <span id="gres"></span></div>
<div class="box"><h3>公告（游戏内公告列表）</h3>
标题 <input id="a_title" size="50"><br>正文<br><textarea id="a_body" rows="6" cols="70"></textarea><br>
<button onclick="postAnnounce()">发布公告</button> <button onclick="loadAnnounce()">刷新列表</button> <span id="ares"></span><div id="alist"></div></div>
<div class="box"><h3>审计</h3><button onclick="loadAudit()">刷新</button><pre id="audit"></pre></div>
<script>
let cart=[];
function tok(){return document.getElementById('tok').value}
function saveTok(){localStorage.gm_tok=tok();alert('已保存')}
document.getElementById('tok').value=localStorage.gm_tok||'';
async function api(p,m,b){let r=await fetch(p,{method:m||'GET',headers:{'X-GM-TOKEN':tok(),'Content-Type':'application/json'},body:b?JSON.stringify(b):undefined});return r.json()}
async function searchPlayers(){let d=await api('/gm/api/players?q='+encodeURIComponent(document.getElementById('q').value));
 document.getElementById('players').innerHTML=d.players.map(p=>`<div>${p.uuid} ${p.name} Lv${p.level} doller=${p.doller} dvs=${p.dvs} <button onclick="detail('${p.uuid}')">详情</button> <button onclick="pick('${p.uuid}')">选为目标</button></div>`).join('')||'无'}
function pick(u){document.getElementById('m_uuid').value=u;document.getElementById('g_uuid').value=u}
async function detail(u){let d=await api('/gm/api/players/'+u);
 document.getElementById('pdetail').innerHTML='<pre>'+JSON.stringify(d,null,1)+'</pre>'}
async function searchCatalog(){let k=document.getElementById('i_kind').value;if(k=='doller'||k=='dvs'){document.getElementById('cat').textContent='货币直接填数量';return}
 let d=await api('/gm/api/catalog?kind='+k+'&q='+encodeURIComponent(document.getElementById('i_q').value));
 document.getElementById('cat').innerHTML=d.results.map(r=>`<button onclick="document.getElementById('i_id').value=${r.id}">${r.id} ${r.name} ★${r.rarity}</button>`).join(' ')}
function addItem(){let k=document.getElementById('i_kind').value;let id=+document.getElementById('i_id').value||0;let q=+document.getElementById('i_qty').value||1;
 cart.push({kind:k,id:id,qty:q});document.getElementById('cart').textContent=JSON.stringify(cart)}
async function sendMail(){let u=document.getElementById('m_uuid').value;if(!confirm('确认发给 '+u+' ?'))return;
 let d=await api('/gm/api/mail','POST',{uuid:u,title:document.getElementById('m_title').value,description:document.getElementById('m_desc').value,expire_days:+document.getElementById('m_days').value,items:cart});
 document.getElementById('mailres').textContent=JSON.stringify(d);cart=[];document.getElementById('cart').textContent=''}
async function loadPools(){let d=await api('/gm/api/gacha/pools');document.getElementById('pools').textContent='世界池 '+d.world.length+' 个，装备池 '+d.equipment.length+' 个，全部开启'}
async function testDraw(){let d=await api('/gm/api/gacha/test','POST',{uuid:document.getElementById('g_uuid').value,count:+document.getElementById('g_n').value});
 document.getElementById('gres').textContent=JSON.stringify(d)}
async function postAnnounce(){let d=await api('/gm/api/announcements','POST',{title:document.getElementById('a_title').value,body:document.getElementById('a_body').value});document.getElementById('ares').textContent=JSON.stringify(d);loadAnnounce()}
async function loadAnnounce(){let d=await api('/gm/api/announcements');document.getElementById('alist').innerHTML=d.announcements.map(a=>`<div>#${a.id} ${a.valid?'':'[已删]'} ${a.title} <button onclick="delAnnounce(${a.id})">删除</button></div>`).join('')}
async function delAnnounce(id){await api('/gm/api/announcements/'+id+'/delete','POST',{});loadAnnounce()}
async function loadAudit(){let d=await api('/gm/api/audit');document.getElementById('audit').textContent=d.audit.map(a=>a.ts+' '+a.action+' '+a.detail).join('\\n')}
</script></body></html>"""


if __name__ == "__main__":
    token_file = os.path.join(DATA, "gm_admin_token.txt")
    if not os.path.exists(token_file):
        with open(token_file, "w") as f:
            f.write(secrets.token_hex(24))
        os.chmod(token_file, 0o600)
    print(f"AnotherEidos server on :{PORT}, units={len(UNITS)} housings={len(HOUSINGS)}", flush=True)
    tls_port = int(os.environ.get("AE_TLS_PORT", "0"))
    cert = os.environ.get("AE_TLS_CERT", "")
    key = os.environ.get("AE_TLS_KEY", "")
    if tls_port and cert and key:
        import ssl
        import threading

        def serve_tls():
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(cert, key)
            srv = ThreadingHTTPServer(("0.0.0.0", tls_port), Handler)
            srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
            print(f"TLS on :{tls_port}", flush=True)
            srv.serve_forever()

        threading.Thread(target=serve_tls, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
