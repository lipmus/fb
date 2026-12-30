"""Tes loop per-akun: akun cepat langsung putaran berikutnya, tidak menunggu akun lambat.

Jalankan: py -3.12 tests\\loop_peraccount.py
"""
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp(prefix="faw-lpa-"))
os.environ["FAW_DATA_DIR"] = str(TMP / "data")
os.environ["FAW_IO_DIR"] = str(TMP / "io")

FAIL = []


def check(name, cond, extra=""):
    print(("  OK   " if cond else "  FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


def main():
    from app.db import DB
    from app.paths import db_path
    from app.runner import Orchestrator, Worker

    db = DB(db_path())
    for u in ("https://www.facebook.com/reel/1/", "https://www.facebook.com/reel/2/"):
        db.add_items([u])
    slow_aid = db.add_account("Lambat", "")
    fast_aid = db.add_account("Cepat", "")

    s = db.settings()
    s["loop_enabled"] = 1
    s["loop_count"] = 2
    s["loop_pause"] = 0
    s["scroll_enabled"] = 0

    o = Orchestrator(db)
    o.running = True
    o.loop_enabled = True
    o.loop_count = 2
    o.loop_pause = 0

    slow = Worker(o, db.account(slow_aid), s)
    fast = Worker(o, db.account(fast_aid), s)
    o.workers = {slow_aid: slow, fast_aid: fast}
    o._round_all = 2

    timeline = {"fast_r2": None, "slow_r1_done": None}

    def run_fast():
        # klaim + selesaikan putaran 1 cepat, lalu catat saat masuk putaran 2
        while True:
            it = o.claim(fast, None)
            if it:
                db.add_job(fast.aid, it["id"], fast.round)
                o.release(fast, it, True, "ok")
                continue
            if o.is_drained(fast):
                if not o.round_end(fast):
                    return
                if fast.round == 2 and timeline["fast_r2"] is None:
                    timeline["fast_r2"] = time.time()
                if fast.round > 2:
                    return
                continue
            time.sleep(0.05)

    def run_slow():
        time.sleep(0.4)          # lambat: belum klaim apa pun
        while True:
            it = o.claim(slow, None)
            if it:
                db.add_job(slow.aid, it["id"], slow.round)
                o.release(slow, it, True, "ok")
                time.sleep(0.5)  # tiap item lama
                continue
            if o.is_drained(slow):
                if slow.round == 1 and timeline["slow_r1_done"] is None:
                    timeline["slow_r1_done"] = time.time()
                if not o.round_end(slow):
                    return
                if slow.round > 2:
                    return
                continue
            time.sleep(0.05)

    tf = threading.Thread(target=run_fast, daemon=True)
    ts = threading.Thread(target=run_slow, daemon=True)
    tf.start()
    ts.start()
    tf.join(timeout=15)
    ts.join(timeout=15)

    rows = db.c.execute(
        "SELECT account_id, round, COUNT(*) c FROM jobs GROUP BY account_id, round "
        "ORDER BY account_id, round").fetchall()
    per = {(r["account_id"], r["round"]): r["c"] for r in rows}
    print("       job per (akun, putaran):", per)

    check("akun cepat punya 2 putaran lengkap",
          per.get((fast_aid, 1)) == 2 and per.get((fast_aid, 2)) == 2, str(per))
    check("akun lambat tetap 2 putaran lengkap",
          per.get((slow_aid, 1)) == 2 and per.get((slow_aid, 2)) == 2, str(per))
    check("akun cepat masuk putaran 2 SEBELUM akun lambat selesai putaran 1",
          timeline["fast_r2"] is not None and timeline["slow_r1_done"] is not None
          and timeline["fast_r2"] < timeline["slow_r1_done"],
          f"fast_r2={timeline['fast_r2']} slow_r1_done={timeline['slow_r1_done']}")

    shutil.rmtree(TMP, ignore_errors=True)
    print("\n" + "=" * 55)
    if FAIL:
        print(f"GAGAL {len(FAIL)}: " + ", ".join(FAIL))
        return 1
    print("TES LOOP PER-AKUN LULUS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
