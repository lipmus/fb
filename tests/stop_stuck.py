"""Tes: Stop tidak boleh menggantung, termasuk saat semua worker selesai sendiri
dan saat Stop ditekan di tengah jeda loop (penyebab "stuck, browser tidak ditutup").

Jalankan: py -3.12 tests\\stop_stuck.py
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
TMP = Path(tempfile.mkdtemp(prefix="faw-stop-"))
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
    db.add_items(["https://www.facebook.com/reel/1/"])
    aid = db.add_account("A", "")
    s = db.settings()
    s["loop_enabled"] = 1
    s["loop_count"] = 0
    s["loop_pause"] = 30          # jeda panjang: Stop harus membangunkan

    o = Orchestrator(db)
    o.running = True
    o.stopping = False
    o.loop_enabled = True
    o.loop_count = 0
    o.loop_pause = 30

    # 1) round_end dengan jeda panjang: Stop harus memotongnya cepat
    w = Worker(o, db.account(aid), s)
    w.round = 1
    o.workers = {aid: w}
    res = {}

    def runner():
        t0 = time.time()
        res["ok"] = o.round_end(w)
        res["t"] = time.time() - t0

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    time.sleep(0.6)               # sudah masuk jeda loop
    o.stop(hard=False)
    t.join(timeout=8)
    check("Stop memotong jeda loop (tidak menunggu 30s)",
          not t.is_alive() and res.get("ok") is False and res.get("t", 99) < 6,
          f"ok={res.get('ok')} t={res.get('t')}")

    # 2) cleanup_now dipanggil dari worker thread itu sendiri -> tidak boleh deadlock
    o2 = Orchestrator(db)
    o2.running = True
    w2 = Worker(o2, db.account(aid), s)
    o2.workers = {aid: w2}
    done = {}

    def self_cleanup():
        # simulasikan on_worker_exit yang dipanggil worker terakhir (thread dirinya)
        o2.cleanup_now()
        done["ok"] = True

    t2 = threading.Thread(target=self_cleanup, daemon=True)
    t2.start()
    t2.join(timeout=6)
    check("cleanup_now dari thread worker tidak deadlock", done.get("ok") is True)

    # 3) stop(hard=True) saat worker masih hidup -> selesai cepat, browser ditutup
    o3 = Orchestrator(db)
    o3.running = True
    started = threading.Event()

    class Dummy(threading.Thread):
        def __init__(self):
            super().__init__(daemon=True)
            self.aid = aid
            self.done = False
            self.item_id = None
            self.paused = False
            self.remaining = 0.0
            self.round = 1
            self.cmd = None
            self.cmd_event = threading.Event()

        def send(self, cmd):
            self.cmd = cmd
            self.cmd_event.set()

        def run(self):
            started.set()
            while not o3.stopping:
                time.sleep(0.05)
            self.done = True

    d = Dummy()
    o3.workers = {aid: d}
    d.start()
    started.wait(timeout=5)
    t0 = time.time()
    ok, _ = o3.stop(hard=True)
    dt = time.time() - t0
    check("stop(hard=True) selesai cepat", ok and dt < 10, f"{dt:.1f}s")
    check("setelah stop: running False", o3.running is False, str(o3.running))
    check("setelah stop: workers dikosongkan", not o3.workers, str(o3.workers))

    shutil.rmtree(TMP, ignore_errors=True)
    print("\n" + "=" * 55)
    if FAIL:
        print(f"GAGAL {len(FAIL)}: " + ", ".join(FAIL))
        return 1
    print("TES STOP TIDAK STUCK LULUS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
