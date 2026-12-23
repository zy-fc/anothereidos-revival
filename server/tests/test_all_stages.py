#!/usr/bin/env python3
"""All-stages enterability simulation for the AnotherEidos private server.

Spawns server/app.py in an isolated temp dir, registers a fresh account the
way the real client does (login -> check_exist_user -> create -> join), then
walks the master clear_open_stage_id unlock chain: repeatedly take every
stage the quest list reports as unlocked (status 1/2), quest/start ->
quest/finish (win), and assert the stage was enterable and clearing it
unlocks its successors. Finally asserts every chapter reachable through the
chain was cleared, and that quest/start also accepts every chapter id in
master (server must not mis-block). Writes stage-sim-result.json.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 18089
ROOT = f"http://127.0.0.1:{PORT}"
failures = []


def call(path, body=None, token=None):
    req = urllib.request.Request(
        ROOT + path,
        data=json.dumps(body or {}).encode() if body is not None else None,
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": "ANADOS/5.21.0 test", **({"API-TOKEN": token} if token else {})},
        method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def main():
    master = json.load(open(os.path.join(BASE, "master-bundle.json")))["ret"]
    chapters = {c["id"]: c for c in master["master_chapters"]}
    tmp = tempfile.mkdtemp(prefix="ae-stages-")
    shutil.copy(os.path.join(BASE, "app.py"), os.path.join(tmp, "app.py"))
try:
    os.symlink(os.path.join(BASE, "master-bundle.json"), os.path.join(tmp, "master-bundle.json"))
except OSError:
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
        login = call("/api/login", {"email": "stages@test.local", "password": "stages-pw"})
        habbit = login["token"]
        chk = call("/apiext/check_exist_user", {"habbit_token": habbit})
        uuid0 = chk["ret"]["uuid"]
        if not uuid0:
            failures.append("check_exist_user returned empty uuid for new account")
        call("/api/player/create", {"name": "stagetest", "habbit_token": habbit})
        join = call("/api/join", {"uuid": uuid0, "lang": "zh", "habbit_token": habbit})
        uuid, token = join["player"]["uuid"], join["player"]["token"]
        if uuid != uuid0:
            failures.append(f"join uuid {uuid} != check uuid {uuid0}")

        def quest_map():
            r = call(f"/api/player/{uuid}/quest", token=token)
            return {q["chapter_id"]: q["status"] for q in r["ret"]["quests"]}

        cleared = set()
        rounds = 0
        while True:
            rounds += 1
            qm = quest_map()
            frontier = [cid for cid, st in qm.items() if st in (1, 2) and cid not in cleared]
            if not frontier:
                break
            for cid in frontier:
                s = call(f"/api/player/{uuid}/quest/start",
                         {"data": {"chapter_id": cid, "party_num": 1,
                                   "supporter_player_uuid": "", "supporter_unit_id": 0,
                                   "star4_challenge": 0}}, token=token)
                if s["status"]["status"] != 200 or not s["ret"].get("quest"):
                    failures.append(f"start {cid}: {json.dumps(s)[:200]}")
                    continue
                f = call(f"/api/player/{uuid}/quest/finish",
                         {"data": {"chapter_id": cid, "win_flag": 1, "damage_flag": 0,
                                   "dead_flag": 0, "party_num": 1, "item_id": 0, "count": 0}},
                         token=token)
                st = (f["ret"].get("quest") or {}).get("status")
                if f["status"]["status"] != 200 or st != 5:
                    failures.append(f"finish {cid}: status={st} {json.dumps(f)[:200]}")
                    continue
                cleared.add(cid)
            if rounds > 2000:
                failures.append("unlock chain did not converge")
                break

        # Every chapter whose prerequisite chain is satisfiable must be cleared.
        reachable = set()
        changed = True
        while changed:
            changed = False
            for cid, c in chapters.items():
                pre = c.get("clear_open_stage_id") or 0
                if cid not in reachable and (pre == 0 or pre in reachable):
                    reachable.add(cid)
                    changed = True
        missing = sorted(reachable - cleared)
        if missing:
            failures.append(f"{len(missing)} reachable stages never unlocked/cleared, e.g. {missing[:10]}")

        # Server must not mis-block any master chapter on start.
        blocked = []
        for cid in chapters:
            s = call(f"/api/player/{uuid}/quest/start",
                     {"data": {"chapter_id": cid, "party_num": 1}}, token=token)
            if s["status"]["status"] != 200:
                blocked.append(cid)
        if blocked:
            failures.append(f"start blocked for {len(blocked)} chapters, e.g. {blocked[:10]}")

        result = {"chapters_total": len(chapters), "reachable": len(reachable),
                  "cleared_via_chain": len(cleared), "rounds": rounds,
                  "failures": failures[:50], "pass": not failures}
        json.dump(result, open(os.path.join(BASE, "tests", "stage-sim-result.json"), "w"),
                  ensure_ascii=False, indent=1)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if not failures else 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
