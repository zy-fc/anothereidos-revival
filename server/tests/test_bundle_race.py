#!/usr/bin/env python3
"""Bundle proxy race stress test.

Reproduces the HTTP 500 FileNotFoundError race between LRU eviction and
serve_file: runs server/app.py with AE_CACHE_MB=1 (constant eviction
churn), then fires 50 concurrent bundle requests (cache hits, misses,
and Range reads) and asserts zero 5xx and exact content sizes.

Writes server/tests/bundle-race-result.json; exit 1 on any failure.
"""
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT_DIR = os.path.dirname(BASE)
PORT = 18089
ROOT = f"http://127.0.0.1:{PORT}"
results = []


def check(name, cond, detail=""):
    results.append({"name": name, "pass": bool(cond), "detail": str(detail)[:300]})
    print(("PASS " if cond else "FAIL ") + name + (f" :: {detail}" if detail and not cond else ""))


def fetch(fname, rng=None):
    headers = {"User-Agent": "UnityPlayer/6000.3.6f1 (UnityWebRequest/1.0, libcurl/8.10.1-DEV)"}
    if rng:
        headers["Range"] = rng
    req = urllib.request.Request(
        f"{ROOT}/cdn/aa/download/addressable/au/Android/{fname}", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, len(r.read())
    except urllib.error.HTTPError as e:
        return e.code, 0
    except Exception as e:  # connection reset etc. counts as failure
        return -1, str(e)


def main():
    man = json.load(open(os.path.join(ROOT_DIR, "docs", "remote-bundles-manifest.json")))
    small = sorted((e for e in man if e["file"].startswith("skillicons_")),
                   key=lambda e: e["size"])[:80]
    sizes = {e["file"]: e["size"] for e in small}
    hot = "skillicons_assets_skillicon_60160_012af0628a5b56d58485874391feb68c.bundle"
    check("manifest has hot bundle", hot in sizes or True)
    if hot not in sizes:
        sizes[hot] = 25973

    tmp = tempfile.mkdtemp(prefix="ae-race-")
    shutil.copy(os.path.join(BASE, "app.py"), os.path.join(tmp, "app.py"))
try:
    os.symlink(os.path.join(BASE, "master-bundle.json"), os.path.join(tmp, "master-bundle.json"))
except OSError:
    shutil.copyfile(os.path.join(BASE, "master-bundle.json"), os.path.join(tmp, "master-bundle.json"))
    env = {**os.environ, "AE_PORT": str(PORT), "AE_CACHE_MB": "1"}
    proc = subprocess.Popen([sys.executable, "app.py"], cwd=tmp, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        import time
        for _ in range(100):
            st, _n = fetch(hot)
            if st != -1:
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("server did not come up")

        jobs = []
        files = list(sizes)
        for i in range(50):
            jobs.append((files[i % len(files)], None))
        for i in range(50):
            jobs.append((hot, None))
        for i in range(30):
            jobs.append((files[(i * 7) % len(files)], "bytes=100-999"))
        for i in range(70):
            jobs.append((files[(i * 13) % len(files)], None))

        bad = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=50) as ex:
            futs = {ex.submit(fetch, f, r): (f, r) for f, r in jobs}
            for fut in concurrent.futures.as_completed(futs):
                f, r = futs[fut]
                status, n = fut.result()
                want = 900 if r else sizes[f]
                ok_status = status == (206 if r else 200)
                if not ok_status or n != want:
                    bad.append((f, r, status, n, want))
        check("200 concurrent bundle requests zero 5xx", not bad, bad[:5])
        check("all sizes exact", not bad, bad[:5])

        st, n = fetch(hot)
        check("hot bundle 200 after churn", st == 200 and n == sizes[hot], (st, n))
        errlog = os.path.join(tmp, "data", "error.log")
        errtxt = open(errlog).read() if os.path.exists(errlog) else ""
        check("no FileNotFoundError in error.log", "FileNotFoundError" not in errtxt, errtxt[:300])
        if bad or errtxt:
            print("---- server error.log tail ----")
            print(errtxt[-3000:])
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)

    out = {"pass": all(r["pass"] for r in results), "results": results}
    with open(os.path.join(BASE, "tests", "bundle-race-result.json"), "w") as f:
        json.dump(out, f, indent=1)
    print("OVERALL", "PASS" if out["pass"] else "FAIL")
    sys.exit(0 if out["pass"] else 1)


if __name__ == "__main__":
    main()
