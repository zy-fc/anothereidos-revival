#!/usr/bin/env python3
"""Protocol contract test for the AnotherEidos private server.

Runs server/app.py in an isolated temp dir (fresh SQLite, symlinked master)
and simulates a client: login -> check_exist_user -> join -> master ->
home -> item -> party (get/update/get) -> quest list -> battle start/end
-> quest list -> wgacha list/execute -> mail list.
Response shapes asserted against cpp2il_out/cs/DiffableCs ApiResponse* fields.
Writes server/tests/contract-result.json; exit 1 on any failure.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 18088
ROOT = f"http://127.0.0.1:{PORT}"
results = []


def check(name, cond, detail=""):
    results.append({"name": name, "pass": bool(cond), "detail": str(detail)[:300]})
    print(("PASS " if cond else "FAIL ") + name + (f" :: {detail}" if detail and not cond else ""))


def call(path, body=None, token=None):
    req = urllib.request.Request(
        ROOT + path,
        data=json.dumps(body or {}).encode() if body is not None else None,
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": "ANADOS/5.21.0 test", **({"API-TOKEN": token} if token else {})},
        method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=30) as r:
        resp = json.loads(r.read())
    # Wire ret must be a JSON object (typed ApiResponse*Base.ret), never a
    # JSON string: a string leaves the client's typed ret null (quest
    # callback NRE, empty party dict, player values lost).
    if isinstance(resp.get("ret"), str):
        check(f"ret is object not string ({path})", False, resp["ret"][:200])
        resp["ret"] = json.loads(resp["ret"])
    return resp


def call_err(path, body):
    try:
        return 200, call(path, body)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def register(email, pw):
    # No auth_config.json in test tmp => Cap/PocketBase disabled, local mode.
    return call("/register", {"email": email, "password": pw, "cap_token": "test"})


def envelope(name, resp, ret_keys=None):
    ok = set(resp) >= {"status", "player", "ret"} and resp["status"]["status"] == 200
    if ret_keys is not None:
        ok = ok and isinstance(resp["ret"], dict) and set(resp["ret"]) >= set(ret_keys)
    check(name, ok, json.dumps(resp)[:300])
    return resp


def main():
    tmp = tempfile.mkdtemp(prefix="ae-contract-")
    shutil.copy(os.path.join(BASE, "app.py"), os.path.join(tmp, "app.py"))
    try:
        os.symlink(os.path.join(BASE, "master-bundle.json"), os.path.join(tmp, "master-bundle.json"))
    except OSError:
        # Windows without Developer Mode / admin: hard links and symlinks
        # to another drive fail, so fall back to a plain 11 MB copy.
        shutil.copyfile(os.path.join(BASE, "master-bundle.json"), os.path.join(tmp, "master-bundle.json"))
    env = {**os.environ, "AE_PORT": str(PORT)}
    proc = subprocess.Popen([sys.executable, "app.py"], cwd=tmp, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(50):
            try:
                call("/api/applist", {})
                break
            except Exception:
                time.sleep(0.2)
        _code, _err = call_err("/api/login", {"email": "nobody@test.local", "password": "whatever1"})
        check("unregistered login rejected with register hint",
              _code == 400 and "/register" in _err.get("error", ""), (_code, _err))
        _code, _err = call_err("/register", {"email": "bad-email", "password": "123456",
                                             "cap_token": "x"})
        check("register bad email rejected", _code == 400, (_code, _err))
        _code, _err = call_err("/register", {"email": "cap@test.local", "password": "123",
                                             "cap_token": "x"})
        check("register short password rejected", _code == 400, (_code, _err))
        register("contract@test.local", "contract-pw")
        _code, _err = call_err("/register", {"email": "CONTRACT@test.local", "password": "contract-pw",
                                             "cap_token": "test"})
        check("register duplicate email rejected (case-insensitive)", _code == 400, (_code, _err))
        login = call("/api/login", {"email": "contract@test.local", "password": "contract-pw"})
        check("login token", bool(login.get("token")), login)
        habbit = login["token"]
        chk = envelope("check_exist_user", call("/apiext/check_exist_user", {"habbit_token": habbit}), ["uuid"])
        check("check_exist_user allocates uuid for new account (client SetUUID source)",
              bool(chk["ret"]["uuid"]), chk["ret"])
        join = envelope("join", call("/api/join", {"uuid": "", "lang": "zh", "habbit_token": habbit}),
                        ["items", "login_bonus_doller", "login_sheets", "distribution_units"])
        uuid, token = join["player"]["uuid"], join["player"]["token"]
        check("join player uuid/token", bool(uuid and token), join["player"])
        player_keys = {"uuid", "token", "name", "hero_name", "level", "exp", "stamina",
                       "recovery_time", "doller", "dvs", "partner_id", "supporter_id",
                       "players_comment", "last_login", "created_at", "pieceCoin"}
        check("player shape (ApiResponsePlayer)", set(join["player"]) >= player_keys, join["player"].keys())
        check("join hero_name non-empty default",
              bool(join["player"]["hero_name"])
              and join["player"]["hero_name"] == join["player"]["name"], join["player"])
        check("join partner/supporter defaults set",
              int(join["player"]["partner_id"]) > 0 and int(join["player"]["supporter_id"]) > 0
              and join["player"]["partner_rank"] >= 1, join["player"])
        check("check_exist_user player is full object (not {} wipe)",
              chk["player"].get("uuid") == chk["ret"]["uuid"]
              and chk["player"].get("doller", 0) > 0, chk["player"])
        # recovery_time is epoch milliseconds (client updateStamina:
        # (serverTimeMs - recovery_time)//360000 added to stamina).
        _now_ms = int(time.time() * 1000)
        check("player recovery_time is epoch ms",
              abs(int(join["player"]["recovery_time"]) - _now_ms) < 120_000,
              (int(join["player"]["recovery_time"]), _now_ms))
        check("join ret is object with login_sheets list",
              isinstance(join["ret"], dict) and isinstance(join["ret"]["login_sheets"], list),
              type(join["ret"]))

        master = envelope("master/bundle", call("/master/bundle", {"groups": [1001]}, token),
                          ["master_units", "master_chapters", "master_world_gacha_housings"])
        check("master counts", len(master["ret"]["master_units"]) == 403
              and len(master["ret"]["master_chapters"]) == 1318,
              (len(master["ret"]["master_units"]), len(master["ret"]["master_chapters"])))
        chapter_id = master["ret"]["master_chapters"][0]["id"]

        envelope("home", call(f"/api/player/{uuid}/home", {}, token), ["give_delayed_items"])
        envelope("item", call(f"/api/player/{uuid}/item", {}, token), ["items"])

        party = envelope("party get", call(f"/api/player/{uuid}/party", None, token), ["parties"])
        # unit_list / partner_id / supporter_id are UnitIDs (master
        # unit_id), not player_units row ids: the client feeds the CSV
        # to IntArrayToUnitIDs and UIParty dies on a miss (black screen).
        starter_rows = [u["unit_id"] for u in sorted(
            (u for u in call(f"/api/player/{uuid}/unit", None, token)["ret"]["units"]
             if u["unit_id"] in (1, 2, 3, 4, 5)), key=lambda u: u["unit_id"])]
        default_party = next((x for x in party["ret"]["parties"] if x["number"] == 1), None)
        check("default party number=1 with starter UnitIDs CSV (official shape)",
              default_party is not None
              and default_party["unit_list"]
              == ",".join(str(i) for i in starter_rows),
              party["ret"])
        _parties = party["ret"]["parties"]
        check("party get returns 4 slots, official shape",
              [x["number"] for x in _parties] == [1, 2, 3, 4]
              and all(x["name"] for x in _parties)
              and all(x["unit_list"] and "0" not in x["unit_list"].split(",") for x in _parties)
              and all(x["equipment_list"] == "" for x in _parties),
              _parties)
        check("partner/supporter = first starter UnitID",
              int(join["player"]["partner_id"]) == starter_rows[0]
              and int(join["player"]["supporter_id"]) == starter_rows[0],
              (int(join["player"]["partner_id"]), starter_rows))
        units_now = call(f"/api/player/{uuid}/unit", None, token)["ret"]["units"]
        art_ids = {a["art_set_id"] for a in master["ret"]["master_unit_arts"]}
        check("unit art_set_id real (non-zero, in master_unit_arts) + skill_levels parseable",
              all(u["art_set_id"] in art_ids for u in units_now)
              and all(len(u["skill_levels"].split(",")) == 3
                      and all(p.lstrip("-").isdigit() for p in u["skill_levels"].split(","))
                      for u in units_now),
              [(u["unit_id"], u["art_set_id"], u["skill_levels"]) for u in units_now])
        call(f"/api/player/{uuid}/party",
             {"parties": [{"number": 1, "name": "contract", "unit_list": "1,2",
                           "equipment_list": "4,5"}]}, token)
        party2 = call(f"/api/player/{uuid}/party", None, token)
        check("party update persisted",
              party2["ret"]["parties"][0]["name"] == "contract"
              and party2["ret"]["parties"][0]["unit_list"] == "1,2", party2["ret"])

        qlist = envelope("quest list", call(f"/api/player/{uuid}/quest", None, token), ["quests"])
        qmap = {q["chapter_id"]: q["status"] for q in qlist["ret"]["quests"]}
        check("quest list includes unlocked first stage 1000001 as OPEN=2",
              qmap.get(1000001) == 2, qmap.get(1000001))
        check("quest list keeps locked stage 1001001 out before 1000001 cleared",
              1001001 not in qmap, qmap.get(1001001))
        empty_uuid_q = call("/api/player//quest", None, token)
        check("empty-uuid quest call resolves via API-TOKEN",
              empty_uuid_q["status"]["status"] == 200
              and any(q["chapter_id"] == 1000001 for q in empty_uuid_q["ret"]["quests"]),
              empty_uuid_q)
        start = envelope("battle start", call(
            f"/api/player/{uuid}/quest/start",
            {"data": {"chapter_id": chapter_id, "party_num": 0, "supporter_player_uuid": "",
                      "supporter_unit_id": 0, "star4_challenge": 0}}, token), ["quest"])
        check("battle start quest shape",
              start["ret"]["quest"][0]["chapter_id"] == chapter_id, start["ret"])
        check("quest start status OPEN=2 (StageStatus enum)",
              start["ret"]["quest"][0]["status"] == 2, start["ret"]["quest"])
        dvs_before = int(join["player"]["dvs"])
        end = envelope("battle end", call(
            f"/api/player/{uuid}/quest/end",
            {"data": {"chapter_id": chapter_id, "win_flag": 1, "damage_flag": 0,
                      "dead_flag": 0, "party_num": 0, "item_id": 0, "count": 1}}, token),
            ["quest", "units", "items", "reward_details", "new_units"])
        check("battle end 3 stars -> status STAR3=5", end["ret"]["quest"]["status"] == 5,
              end["ret"]["quest"])
        check("battle end reward_details keys",
              set(end["ret"]["reward_details"]) == {"normal", "rare", "anyone", "s2", "s3",
                                                    "first", "first_s3", "first_s4", "lottery_ticket"},
              end["ret"]["reward_details"].keys())
        q2 = call(f"/api/player/{uuid}/quest", None, token)
        check("quest progress persisted",
              any(q["chapter_id"] == chapter_id and q["status"] == 5 for q in q2["ret"]["quests"]),
              q2["ret"])

        wlist = envelope("wgacha list", call(f"/api/player/{uuid}/wgacha/list", {}, token),
                         ["groups", "infos"])
        wgroups = wlist["ret"]["groups"]
        by_housing = {}
        for g in wgroups:
            by_housing.setdefault(g["detail"]["housing_id"], []).append(g)
        check("wgacha list ships x1+x10 detail per housing (568 groups)",
              len(wgroups) == 568 and len(by_housing) == 284
              and all(sorted(x["detail"]["lottery_count"] for x in v) == [1, 10]
                      and sorted(x["detail"]["detail_number"] for x in v) == [1, 2]
                      for v in by_housing.values()),
              (len(wgroups), len(by_housing)))
        # Client pairing simulation: filter Premium, sort by
        # (sort_id, housing_id, lottery_count), pair adjacent same housing.
        prem = sorted((g for g in wgroups if g["detail"]["gacha_type"] == "Premium"),
                      key=lambda g: (g["detail"]["sort_id"], g["detail"]["housing_id"],
                                     g["detail"]["lottery_count"]))
        paired, i = 0, 0
        while i < len(prem):
            if i + 1 < len(prem) and prem[i]["detail"]["housing_id"] == prem[i + 1]["detail"]["housing_id"]:
                paired += 1
                i += 2
            else:
                i += 1
        check("wgacha Premium x1/x10 client pairing (257 pairs, 0 unpaired)",
              paired == 257 and len(prem) == 514, (paired, len(prem)))
        catalog_keys = set()
        _ck = os.path.join(BASE, "..", "docs", "catalog-keys.txt")
        if os.path.exists(_ck):
            catalog_keys = {ln.strip() for ln in open(_ck, encoding="utf-8", errors="ignore")}
        check("wgacha banners resolve in catalog (banner+_JP/_EN/_TC.png)",
              bool(catalog_keys) and all(
                  "." not in g["detail"]["banner"]
                  and all(g["detail"]["banner"] + s in catalog_keys
                          for s in ("_JP.png", "_EN.png", "_TC.png"))
                  for g in wgroups),
              [g["detail"]["banner"] for g in wgroups[:5]])
        x10_group = next(g for g in wgroups if g["detail"]["lottery_count"] == 10)
        gacha = envelope("wgacha execute", call(
            f"/api/player/{uuid}/wgacha/execute",
            {"group_id": x10_group["id"], "detail_number": 2, "cost_type": "STONE"}, token),
            ["Winning_ids", "units", "items", "gacha_infos", "bonus_items", "next_detail"])
        check("wgacha 10 draws", len(gacha["ret"]["Winning_ids"]) == 10
              and len(gacha["ret"]["units"]) == 10, gacha["ret"]["Winning_ids"])
        try:
            bad = call(f"/api/player/{uuid}/wgacha/execute",
                       {"group_id": 0, "detail_number": 0, "cost_type": "STONE"}, token)
            check("wgacha unknown group rejected", bad["status"]["status"] != 200, bad["status"])
        except urllib.error.HTTPError as e:
            check("wgacha unknown group rejected", e.code == 400, e.code)
        unit_keys = {"id", "unit_id", "art_set_id", "like", "exp", "bonds", "possession",
                     "promotion_num", "limit_break_num", "skill_levels", "favorite",
                     "like_status", "created_at"}
        check("unit shape (ApiResponseUnitData)",
              set(gacha["ret"]["units"][0]) >= unit_keys, gacha["ret"]["units"][0].keys())
        envelope("mail list", call(f"/api/player/{uuid}/mail/list", {}, token), ["mails"])
        envelope("friend", call(f"/api/player/{uuid}/friend", {}, token), ["friends"])
        envelope("product", call(f"/api/player/{uuid}/product", {}, token),
                 ["products", "subscription_info", "shops"])
        envelope("unit exstills", call(f"/api/player/{uuid}/unit/exstills", {}, token),
                 ["unit_exstills"])
        envelope("equipment exstills", call(f"/api/player/{uuid}/equipment/exstills", {}, token),
                 ["equipment_exstills"])
        exp = envelope("unit exp_up", call(
            f"/api/player/{uuid}/unit/exp_up",
            {"data": [{"id": gacha["ret"]["units"][0]["id"],
                       "use_items": [{"item_id": 999999, "qty": 1}]}]}, token),
            ["units", "items"])
        check("unit exp_up returns unit", len(exp["ret"]["units"]) == 1, exp["ret"])

        # ---- 2026-12-21 bug-scan additions ----
        units = envelope("unit list", call(f"/api/player/{uuid}/unit", None, token), ["units"])
        check("unit list non-empty (starter+gacha)", len(units["ret"]["units"]) >= 5,
              len(units["ret"]["units"]))
        equips = envelope("equipment list", call(f"/api/player/{uuid}/equipment", {}, token),
                          ["equipments"])
        upd = call(f"/api/player/{uuid}", {"name": "contract-name", "hero_name": "hero",
                                           "players_comment": "hi", "bg_image": 3}, token)
        check("player root update persisted",
              upd["player"]["name"] == "contract-name" and upd["player"]["bg_image"] == 3,
              upd["player"])
        chapter2 = master["ret"]["master_chapters"][1]["id"]
        call(f"/api/player/{uuid}/quest/start",
             {"data": {"chapter_id": chapter2, "party_num": 0, "supporter_player_uuid": "",
                       "supporter_unit_id": 0, "star4_challenge": 0}}, token)
        fin = envelope("quest/finish (real client path)", call(
            f"/api/player/{uuid}/quest/finish",
            {"data": {"chapter_id": chapter2, "win_flag": 1, "damage_flag": 1,
                      "dead_flag": 0, "party_num": 0, "item_id": 0, "count": 1}}, token),
            ["quest", "units", "items", "reward_details", "new_units"])
        check("quest/finish 2 stars -> status STAR2=4 and supporter uuid is string",
              fin["ret"]["quest"]["status"] == 4
              and isinstance(fin["ret"]["quest"]["supporter_player_uuid"], str), fin["ret"]["quest"])
        # finish response shape the client callback consumes: quest object
        # with int chapter_id/status, reward_details with all 9 buckets of
        # {item_id,qty}, items with ApiResponseItemData fields.
        _fq = fin["ret"]["quest"]
        _rd = fin["ret"]["reward_details"]
        check("quest/finish shape: quest ints + reward_details buckets + item fields",
              isinstance(_fq["chapter_id"], int) and isinstance(_fq["status"], int)
              and isinstance(_fq["supporter_unit_id"], int) and isinstance(_fq["unit_list"], str)
              and set(_rd) == {"normal", "rare", "anyone", "s2", "s3", "first",
                               "first_s3", "first_s4", "lottery_ticket"}
              and all(set(d) == {"item_id", "qty"} for v in _rd.values() for d in v)
              and all(set(i) == {"id", "item_id", "expiring", "qty"} for i in fin["ret"]["items"]),
              fin["ret"])
        # after clearing chapter2, its successor must be listed as OPEN=2
        # (client chapter buttons only enable at status>=2)
        _succ = next(c["id"] for c in master["ret"]["master_chapters"]
                     if c.get("clear_open_stage_id") == chapter2)
        _qmap2 = {q["chapter_id"]: q["status"] for q in
                  call(f"/api/player/{uuid}/quest", None, token)["ret"]["quests"]}
        check("successor stage listed OPEN=2 after clear",
              _qmap2.get(_succ) == 2, {_succ: _qmap2.get(_succ)})
        # losing / re-entering a cleared stage never downgrades status
        call(f"/api/player/{uuid}/quest/start",
             {"data": {"chapter_id": chapter_id, "party_num": 1, "supporter_player_uuid": "",
                       "supporter_unit_id": 0, "star4_challenge": 0}}, token)
        lose = call(f"/api/player/{uuid}/quest/finish",
                    {"data": {"chapter_id": chapter_id, "win_flag": 0, "damage_flag": 1,
                              "dead_flag": 1, "party_num": 1, "item_id": 0, "count": 1}}, token)
        check("cleared stage status not downgraded by loss",
              lose["ret"]["quest"]["status"] == 5, lose["ret"]["quest"])
        envelope("wgacha counts", call(f"/api/player/{uuid}/wgacha", {}, token), ["infos"])
        elist = envelope("equipment_gacha list", call(f"/api/player/{uuid}/equipment_gacha/list", {}, token),
                         ["groups"])
        check("equipment_gacha list ships x1+x10 per housing (40 groups, banners resolve)",
              len(elist["ret"]["groups"]) == 40
              and all(g["detail"]["banner"] + "_JP.png" in catalog_keys
                      for g in elist["ret"]["groups"]),
              len(elist["ret"]["groups"]))
        eg = envelope("equipment_gacha execute", call(
            f"/api/player/{uuid}/equipment_gacha/execute",
            {"group_id": 2000, "detail_number": 2}, token),
            ["Winning_ids", "equipments", "items", "bonus_items", "piece_coins", "effect_params"])
        check("equipment gacha 10 draws with objects",
              len(eg["ret"]["Winning_ids"]) == 10 and len(eg["ret"]["equipments"]) == 10
              and "master_equipment_id" in eg["ret"]["equipments"][0], eg["ret"]["Winning_ids"])
        eexp = envelope("equipment exp_up", call(
            f"/api/player/{uuid}/equipment/exp_up",
            {"data": [{"id": eg["ret"]["equipments"][0]["id"],
                       "use_items": [{"item_id": 999999, "qty": 1}]}]}, token),
            ["equipments", "items"])
        check("equipment exp_up returns equipment", len(eexp["ret"]["equipments"]) == 1, eexp["ret"])
        # GM mail round-trip
        gm_tok = open(os.path.join(tmp, "data", "gm_admin_token.txt")).read().strip()
        req = urllib.request.Request(
            ROOT + "/gm/api/mail",
            data=json.dumps({"uuid": uuid, "title": "contract", "description": "",
                             "items": [{"kind": "dvs", "id": 1, "qty": 7}]}).encode(),
            headers={"Content-Type": "application/json", "X-GM-TOKEN": gm_tok}, method="POST")
        mail_res = json.loads(urllib.request.urlopen(req, timeout=30).read())
        check("gm mail send", mail_res.get("ok") is True, mail_res)
        mails = call(f"/api/player/{uuid}/mail/list", {}, token)["ret"]["mails"]
        check("mail list shows gm mail", len(mails) == 1 and mails[0]["items"][0]["qty"] == 7, mails)
        dvs0 = int(call(f"/api/player/{uuid}/home", {}, token)["player"]["dvs"])
        recv = envelope("mail recieve", call(f"/api/player/{uuid}/mail/recieve",
                                             {"ids": [mails[0]["id"]]}, token), ["items"])
        dvs1 = int(call(f"/api/player/{uuid}/home", {}, token)["player"]["dvs"])
        check("mail recieve grants dvs", dvs1 == dvs0 + 7, (dvs0, dvs1))
        # auth + robustness
        try:
            call(f"/api/player/{uuid}/home", {}, "wrong-token")
            check("bad token rejected", False, "no HTTPError")
        except urllib.error.HTTPError as e:
            check("bad token rejected", e.code == 401, e.code)
        hb = urllib.request.urlopen(ROOT + "/download/addressable/index.html", timeout=30)
        check("heartbeat 200", hb.status == 200, hb.status)
        req = urllib.request.Request(
            ROOT + "/master/bundle", data=b'{"groups":[1001]}',
            headers={"Content-Type": "application/json", "Accept-Encoding": "gzip",
                     "API-TOKEN": token, "User-Agent": "ANADOS/5.21.0 test"}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            check("master gzip", r.headers.get("Content-Encoding") == "gzip"
                  and len(raw) < 2_000_000, (r.headers.get("Content-Encoding"), len(raw)))
        # create endpoint with a fresh account
        register("contract2@test.local", "pw2-pw2")
        login2 = call("/api/login", {"email": "contract2@test.local", "password": "pw2-pw2"})
        created = envelope("player/create", call(
            "/api/player/create", {"name": "newbie", "habbit_token": login2["token"]}),
            ["units", "parties"])
        check("create grants starter units", len(created["ret"]["units"]) >= 1, created["ret"])
        check("create hero_name/partner defaults + party unit_list filled",
              created["player"]["hero_name"] == "newbie"
              and int(created["player"]["partner_id"]) > 0
              and created["ret"]["parties"][0]["number"] == 1
              and bool(created["ret"]["parties"][0]["unit_list"]), created)
        # old player with empty defaults gets them backfilled on next join,
        # without overwriting a custom party the player set themselves
        import sqlite3 as _sq
        _db = _sq.connect(os.path.join(tmp, "data", "ae.db"), timeout=30)
        _db.execute("UPDATE players SET hero_name='', partner_id=0, supporter_id=0 WHERE uuid=?",
                    (uuid,))
        _db.execute("DELETE FROM parties WHERE uuid=?", (uuid,))
        _db.commit()
        _db.close()
        login3 = call("/api/login", {"email": "contract@test.local", "password": "contract-pw"})
        join3 = call("/api/join", {"uuid": uuid, "lang": "zh", "habbit_token": login3["token"]})
        token = join3["player"]["token"]
        party3 = call(f"/api/player/{uuid}/party", None, token)["ret"]["parties"]
        check("old player defaults backfilled on join",
              bool(join3["player"]["hero_name"]) and int(join3["player"]["partner_id"]) > 0
              and int(join3["player"]["supporter_id"]) > 0
              and party3[0]["number"] == 1 and bool(party3[0]["unit_list"]),
              (join3["player"], party3))
        call(f"/api/player/{uuid}/party",
             {"parties": [{"number": 1, "name": "mine", "unit_list": "2,1",
                           "equipment_list": ""}]}, token)
        login4 = call("/api/login", {"email": "contract@test.local", "password": "contract-pw"})
        join4 = call("/api/join", {"uuid": uuid, "lang": "zh", "habbit_token": login4["token"]})
        token = join4["player"]["token"]
        party4 = call(f"/api/player/{uuid}/party", None, token)["ret"]["parties"]
        check("custom party not overwritten by backfill",
              party4[0]["name"] == "mine" and party4[0]["unit_list"] == "2,1", party4)
        # account owning only non-starter units still gets partner default
        _db = _sq.connect(os.path.join(tmp, "data", "ae.db"), timeout=30)
        _db.execute("DELETE FROM player_units WHERE uuid=? AND unit_id IN (1,2,3,4,5)", (uuid,))
        _db.execute("UPDATE players SET partner_id=0, supporter_id=0 WHERE uuid=?", (uuid,))
        _first = _db.execute("SELECT unit_id FROM player_units WHERE uuid=? ORDER BY id LIMIT 1",
                             (uuid,)).fetchone()[0]
        _db.commit()
        _db.close()
        login5 = call("/api/login", {"email": "contract@test.local", "password": "contract-pw"})
        join5 = call("/api/join", {"uuid": uuid, "lang": "zh", "habbit_token": login5["token"]})
        token = join5["player"]["token"]
        check("partner fallback to first owned unit row",
              int(join5["player"]["partner_id"]) == _first
              and int(join5["player"]["supporter_id"]) == _first,
              (int(join5["player"]["partner_id"]), _first))
        # legacy quest status migration: old builds stored 0=started,
        # 1/2/3=stars; startup must map to StageStatus 2/3/4/5 exactly once
        proc.terminate()
        proc.wait(timeout=5)
        _db = _sq.connect(os.path.join(tmp, "data", "ae.db"), timeout=30)
        _db.execute("DELETE FROM quest_progress WHERE uuid=?", (uuid,))
        for _cid, _st in ((1000001, 0), (1001001, 1), (1001101, 2), (1002001, 3)):
            _db.execute("INSERT INTO quest_progress(uuid,chapter_id,status) VALUES(?,?,?)",
                        (uuid, _cid, _st))
        _db.execute("PRAGMA user_version=0")
        _db.commit()
        _db.close()
        for _round in (1, 2):
            proc = subprocess.Popen([sys.executable, "app.py"], cwd=tmp, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for _ in range(50):
                try:
                    call("/api/applist", {})
                    break
                except Exception:
                    time.sleep(0.2)
            _login = call("/api/login", {"email": "contract@test.local", "password": "contract-pw"})
            _join = call("/api/join", {"uuid": uuid, "lang": "zh", "habbit_token": _login["token"]})
            token = _join["player"]["token"]
            _quests = {q["chapter_id"]: q["status"] for q in
                       call(f"/api/player/{uuid}/quest", None, token)["ret"]["quests"]}
            check(f"legacy quest status migration round {_round}",
                  all(_quests.get(_c) == _s for _c, _s in
                      {1000001: 2, 1001001: 3, 1001101: 4, 1002001: 5}.items())
                  and _quests.get(1002002) == 2, _quests)
            if _round == 1:
                proc.terminate()
                proc.wait(timeout=5)
        # piece shop / exchange / gallery / likability (2026-12-21 patrol)
        home_ps = call(f"/api/player/{uuid}/home", {}, token)
        coins = {c["rarity"]: c["current_amount"] for c in home_ps["player"]["pieceCoin"]}
        check("player pieceCoin seeded (rarity 4/5/6)",
              set(coins) == {4, 5, 6} and all(v >= 100 for v in coins.values()), coins)
        shops = envelope("piece_shops", call(f"/api/player/{uuid}/piece_shops", {}, token),
                         ["piece_shops"])["ret"]["piece_shops"]
        shop1 = next((s for s in shops if s["id"] == 1), None)
        check("piece_shops lists master shops with remain",
              len(shops) >= 160 and shop1 and shop1["remain"] == 1, (len(shops), shop1))
        doller_before = home_ps["player"]["doller"]
        buy = envelope("piece_shops/buy", call(
            f"/api/player/{uuid}/piece_shops/buy",
            {"master_piece_shop_id": 1, "count": 1}, token),
            ["pieceCoins", "items", "units", "equipments", "receivedItems"])
        coins_after = {c["rarity"]: c["current_amount"] for c in buy["ret"]["pieceCoins"]}
        check("piece shop buy spends bronze ether and grants doller",
              coins_after[4] == coins[4] - 5
              and any(r["item_id"] == 3 and r["qty"] == 20000 for r in buy["ret"]["receivedItems"])
              and call(f"/api/player/{uuid}/home", {}, token)["player"]["doller"] == doller_before + 20000, buy["ret"])
        shops2 = call(f"/api/player/{uuid}/piece_shops", {}, token)["ret"]["piece_shops"]
        check("piece shop remain decrements to 0",
              next(s for s in shops2 if s["id"] == 1)["remain"] == 0, shops2[:3])
        try:
            call(f"/api/player/{uuid}/piece_shops/buy", {"master_piece_shop_id": 1, "count": 1}, token)
            check("piece shop buy beyond max_count rejected", False, "no error")
        except Exception:
            check("piece shop buy beyond max_count rejected", True)
        exinfo = envelope("exchange_info", call(f"/api/player/{uuid}/exchange_info", {}, token),
                          ["item_exchanges"])["ret"]["item_exchanges"]
        check("exchange_info lists master exchanges",
              len(exinfo) == 1791 and all(set(e) >= {"id", "event_id", "sort", "exchanged_count"} for e in exinfo[:5]),
              len(exinfo))
        _db = _sq.connect(os.path.join(tmp, "data", "ae.db"), timeout=30)
        _db.execute("INSERT INTO player_items(uuid,item_id,qty) VALUES(?,?,100) "
                    "ON CONFLICT(uuid,item_id) DO UPDATE SET qty=100", (uuid, 10000))
        _db.execute("INSERT INTO player_items(uuid,item_id,qty) VALUES(?,?,3) "
                    "ON CONFLICT(uuid,item_id) DO UPDATE SET qty=3", (uuid, 126001))
        _db.commit()
        _db.close()
        exdo = envelope("exchange/do", call(f"/api/player/{uuid}/exchange/do",
                        {"data": {"event_id": 1, "sort": 3, "count": 2}}, token),
                        ["pieceCoins", "items", "units", "equipments", "receivedItems"])
        exinfo2 = call(f"/api/player/{uuid}/exchange_info", {}, token)["ret"]["item_exchanges"]
        check("exchange/do grants reward and tracks count",
              any(r["item_id"] == 40003 and r["qty"] == 2 for r in exdo["ret"]["receivedItems"])
              and next(e for e in exinfo2 if e["event_id"] == 1 and e["sort"] == 3)["exchanged_count"] == 2,
              exdo["ret"])
        gal = envelope("gallery", call(f"/api/player/{uuid}/gallery", {}, token),
                       ["galleries"])["ret"]["galleries"]
        check("gallery unlocks owned-unit galleries",
              len(gal) > 0 and all(isinstance(g, int) for g in gal), gal[:5])
        unit_rows = call(f"/api/player/{uuid}/unit", None, token)["ret"]["units"]
        like_before = unit_rows[0]["like"]
        like_resp = envelope("unit/enhance_likability2", call(
            f"/api/player/{uuid}/unit/enhance_likability2",
            {"data": [{"id": unit_rows[0]["id"],
                       "use_items": [{"item_id": 126001, "qty": 2}]}]}, token),
            ["units", "items"])
        check("likability gift consumes item and raises like",
              like_resp["ret"]["units"][0]["like"] == min(100, like_before + 8)
              and like_resp["ret"]["items"][0]["qty"] == 1, like_resp["ret"])
        # ---- growth systems (P1) via the real cid-embedded client paths ----
        _mret = master["ret"]
        _srow = next(r for r in _mret["master_skill_level_up"] if r["class_id"] == 5 and r["rarity"] == 3)
        _em_pick = next(e for e in _mret["master_equipments"] if (e.get("max_skill_level") or 0) >= 3)
        _esrow = next(r for r in _mret["master_equipment_skill_level_ups"]
                      if r["id"] == _em_pick["master_equipment_skill_levelup_id"])
        _prow = next(r for r in _mret["master_unit_promotions"] if r["id"] == 311)
        _lb1 = next(r for r in _mret["master_unit_limit_breaks"] if r["limit_break_num"] == 1)
        _seed = {6: 100, 30005: 1, 60000: 99}
        for _r in (_srow, _esrow):
            for _k in range(1, 7):
                _iid = _r.get(f"level2_item_id_{_k}")
                if _iid:
                    _seed[int(_iid)] = 99
        _db = _sq.connect(os.path.join(tmp, "data", "ae.db"), timeout=30)
        _db.execute("INSERT INTO player_units(uuid,unit_id,possession,created_at) VALUES(?,?,1,'2026-12-22 00:00:00')",
                    (uuid, 3001))
        _db.execute("INSERT INTO player_equipments(uuid,master_equipment_id) VALUES(?,?)", (uuid, _em_pick["id"]))
        _db.execute("INSERT INTO player_equipments(uuid,master_equipment_id) VALUES(?,?)", (uuid, _em_pick["id"]))
        for _iid, _qty in _seed.items():
            _db.execute("INSERT INTO player_items(uuid,item_id,qty) VALUES(?,?,?) "
                        "ON CONFLICT(uuid,item_id) DO UPDATE SET qty=?", (uuid, _iid, _qty, _qty))
        _db.commit()
        _grow_unit_id = _db.execute("SELECT id FROM player_units WHERE uuid=? AND unit_id=3001", (uuid,)).fetchone()[0]
        _grow_equip_id = _db.execute("SELECT MIN(id) FROM player_equipments WHERE uuid=? AND master_equipment_id=?",
                                     (uuid, _em_pick["id"])).fetchone()[0]
        _db.close()
        _doller0 = call(f"/api/player/{uuid}/home", {}, token)["player"]["doller"]
        lb = envelope("unit/{cid}/break_limit", call(
            f"/api/player/{uuid}/unit/{_grow_unit_id}/break_limit",
            {"data": {"use_items": [{"item_id": 60000, "qty": 1}]}}, token),
            ["units", "items", "win"])
        check("break_limit wins at prob 1, raises limit_break_num, charges doller",
              lb["ret"]["win"] is True and lb["ret"]["units"][0]["limit_break_num"] == 1
              and call(f"/api/player/{uuid}/home", {}, token)["player"]["doller"] == _doller0 - _lb1["doller_s3"], lb["ret"])
        pr = envelope("unit/{cid}/promote", call(
            f"/api/player/{uuid}/unit/{_grow_unit_id}/promote", {"promote": [1]}, token),
            ["units", "items"])
        check("promote raises promotion_num and spends master materials",
              pr["ret"]["units"][0]["promotion_num"] == 1
              and any(i["item_id"] == 6 and i["qty"] == 100 - _prow["need_num_1"] for i in pr["ret"]["items"]),
              pr["ret"])
        def _bal(iid):
            items = call(f"/api/player/{uuid}/item", None, token)["ret"]["items"]
            return next((i["qty"] for i in items if i["item_id"] == iid), 0)

        _sk_bal0 = _bal(_srow["level2_item_id_1"])
        sk = envelope("unit/{cid}/enhance_skill", call(
            f"/api/player/{uuid}/unit/{_grow_unit_id}/enhance_skill",
            {"enhance_skill_levels": [1, 0, 0]}, token), ["units", "items"])
        check("enhance_skill raises skill 1 to level 2 and spends skill books",
              sk["ret"]["units"][0]["skill_levels"] == "2,1,1"
              and any(i["item_id"] == _srow["level2_item_id_1"]
                      and i["qty"] == _sk_bal0 - _srow["level2_item_num_1"] for i in sk["ret"]["items"]),
              sk["ret"])
        try:
            call(f"/api/player/{uuid}/unit/{_grow_unit_id}/enhance_skill",
                 {"enhance_skill_levels": [99, 99, 99]}, token)
            check("enhance_skill beyond affordable materials rejected", False, "no error")
        except Exception:
            check("enhance_skill beyond affordable materials rejected", True)
        ep = envelope("equipment/{cid}/promote", call(
            f"/api/player/{uuid}/equipment/{_grow_equip_id}/promote", {"promote": []}, token),
            ["equipments", "items"])
        check("equipment promote consumes duplicate and raises limit_break_num",
              ep["ret"]["equipments"][0]["limit_break_num"] == 1, ep["ret"])
        _esk_bal0 = _bal(_esrow["level2_item_id_1"])
        esk = envelope("equipment/{cid}/enhance_skill", call(
            f"/api/player/{uuid}/equipment/{_grow_equip_id}/enhance_skill",
            {"enhance_skill_levels": 1}, token), ["equipments", "items"])
        check("equipment enhance_skill raises skill_level and spends materials",
              esk["ret"]["equipments"][0]["skill_level"] == 2
              and any(i["item_id"] == _esrow["level2_item_id_1"]
                      and i["qty"] == _esk_bal0 - _esrow["level2_item_num_1"] for i in esk["ret"]["items"]),
              esk["ret"])
        ring = envelope("unit/eternal_ring", call(
            f"/api/player/{uuid}/unit/eternal_ring",
            {"data": [{"id": _grow_unit_id, "eternal_ring_id": 30005}]}, token),
            ["units", "items", "win"])
        check("eternal_ring consumes ring and maxes likability",
              ring["ret"]["units"][0]["like"] == 100
              and any(i["item_id"] == 30005 and i["qty"] == 0 for i in ring["ret"]["items"]), ring["ret"])
        _art = next(u for u in _mret["master_units"] if u["id"] == 3001)["battle_params"][0]["art_set_id"]
        sa = envelope("unit/set_art", call(
            f"/api/player/{uuid}/unit/set_art",
            {"data": [{"id": 3001, "art_set_id": _art}]}, token), ["units"])
        check("set_art persists art_set_id", sa["ret"]["units"][0]["art_set_id"] == _art, sa["ret"])
        # friend system (P2): second account -> find -> follow -> list
        # -> block -> remove, shapes per ApiResponseFriend*/Recommended*.
        login2 = call("/api/login", {"email": "contract2@test.local", "password": "pw2-pw2"})
        join2 = call("/api/join", {"uuid": "", "lang": "zh", "habbit_token": login2["token"]})
        uuid2 = join2["player"]["uuid"]
        found = envelope("friend/find by target_uuid", call(
            f"/api/player/{uuid}/friend/find", {"target_uuid": uuid2}, token),
            ["recommended_players"])
        _fp = found["ret"]["recommended_players"]
        check("friend/find returns target with supporter/partner/friend_info",
              len(_fp) == 1 and _fp[0]["uuid"] == uuid2
              and _fp[0]["supporter"]["unit_id"] > 0
              and _fp[0]["friend_info"]["status_to_another"] == 0, _fp)
        rec = envelope("supporter/recommendation", call(
            f"/api/player/{uuid}/supporter/recommendation", {}, token),
            ["recommended_players"])
        check("recommendation includes other player, not self",
              any(r["uuid"] == uuid2 for r in rec["ret"]["recommended_players"])
              and all(r["uuid"] != uuid for r in rec["ret"]["recommended_players"]),
              rec["ret"])
        upd = envelope("friend/update_status follow", call(
            f"/api/player/{uuid}/friend/update_status",
            {"others": [{"uuid": uuid2, "status": 1}]}, token), ["friends"])
        check("follow persists in returned friends",
              any(f["friend_uuid"] == uuid2 and f["status_to_another"] == 1
                  and f["player"]["uuid"] == uuid2
                  and f["player"]["unit_count"] > 0 for f in upd["ret"]["friends"]),
              upd["ret"])
        flist = envelope("friend list after follow", call(
            f"/api/player/{uuid}/friend", {}, token), ["friends"])
        check("friend list shows followed player",
              any(f["friend_uuid"] == uuid2 and f["status_to_another"] == 1
                  for f in flist["ret"]["friends"]), flist["ret"])
        blk = call(f"/api/player/{uuid}/friend/update_status",
                   {"others": [{"uuid": uuid2, "status": 2}]}, token)
        check("block persists and hides from recommendations",
              any(f["friend_uuid"] == uuid2 and f["status_to_another"] == 2
                  for f in blk["ret"]["friends"])
              and all(r["uuid"] != uuid2 for r in call(
                  f"/api/player/{uuid}/supporter/recommendation", {}, token
              )["ret"]["recommended_players"]), blk["ret"])
        rem = call(f"/api/player/{uuid}/friend/update_status",
                   {"others": [{"uuid": uuid2, "status": 0}]}, token)
        check("remove clears relation",
              all(f["friend_uuid"] != uuid2 for f in rem["ret"]["friends"]), rem["ret"])
        # ---- 2026-12-22 pressure-B additions ----
        # empty parties 2-4 posted by the client are stored filled
        # (official DB shape; client blocks sortie on any empty slot)
        call(f"/api/player/{uuid}/party",
             {"parties": [{"number": n, "name": f"party{n}", "unit_list": "",
                           "equipment_list": ""} for n in (2, 3, 4)]}, token)
        _pall = call(f"/api/player/{uuid}/party", None, token)["ret"]["parties"]
        check("party empty slots 2-4 filled, 4 rows official shape",
              [x["number"] for x in _pall] == [1, 2, 3, 4]
              and all(x["unit_list"] and "0" not in x["unit_list"].split(",")
                      for x in _pall), _pall)
        # @cc catalog gap aliased to base sprite in served master
        _arts = {a["pixel_art"] for a in master["ret"]["master_unit_arts"]}
        check("master @cc alias (sinbad/sauner base, no InvalidKey names)",
              not ({"sinbadknight@cc", "sinbadthief@cc", "saunerbeast@cc"} & _arts)
              and {"sinbadknight", "sinbadthief", "saunerbeast"} <= _arts,
              sorted(a for a in _arts if "sinbad" in a or "sauner" in a))
        # login bonus: fresh account grants square 1 once, sheet of 30,
        # second join same day grants nothing; lang echoes
        register("contract-lb@test.local", "pw-lb-pw")
        login_lb = call("/api/login", {"email": "contract-lb@test.local", "password": "pw-lb-pw"})
        join_lb = call("/api/join", {"uuid": "", "lang": "zh",
                                     "habbit_token": login_lb["token"]})
        _sheet = join_lb["ret"]["login_sheets"][0]["login_sheet"]
        check("login bonus day1 grant + 30-square sheet + lang echo",
              len(_sheet) == 30 and _sheet[0]["acquired"] == 1
              and _sheet[1]["acquired"] == 0
              and len(join_lb["ret"]["login_bonus_items"]) >= 1
              and join_lb["player"]["lang"] == "zh"
              and join_lb["player"]["invalid_expiring"] is None,
              (join_lb["ret"]["login_bonus_items"], _sheet[:2]))
        login_lb2 = call("/api/login", {"email": "contract-lb@test.local", "password": "pw-lb-pw"})
        join_lb2 = call("/api/join", {"uuid": "", "lang": "zh",
                                      "habbit_token": login_lb2["token"]})
        check("login bonus not re-granted same day",
              join_lb2["ret"]["login_bonus_items"] == []
              and join_lb2["ret"]["acquired_login_bonus"] == []
              and join_lb2["ret"]["login_sheets"][0]["login_sheet"][0]["acquired"] == 1,
              join_lb2["ret"]["login_bonus_items"])
        # product list: category-1 stone packs + shops, ids only
        prod = call(f"/api/player/{uuid}/product", {}, token)["ret"]
        check("product lists stone-pack ids + shop ids",
              len(prod["products"]) == 12 and 101 in prod["products"]
              and len(prod["shops"]) == 6
              and all(isinstance(i, int) for i in prod["products"] + prod["shops"]),
              prod)
        # scout STONE cost deducts 4/draw (official detail)
        _dvs_g0 = int(call(f"/api/player/{uuid}/home", {}, token)["player"]["dvs"])
        gacha2 = call(f"/api/player/{uuid}/wgacha/execute",
                      {"group_id": x10_group["id"], "detail_number": 2,
                       "cost_type": "STONE"}, token)
        check("scout x10 STONE deducts 40 dvs",
              int(gacha2["player"]["dvs"]) == _dvs_g0 - 40,
              (_dvs_g0, gacha2["player"]["dvs"]))
        # stamina recovery + sweep deduction + exstills + pieceCoin []
        import time as _time
        _ch_cost = next(c for c in master["ret"]["master_chapters"]
                        if (c.get("stamina") or 0) > 0)
        _db = _sq.connect(os.path.join(tmp, "data", "ae.db"), timeout=30)
        _db.execute("UPDATE players SET stamina=50, stamina_ts=? WHERE uuid=?",
                    (int(_time.time() * 1000) - 360000 * 10, uuid))
        _db.execute("INSERT INTO player_items(uuid,item_id,qty) VALUES(?,?,5) "
                    "ON CONFLICT(uuid,item_id) DO UPDATE SET qty=5", (uuid, 30))
        _db.execute("INSERT INTO player_items(uuid,item_id,qty) VALUES(?,?,1) "
                    "ON CONFLICT(uuid,item_id) DO UPDATE SET qty=1", (uuid, 3001))
        _db.commit()
        _db.close()
        check("stamina recovers 1 per 6min below cap",
              call(f"/api/player/{uuid}/home", {}, token)["player"]["stamina"] == 60)
        _db = _sq.connect(os.path.join(tmp, "data", "ae.db"), timeout=30)
        _db.execute("UPDATE players SET stamina=500, stamina_ts=? WHERE uuid=?",
                    (int(_time.time() * 1000), uuid))
        _db.commit()
        _db.close()
        sweep = call(f"/api/player/{uuid}/quest/finish",
                     {"data": {"chapter_id": _ch_cost["id"], "win_flag": 1,
                               "damage_flag": 0, "dead_flag": 0, "party_num": 1,
                               "item_id": 30, "count": 1}}, token)
        _ticket_left = next((i["qty"] for i in
                             call(f"/api/player/{uuid}/item", None, token)["ret"]["items"]
                             if i["item_id"] == 30), 0)
        check("sweep deducts stamina cost + skip ticket",
              sweep["player"]["stamina"] == 500 - _ch_cost["stamina"]
              and _ticket_left == 4,
              (sweep["player"]["stamina"], _ch_cost["stamina"], _ticket_left))
        ex = call(f"/api/player/{uuid}/unit/exstills", {}, token)["ret"]["unit_exstills"]
        check("unit/exstills unlocks owned exchange-item still",
              any(e["unit_id"] == 1 and e["still_no"] == 20 for e in ex), ex[:3])
        # Interaction CG lock reads ONLY this list (UpdateLock ->
        # GetStillOpenData(StillGID) by still_no): intimacy stills
        # (favorite_id, like>=100) and chapter stills must be in it,
        # not just exchange-item stills (2026-12-22 E line).
        _db = _sq.connect(os.path.join(tmp, "data", "ae.db"), timeout=30)
        for _uid, _like in ((1006, 100), (4012, 99)):
            _db.execute("DELETE FROM player_units WHERE uuid=? AND unit_id=?",
                        (uuid, _uid))
            _db.execute("INSERT INTO player_units(uuid,unit_id,possession,like_val,created_at) "
                        "VALUES(?,?,1,?,'2026-12-22 00:00:00')",
                        (uuid, _uid, _like))
        _db.execute("INSERT INTO quest_progress(uuid,chapter_id,status) VALUES(?,?,5) "
                    "ON CONFLICT(uuid,chapter_id) DO UPDATE SET status=5",
                    (uuid, 1010035))
        _db.execute("INSERT INTO player_items(uuid,item_id,qty) VALUES(?,?,5) "
                    "ON CONFLICT(uuid,item_id) DO UPDATE SET qty=5", (uuid, 126001))
        _db.commit()
        _db.close()
        ex2 = call(f"/api/player/{uuid}/unit/exstills", {}, token)["ret"]["unit_exstills"]
        _exset = {(e["unit_id"], e["still_no"]) for e in ex2}
        check("unit/exstills unlocks intimacy-100 still (Archer 1006/1)",
              (1006, 1) in _exset, ex2[:3])
        check("unit/exstills keeps like-99 still locked (Alec 4012/1)",
              (4012, 1) not in _exset, ex2[:3])
        check("unit/exstills unlocks cleared-chapter still (Gaia 1/50)",
              (1, 50) in _exset, ex2[:3])
        _archer = next(u for u in call(f"/api/player/{uuid}/unit", None, token)["ret"]["units"]
                       if u["unit_id"] == 1006)
        _gift = call(f"/api/player/{uuid}/unit/enhance_likability2",
                     {"data": [{"id": _archer["id"],
                                "use_items": [{"item_id": 126001, "qty": 1}]}]},
                     token)["ret"]
        check("enhance_likability returns unit_exstills (ApiResponsePresent)",
              any(e["unit_id"] == 1006 and e["still_no"] == 1
                  for e in _gift.get("unit_exstills") or []), _gift)
        _db = _sq.connect(os.path.join(tmp, "data", "ae.db"), timeout=30)
        _db.execute("UPDATE player_piece_coins SET amount=0 WHERE uuid=?", (uuid,))
        _db.commit()
        _db.close()
        check("pieceCoin [] when no balance (official shape)",
              call(f"/api/player/{uuid}/home", {}, token)["player"]["pieceCoin"] == [])
        _db = _sq.connect(os.path.join(tmp, "data", "ae.db"), timeout=30)
        _db.execute("UPDATE player_piece_coins SET amount=100 WHERE uuid=?", (uuid,))
        _db.commit()
        _db.close()
        # shape stubs do not 500
        for sub, keys in (("friend/find", ["recommended_players"]),
                          ("supporter/recommendation", ["recommended_players"]),
                          ("habxbit_token", ["token"]), ("piece_shops", ["piece_shops"]),
                          ("gallery", ["galleries"]), ("unit/set_favorite", ["units"]),
                          ("equipment/set_favorite", ["equipments"])):
            envelope(f"stub {sub}", call(f"/api/player/{uuid}/{sub}", {"id": 0}, token), keys)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)
    failed = [r for r in results if not r["pass"]]
    out = {"total": len(results), "passed": len(results) - len(failed),
           "failed": failed, "results": results}
    with open(os.path.join(BASE, "tests", "contract-result.json"), "w") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
    print(f"SUMMARY {out['passed']}/{out['total']} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
