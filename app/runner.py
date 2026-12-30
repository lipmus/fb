"""Satu browser terotomasi = satu worker akun.

Keep-alive: worker hidup terus selama akun enabled, ambil item dari queue (claim/release).
Playwright disinkron di thread sendiri (Windows: tidak boleh lewat asyncio.
Juga sengaja system Chrome, bukan Chromium bundled - codec H.264/MP4 tidak ada
di build Chromium playwright, jadi video FB = layar hitam.
"""
import json
import random
import re
import threading
import time

from playwright.sync_api import sync_playwright

from .crypto import load as sess_load, save as sess_save
from .paths import data_dir, session_path

# selector ini yang paling gampang berubah kalau FB update struktur. tambah di sini saja.
COOKIE_DISMISS = [
    "div[aria-label='Allow all cookies']",
    "div[aria-label='Tolak cookie opsional']",
    "div[aria-label='Decline optional cookies']",
]
LOGIN_SELECTOR = "input[name='email'], input[name='pass']"
CHECKPOINT_HINTS = [
    "checkpoint",
    "two_factor",
    "login/device-based",
    "/recover",
    "consent",
    "/privacy/consent",
    "confirmemail",
    "challenge",
    "captcha",
]
# teks penanda halaman verifikasi/CAPTCHA. Halaman begini kecil dan teksnya di atas,
# jadi hanya diperiksa kalau halaman memang pendek (lihat needs_verification).
VERIFY_TEXTS = [
    "security check",
    "keamanan",
    "captcha",
    "confirm your identity",
    "konfirmasi identitas",
    "we need to confirm",
    "kita perlu mengonfirmasi",
    "unusual activity",
    "aktivitas tidak biasa",
    "your session has expired",
    "sesi anda berakhir",
    "two-factor",
    "login code",
    "kode masuk",
    "masukkan kode",
    "enter the code",
]
VIDEO_SELECTORS = ["video[src]", "video"]

# -- auto like ---------------------------------------------------------------
# Label tombol Like berbeda per bahasa UI FB (Indonesia/Inggris) dan berubah jadi
# "Remove Like" setelah ditekan - itu satu-satunya status "sudah like" yang bisa dibaca.
# Regex di-anchor penuh supaya tidak nyangkut tombol lain yang labelnya mengandung "suka".
# Klik mouse asli lebih andal dari JS click() untuk handler React; JS cuma untuk
# cari posisi + cek status.
_LIKE_FIND_JS = """
() => {
  const norm = s => (s||'').trim().toLowerCase();
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const els = [...document.querySelectorAll('[aria-label]')].filter(vis);
  if (els.some(e => /^(remove like|unlike|berhenti menyukai|batalkan suka)$/.test(norm(e.getAttribute('aria-label')))))
    return {state:'already'};
  const btn = els.find(e => /^(like|suka)$/.test(norm(e.getAttribute('aria-label'))));
  if (!btn) return {state:'none'};
  const r = btn.getBoundingClientRect();
  return {state:'found', x: r.x + r.width/2, y: r.y + r.height/2};
}
"""
_LIKE_DONE_JS = ("() => [...document.querySelectorAll('[aria-label]')]"
                 ".some(e => /^(remove like|unlike|berhenti menyukai|batalkan suka)$/i"
                 ".test((e.getAttribute('aria-label')||'').trim()))")


def auto_like(page, db=None, aid=None):
    """Klik Like kalau belum. Kembalikan 'liked'|'already'|'none'|'gagal'."""
    try:
        r = page.evaluate(_LIKE_FIND_JS) or {}
    except Exception:
        return "gagal"
    state = r.get("state")
    if state != "found":
        return state or "none"
    try:
        page.mouse.click(r["x"], r["y"])
    except Exception:
        return "gagal"
    page.wait_for_timeout(1200)
    try:
        done = bool(page.evaluate(_LIKE_DONE_JS))
    except Exception:
        done = False
    if not done:
        # fallback: klik JS kalau koordinat mouse meleset
        try:
            page.evaluate("""() => {
              const b = [...document.querySelectorAll('[aria-label]')]
                .find(e => /^(like|suka)$/i.test((e.getAttribute('aria-label')||'').trim()));
              if (b) b.click();
            }""")
            page.wait_for_timeout(1000)
            done = bool(page.evaluate(_LIKE_DONE_JS))
        except Exception:
            pass
    return "liked" if done else "gagal"

# samarkan jejak automation; tanpa ini FB (reCAPTCHA Enterprise) me-load ulang
# halaman login terus sebelum captcha sempat tampil
STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
if (!window.chrome) window.chrome = {runtime: {}};
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
Object.defineProperty(navigator, 'languages', {get: () => ['id-ID', 'id', 'en-US', 'en']});
"""
BAD_PAGE_HINTS = [
    "content isn't available",
    "konten ini tidak tersedia",
    "video isn't available",
    "halaman tidak ditemukan",
    "page not found",
    "not available right now",
    "sudah tidak tersedia",
]


def _rand_scrolls(step=700, pause_ms=1500):
    yield random.randint(0, 160)
    while True:
        yield step + random.randint(-120, 220)


def solve_duration(item, default):
    lo = item.get("dur_min") or 0
    hi = item.get("dur_max") or 0
    if lo and hi:
        return max(1, random.randint(min(lo, hi), max(lo, hi)))
    if lo or hi:
        return max(1, lo or hi)
    return max(1, int(default))


def build_context(browser, acc, settings, storage_state=None):
    kw = dict(
        viewport={"width": 1280, "height": 800},
        locale="id-ID",
        timezone_id="Asia/Jakarta",
        user_agent=None,
    )
    if acc.get("proxy"):
        kw["proxy"] = {"server": acc["proxy"]}
    if settings.get("headless"):
        kw["viewport"] = {"width": 1280, "height": 800}
    if storage_state:
        kw["storage_state"] = storage_state
    return browser.new_context(**kw)


def launch_browser(pw, settings):
    """Luncurkan Chrome untuk satu worker.

    HARUS dipanggil dari dalam thread worker: objek Playwright terkunci ke thread
    pembuatnya (greenlet), jadi instance tidak bisa dipakai lintas thread.
    """
    args = ["--disable-blink-features=AutomationControlled", "--no-first-run",
            "--no-default-browser-check", "--autoplay-policy=no-user-gesture-required"]
    if settings.get("mute"):
        args.append("--mute-audio")
    headless = bool(settings.get("headless"))
    if settings.get("channel", "auto") in ("auto", "chrome"):
        try:
            return pw.chromium.launch(channel="chrome", headless=headless, args=args), "chrome"
        except Exception:
            pass
    return pw.chromium.launch(headless=headless, args=args), "chromium"


def close_context(ctx):
    """Tutup context tanpa menyimpan storage_state."""
    try:
        ctx.close()
    except Exception:
        pass


def launch(browser, acc, settings, storage_state=None):
    """Buat context terisolasi untuk akun. Cookie disimpan di storage_state terenkripsi
    (dipulihkan oleh pemanggil), bukan di direktori profil Chromium - karena system Chrome
    dipakai bareng profil default user."""
    kw = dict(viewport={"width": 1280, "height": 800}, locale="id-ID",
              timezone_id="Asia/Jakarta")
    if acc.get("proxy"):
        kw["proxy"] = {"server": acc["proxy"]}
    if storage_state:
        kw["storage_state"] = storage_state
    try:
        ctx = browser.new_context(**kw)
    except Exception as e:
        raise RuntimeError(f"gagal buat browser context: {e}") from e
    ctx.add_init_script(STEALTH_JS)
    return ctx


def dismiss_cookie_wall(page):
    for sel in COOKIE_DISMISS:
        try:
            el = page.query_selector(sel)
            if el and el.is_visible():
                el.click(timeout=2000)
                page.wait_for_timeout(600)
                return True
        except Exception:
            pass
    return False


def needs_verification(page):
    """Halaman verifikasi/CAPTCHA/2FA.

    Ini penyebab jendela login menutup sendiri: halaman checkpoint di-serve pada URL '/'
    tanpa form login, jadi cek 'sudah login?' menjawab YA dan browser langsung ditutup.
    """
    if page is None:
        return False
    url = (page.url or "").lower()
    if any(h in url for h in CHECKPOINT_HINTS):
        return True
    try:
        if page.query_selector("input[name='approvals_code'], input[autocomplete='one-time-code'], "
                               "#approvals_code, [name='captcha_response'], "
                               "#captcha, iframe[src*='captcha'], img[src*='captcha']"):
            return True
    except Exception:
        pass
    # teks hanya diperiksa di halaman yang pendek, supaya kata 'keamanan' di feed
    # atau di komentar video tidak salah dianggap halaman verifikasi
    try:
        body = (page.inner_text("body") or "").strip()
    except Exception:
        return False
    if len(body) > 6000:
        return False
    low = body.lower()
    return any(t in low for t in VERIFY_TEXTS)


def is_login_form(page):
    """Ada form login di halaman -> belum login.
    """
    try:
        if page.query_selector("input[name='pass'], input[name='email']"):
            return True
    except Exception:
        pass
    try:
        if page.query_selector("form[action*='login'], #login_form, [data-testid='royal_login_form']"):
            return True
    except Exception:
        pass
    return False


def _looks_logged_in(page):
    """True hanya kalau URL bersih, tidak ada form login, dan tidak ada halaman verifikasi."""
    if page is None:
        return False
    url = (page.url or "").lower()
    if any(h in url for h in CHECKPOINT_HINTS):
        return False
    if any(k in url for k in ("/login", "/r.php", "login.php")):
        return False
    if is_login_form(page):
        return False
    if needs_verification(page):
        return False
    # halaman login FB kadang memakai URL '/', jadi DOM adalah penentu utama
    try:
        host = (page.url or "").split("/")[2].lower().split(":")[0]
        if host and not any(host == h or host.endswith("." + h) for h in FB_HOSTS):
            return False
    except Exception:
        pass
    return True


def has_session_cookie(storage_state):
    """Sesi Facebook yang benar selalu punya cookie c_user. Tanpanya storage_state tak berguna."""
    try:
        return any(c.get("name") == "c_user" for c in (storage_state or {}).get("cookies", []))
    except Exception:
        return False


def blocked_by_login(page):
    """Untuk HALAMAN VIDEO: yang penting cuma apakah FB menyodorkan dinding login/checkpoint.

    Cek host tidak dipakai di sini - link video bisa berakhir di fb.watch atau embed lain,
    dan itu bukan tanda sesi mati."""
    if page is None:
        return True
    url = (page.url or "").lower()
    if any(h in url for h in CHECKPOINT_HINTS):
        return True
    if any(k in url for k in ("/login", "/r.php", "login.php")):
        return True
    if is_login_form(page):
        return True
    return needs_verification(page)


FB_HOME = "https://www.facebook.com/?sk=welcome"
# host yang sah untuk halaman beranda; tes boleh menambah hostnya (mis. server lokal)
FB_HOSTS = ("facebook.com", "fb.com", "fb.watch", "m.facebook.com", "web.facebook.com")


def gotoC(page, url, timeout=60000):
    """goto + tunggu jaringan tenang supaya redirect ke /login tidak terbaca sebagai halaman biasa."""
    page.goto(url, wait_until="domcontentloaded", timeout=timeout)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass


def check_session(page, db, aid, retries=3):
    """Buka FB, nilai login, dan HANYA hapus sesi tersimpan kalau FB menolaknya."""
    last = None
    for i in range(retries):
        try:
            gotoC(page, FB_HOME)
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
            time.sleep(2 + i * 2)
            continue
        page.wait_for_timeout(2000)
        dismiss_cookie_wall(page)
        if _looks_logged_in(page):
            db.update_account(aid, status="active", last_error="")
            return True
        if needs_verification(page):
            db.update_account(aid, status="needs_verification",
                              last_error="FB meminta verifikasi/CAPTCHA")
            db.log("Cek sesi: FB meminta verifikasi/CAPTCHA", aid, level="warn")
            return False
        last = "belum login / form login muncul"
        time.sleep(2 + i * 2)
    db.update_account(aid, status="needs_login", last_error=last or "belum login")
    return False


def verify_and_wait_login(page, db, aid, timeout_s=600):
    """Panggil dari proses CLI login: buka FB, tunggu user login manual sampai status aktif."""
    db.update_account(aid, status="needs_login", last_error="")
    gotoC(page, FB_HOME)
    end = time.time() + timeout_s
    last_status = None
    while time.time() < end:
        page.wait_for_timeout(2000)
        ok = _looks_logged_in(page)
        if ok:
            db.update_account(aid, status="active", last_error="")
            return True
        if last_status != page.url:
            last_status = page.url
    db.update_account(aid, status="needs_login", last_error="timeout menunggu login manual")
    return False


class Worker(threading.Thread):
    def __init__(self, orch, acc, settings):
        super().__init__(daemon=True, name=f"worker-{acc['id']}")
        self.orch = orch
        self.db = orch.db
        self.acc = acc
        self.settings = settings
        self.aid = acc["id"]
        self.cmd = None
        self.cmd_event = threading.Event()
        self.busy = False
        self.item_id = None
        self.remaining = 0.0
        self.paused = False
        self.done = False
        self.hard_error = ""
        self._last_check = 0.0
        self.round = 1

    # ---- control dari UI/orchestrator ----
    def send(self, cmd):
        self.cmd = cmd
        self.cmd_event.set()

    def _take_cmd(self):
        if not self.cmd_event.is_set():
            return None
        self.cmd_event.clear()
        c, self.cmd = self.cmd, None
        return c

    # ---- lifecycle ----
    def run(self):
        ctx = None
        page = None
        pw = None
        browser = None
        try:
            # semua objek Playwright dibuat DI DALAM thread ini (greenlet terikat thread)
            pw = sync_playwright().start()
            browser, chan = launch_browser(pw, self.settings)
            self.db.log(f"Browser siap ({chan})", self.aid)
            state = None
            sp = session_path(self.settings["app_dir"], self.aid)
            if sp.exists():
                try:
                    state = json.loads(sess_load(sp))
                except Exception as e:
                    self.db.log(f"Sesi tersimpan tidak bisa dibuka ({e}); login ulang diperlukan",
                                self.aid, level="warn")
            ctx = launch(browser, self.acc, self.settings, state)
            page = ctx.new_page()
            page.set_default_timeout(30000)
            if not check_session(page, self.db, self.aid):
                self.db.log("Sesi tidak aktif - akun dilewati sampai login ulang", self.aid, level="warn")
                self.orch.on_worker_exit(self)
                return
            self._persist(page, sp)
            self.db.log("Worker siap", self.aid)
            self.orch.on_worker_ready(self)
            self._loop(page)
        except Exception as e:
            self.hard_error = f"{type(e).__name__}: {e}"
            self.db.update_account(self.aid, status="error", last_error=self.hard_error)
            self.db.log(f"Worker berhenti: {self.hard_error}", self.aid, level="error")
        finally:
            # urutan penting: simpan sesi SELAGI page masih hidup, baru tutup context.
            # Kalau page sudah tertutup, storage_state() melempar dan (lebih buruk) bisa
            # menggantung menunggu CDP yang sudah mati -> worker tidak pernah selesai
            # join -> UI stuck "Berhenti..." dan browser tidak pernah ditutup.
            if page is not None:
                try:
                    if not page.is_closed():
                        self._persist(page, session_path(self.settings["app_dir"], self.aid))
                except Exception:
                    pass
            if ctx is not None:
                close_context(ctx)
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
            if pw is not None:
                try:
                    pw.stop()
                except Exception:
                    pass
            self.done = True
            self.orch.on_worker_exit(self)

    def _persist(self, page, path):
        """Simpan cookie terenkripsi. Gagal simpan tidak fatal - hanya peringatan."""
        try:
            st = page.context.storage_state()
            sess_save(path, json.dumps(st))
        except Exception as e:
            self.db.log(f"Gagal simpan sesi: {e}", self.aid, level="warn")

    def _sleep(self, seconds, step=0.25):
        """Tidur yang bisa dibangunkan Stop. time.sleep() panjang membuat Stop terasa macet
        karena worker baru bereaksi setelah tidurnya habis."""
        end = time.time() + seconds
        while time.time() < end:
            if self.orch.stopping:
                return False
            c = self._take_cmd()
            if c == "stop":
                return False
            if c == "pause":
                self.paused = True
                self.db.log("Worker dijeda", self.aid)
            elif c == "resume":
                self.paused = False
                self.db.log("Worker dilanjutkan", self.aid)
            time.sleep(step)
        return True

    def _loop(self, page):
        idle_since = time.time()
        while not self.orch.stopping:
            c = self._take_cmd()
            if c == "stop":
                self.db.log("Worker berhenti (perintah stop)", self.aid)
                return
            if c == "pause":
                self.paused = True
                self.db.log("Worker dijeda", self.aid)
            elif c == "resume":
                self.paused = False
                self.db.log("Worker dilanjutkan", self.aid)
                idle_since = time.time()

            if self.paused or not self.orch.is_running():
                time.sleep(0.5)
                continue

            item = self.orch.claim(self, page)
            if not item:
                if self.orch.is_drained(self):
                    # putaran akun ini selesai; langsung lanjut tanpa menunggu akun lain
                    again = self.orch.round_end(self)
                    if not again:
                        return
                    idle_since = time.time()
                    continue
                if time.time() - idle_since > 60:
                    self.db.log("Antrean untuk worker ini sudah habis", self.aid)
                    return
                if not self._sleep(random.uniform(3, 7)):
                    self.db.log("Worker berhenti saat menunggu item", self.aid)
                    return
                # cek sesi tiap ~60s saat idle; terlalu sering ke FB = curiga bot
                if time.time() - self._last_check > 60:
                    self._last_check = time.time()
                    check_session(page, self.db, self.aid)
                continue

            idle_since = time.time()
            jid = self.db.add_job(self.aid, item["id"], self.round)
            try:
                ok, msg = self._run_item(page, item)
            except Exception as e:
                ok, msg = False, f"{type(e).__name__}: {e}"
                self.db.log(f"Item gagal: {msg}", self.aid, item["id"], "error")
            result = "done" if ok else "failed"
            self.db.finish_job(jid, result, msg)
            self.orch.release(self, item, ok, msg)
            self.item_id = None
            self.remaining = 0.0

    # ---- inti: buka link, putar, scroll ----
    def _run_item(self, page, item):
        url = item["url"]
        dur = solve_duration(item, self.settings["default_duration"])
        self.item_id = item["id"]
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            return False, f"gagal buka link: {type(e).__name__}: {e}"
        page.wait_for_timeout(2500)
        dismiss_cookie_wall(page)

        # putaran milik worker ini sudah ditentukan sebelum item diklaim (claim/round_end);
        # tidak ada penulisan silang antar akun lagi karena tiap akun punya nomor putaran sendiri

        if blocked_by_login(page):
            ok = check_session(page, self.db, self.aid)
            if not ok:
                return False, "sesi/login diminta FB saat buka link"

        body = ""
        try:
            body = (page.inner_text("body") or "")[:4000].lower()
        except Exception:
            pass
        if any(h in body for h in BAD_PAGE_HINTS):
            return False, "video tidak tersedia / halaman kosong"

        # pastikan video jalan. FB autoplay kadang butuh sentuhan user.
        try:
            v = page.query_selector("video")
            if v:
                state = page.evaluate("(()=>{const v=document.querySelector('video');"
                                      "return v?{p:v.paused,t:v.currentTime,d:v.duration}:null})()")
                if state is None or state.get("d") in (None, 0):
                    page.wait_for_timeout(4000)
                page.evaluate("(()=>{const v=document.querySelector('video');"
                              "if(v&&v.paused){v.muted=true;v.play().catch(()=>{});}})()")
        except Exception:
            pass

        scroll_on = bool(self.settings.get("scroll_enabled")) and bool(item.get("_scroll", 1))
        speed = {"slow": 1400, "medium": 850, "fast": 420}.get(self.settings.get("scroll_speed"), 850)

        # like otomatis: hanya kalau tombolnya belum menunjukkan status "sudah like"
        like_res = None
        if self.settings.get("auto_like"):
            like_res = auto_like(page)
            self.db.log(f"Auto like: {like_res}", self.aid, item["id"],
                        level="info" if like_res in ("liked", "already") else "warn")

        # tunggu video benar-benar bergerak (kalau tidak, tetap dihitung tapi dilaporkan)
        t0 = time.time()
        self.remaining = float(dur)
        progressed = 0.0
        last_t = -1.0
        last_good = time.time()
        saw_video = False
        no_video_deadline = t0 + 12
        while time.time() - t0 < dur:
            if self._take_cmd() == "stop":
                return False, "dihentikan"
            if self.orch.stopping:
                return False, "dihentikan"
            if self.paused:
                if not self._sleep(0.5):
                    return False, "dihentikan"
                continue
            left = dur - (time.time() - t0)
            self.remaining = left
            st = None
            try:
                st = page.evaluate("(()=>{const v=document.querySelector('video');"
                                   "return v?{p:v.paused,t:v.currentTime,d:v.duration}:null})()")
            except Exception:
                return False, "tab/halaman hilang saat memutar"
            if st:
                saw_video = True
                progressed = max(progressed, st.get("t") or 0.0)
                if abs((st.get("t") or 0.0) - last_t) > 0.05:
                    last_t = st.get("t") or 0.0
                    last_good = time.time()
            elif time.time() > no_video_deadline:
                return False, "tidak ada elemen video di halaman ini"
            # jangan lewat dari durasi yang diminta
            left_ms = int(max(150, min(speed * 0.35, max(0.0, left) * 1000 - 150)))
            page.wait_for_timeout(left_ms)
            if time.time() - t0 >= dur:
                break
            if scroll_on:
                try:
                    page.mouse.wheel(0, random.randint(int(speed * 0.4), int(speed * 1.1)))
                except Exception:
                    pass
            # video mandek >20s tanpa progres -> lapor, jangan gantung durasi penuh
            if saw_video and progressed <= 0.5 and time.time() - last_good > 20:
                return False, f"video tidak berputar (durasi diminta {dur}s)"

        played = round(progressed)
        if progressed <= 0.5:
            return False, f"tak ada pemutaran terdeteksi selama {dur}s"
        pct = min(100, int(progressed / max(1.0, dur) * 100))
        # looping: nilai "habis" relatif ke durasi, bukan ke video aslinya - video 4 menit
        # tidak akan "selesai" kalau cuma ditonton 60 detik. Itu memang tujuan auto-watch.
        return True, f"tayang {played}s / minta {dur}s ({pct}% dari durasi), video posisi {round(last_t)}s" \
                     + (f", like: {like_res}" if like_res else "")


class Orchestrator:
    """Kelola worker + bagi item antrean + retry. State 'running' disimpan di DB."""

    def __init__(self, db):
        self.db = db
        self.lock = threading.RLock()
        self.workers = {}
        self.running = False
        self.stopping = False
        self.retry_max = 3
        self.mode = "all"
        self.round = 1           # putaran ke-berapa (looping)
        self.loop_enabled = False
        self.loop_count = 0      # 0 = tanpa batas
        self.loop_pause = 30
        # status per putaran: jumlah job selesai & jumlah akun yang sudah menuntaskan putaran
        self._round_done = 0
        self._round_all = 0
        self._seq = 0            # nomor urut job di putaran ini (dipakai ambil item berikutnya)
        self._round_finished = set()   # dipakai tes lama; tiap akun punya nomor putaran sendiri
        self._loop_stop = False        # True = putaran berhenti, semua worker harus keluar
        self._round_gate = threading.Lock()
        self._round_cond = threading.Condition(self._round_gate)
        self.split_map = {}      # aid -> set(item_id) kalau mode split
        self._claimed = {}       # item_id -> aid sedang dipakai
        self._jobs_per_item = {}  # item_id -> {aid: hasil}
        self._done_items = set()
        self._cleanup_lock = threading.Lock()

    # ---- start / stop ----
    def is_running(self):
        return self.running and not self.stopping

    def start(self, accounts, settings):
        with self.lock:
            if self.running:
                return False, "sudah berjalan"
            accs = [a for a in accounts if a["enabled"]]
            if not accs:
                return False, "tidak ada akun aktif"
            settings = dict(settings)
            settings["app_dir"] = str(data_dir())
            self.mode = settings.get("mode", "all")
            self.retry_max = int(settings.get("retry_max", 3))
            self.stopping = False
            self._done_items = set()
            self._claimed = {}
            self._jobs_per_item = {}
            self.round = 1
            self.loop_enabled = bool(settings.get("loop_enabled"))
            self.loop_count = int(settings.get("loop_count", 0) or 0)
            self.loop_pause = int(settings.get("loop_pause", 30) or 0)
            self._loop_stop = False
            self._reset_round()

            # reset status item supaya run baru tidak meneruskan status run lama
            for it in self.db.queue():
                self.db.update_item(it["id"], status="waiting", retries=0)

            order = self.db.queue()
            if self.mode == "split" and order:
                # round-robin, item 1..n ke akun 1..n bergiliran
                accs_sorted = sorted(accs, key=lambda a: a["id"])
                self.split_map = {a["id"]: set() for a in accs_sorted}
                for i, it in enumerate(order):
                    self.split_map[accs_sorted[i % len(accs_sorted)]["id"]].add(it["id"])
            else:
                self.split_map = {}

            self.running = True
            self.workers = {}
            for a in accs:
                if len(self.workers) >= int(settings.get("max_workers", 5)):
                    self.db.log(f"Akun '{a['name']}' tidak dijalankan: batas worker tercapai", a["id"], level="warn")
                    break
                self.workers[a["id"]] = Worker(self, a, settings)
            self._round_all = len(self.workers)
            for w in self.workers.values():
                w.start()
            loop_txt = (f", looping {'tanpa batas' if not self.loop_count else str(self.loop_count) + 'x'}"
                        if self.loop_enabled else ", tanpa looping")
            self.db.log(f"Run dimulai: {len(self.workers)} akun, mode={self.mode}, "
                        f"{len(order)} item antrean{loop_txt}")
            return True, f"{len(self.workers)} worker jalan{loop_txt}"

    def _reset_round(self, locked=False):
        """Reset status putaran. locked=True kalau _round_cond sudah dipegang pemanggil."""
        if locked:
            self._round_done = 0
            self._round_all = len(self.workers)
            self._round_finished = set()
            return
        with self._round_gate:
            self._round_done = 0
            self._round_all = len(self.workers)
            self._round_finished = set()

    def round_end(self, worker):
        """Akun ini sudah menuntaskan putarannya sendiri.

        Kembalikan True kalau worker boleh lanjut ke putaran berikutnya, False kalau berhenti.
        Tiap akun punya nomor putaran sendiri: begitu item terakhir untuk AKUN INI selesai,
        dia langsung masuk putaran berikutnya tanpa menunggu akun lain. Itu bikin worker
        cepat tidak menganggur di belakang akun yang lambat.
        """
        with self._round_gate:
            if not self.db.queue():
                # antrean kosong: jangan berputar-putar tanpa pekerjaan
                self.db.log("Antrean kosong -> berhenti", worker.aid)
                self._loop_stop = True
                self._round_cond.notify_all()
                return False
            if self.stopping or self._loop_stop:
                return False
            nxt = worker.round + 1
            if not self.loop_enabled:
                self.db.log(f"Putaran {worker.round} selesai (akun ini); looping mati -> berhenti",
                            worker.aid)
                return False
            if self.loop_count and nxt > self.loop_count:
                self.db.log(f"Putaran {worker.round} selesai; batas {self.loop_count} putaran "
                            f"tercapai -> berhenti", worker.aid)
                return False
            worker.round = nxt
            self.round = max(self.round, nxt)
            self.db.log(f"=== Putaran {nxt}"
                        + (f" dari {self.loop_count}" if self.loop_count else " (tanpa batas)")
                        + f" dimulai untuk akun ini; jeda {self.loop_pause}s ===", worker.aid)
        if self.loop_pause:
            # jeda di luar lock supaya Stop dan worker lain tidak ikut menunggu
            for _ in range(self.loop_pause):
                if self.stopping or self._loop_stop:
                    return False
                time.sleep(1)
        return True

    def stop(self, hard=False):
        with self.lock:
            if not self.running:
                return False, "tidak berjalan"
            self.stopping = True
            for w in self.workers.values():
                w.send("stop")
        with self._round_cond:
            self._round_cond.notify_all()   # bangunkan worker yang menunggu akhir putaran
        if hard:
            self.cleanup_now()
        return True, "stop diproses"

    def cleanup_now(self):
        """Join worker sekali saja (idempoten), dipakai stop(hard) dan on_worker_exit."""
        with self._cleanup_lock:
            if not self.workers:
                self.running = False
                self.stopping = False
                return
            self._join_and_cleanup()

    def pause(self):
        for w in self.workers.values():
            w.send("pause")
        return True, "dijeda"

    def resume(self):
        if not self.running:
            return False, "tidak berjalan"
        for w in self.workers.values():
            w.send("resume")
        return True, "dilanjutkan"

    def stop_account(self, aid):
        w = self.workers.get(aid)
        if not w:
            return False, "akun tidak punya worker aktif"
        w.send("stop")
        return True, "akun dihentikan"

    def pause_account(self, aid):
        w = self.workers.get(aid)
        if not w:
            return False, "akun tidak punya worker aktif"
        w.send("pause")
        return True, "akun dijeda"

    def resume_account(self, aid):
        w = self.workers.get(aid)
        if not w:
            return False, "akun tidak punya worker aktif"
        w.send("resume")
        return True, "akun dilanjutkan"

    def _join_and_cleanup(self):
        """Worker menutup browser + playwright-nya sendiri di finally; di sini hanya join.

        Melewati worker yang memanggil cleanup ini sendiri: join thread diri sendiri
        melempar RuntimeError dan membuat pembersihan berhenti di tengah jalan (gejala:
        browser tidak pernah ditutup saat Stop ditekan dari worker terakhir).
        """
        me = threading.current_thread()
        for w in list(self.workers.values()):
            if w is me:
                continue
            try:
                w.join(timeout=25)
            except RuntimeError:
                pass
            except Exception:
                pass
        self.running = False
        self.stopping = False
        self.workers = {}
        self.db.log("Semua worker berhenti; browser ditutup")

    # ---- pembagian item ----
    def is_drained(self, worker=None):
        """True kalau tidak ada item lagi yang bisa diklaim worker mana pun di putarannya."""
        with self.lock:
            items = self.db.queue()
            if not items:
                return True
            for aid, w in self.workers.items():
                if worker is not None and aid != worker.aid:
                    continue
                if w.done:
                    continue
                mine = {j["item_id"] for j in self.db.jobs_round(w.round, aid)}
                for it in items:
                    if it["id"] in mine:
                        continue
                    if self._item_allowed(aid, it["id"]):
                        return False
            return True

    def _item_allowed(self, aid, iid):
        if self.mode != "split":
            return True
        return iid in self.split_map.get(aid, set())

    def claim(self, worker, page):
        """Item berikutnya di PUTARAN INI yang belum dikerjakan worker ini.

        Kunci eksklusi per (akun, putaran): dalam satu putaran tiap akun memutar tiap item
        sekali; di putaran berikutnya item yang sama boleh diambil lagi. Di mode 'all'
        semua akun memang memutar seluruh antrean - itu paralelismenya.
        """
        aid = worker.aid
        with self.lock:
            rnd = worker.round
            mine = {j["item_id"] for j in self.db.jobs_round(rnd, aid)}
            for it in self.db.queue():
                iid = it["id"]
                if iid in mine:
                    continue
                if not self._item_allowed(aid, iid):
                    continue
                self.db.update_item(iid, status="running")
                worker.item_id = iid
                return it
        return None

    def release(self, worker, item, ok, msg):
        iid = item["id"]
        with self.lock:
            jobs = self.db.jobs_for_item(iid)
            results = {}
            for j in jobs:
                results.setdefault(j["account_id"], []).append(j["result"])
            targets = self._target_accounts(iid)
            all_done = all(
                any(r in ("done",) for r in results.get(a, [])) or
                len([r for r in results.get(a, []) if r in ("failed", "interrupted")]) >= self.retry_max
                for a in targets
            )
            any_done = any("done" in v for v in results.values())
            any_fail = any(("failed" in v or "interrupted" in v) for v in results.values())
            if any_fail and not all_done:
                st = "partial" if any_done else "failed"
            elif all_done and any_done:
                st = "done"
            elif all_done:
                st = "failed"
            else:
                st = "running"
            retries = len(results.get(worker.aid, []))
            self.db.update_item(iid, status=st, retries=retries)
            # progres putaran: job selesai di putaran akun ini (dipakai dashboard saat looping)
            rows = self.db.c.execute(
                "SELECT result FROM jobs WHERE round=?", (worker.round,)).fetchall()
            with self._round_gate:
                self._round_done = sum(1 for r in rows if r["result"] in ("done", "failed",
                                                                         "interrupted"))
                self._round_all = len(self.workers) * len(self.db.queue())
        worker.remaining = 0.0

    def _target_accounts(self, iid):
        if self.mode == "split":
            return [a for a, ids in self.split_map.items() if iid in ids]
        return list(self.workers.keys())

    def on_worker_ready(self, worker):
        pass

    def on_worker_exit(self, worker):
        with self.lock:
            alive = [w for w in self.workers.values() if not w.done]
            if self.running and not self.stopping and not alive:
                self.db.log("Semua worker selesai / berhenti")
                threading.Thread(target=self.cleanup_now, daemon=True).start()

    # ---- status ----
    def status(self):
        with self.lock:
            items = self.db.queue()
            done = sum(1 for i in items if i["status"] == "done")
            failed = sum(1 for i in items if i["status"] in ("failed", "partial"))
            running = sum(1 for i in items if i["status"] == "running")
            ws = []
            for w in self.workers.values():
                acc = self.db.account(w.aid) or {}
                cur = self.db.item(w.item_id) if w.item_id else None
                ws.append({
                    "id": w.aid,
                    "name": acc.get("name", f"#{w.aid}"),
                    "status": acc.get("status", "?"),
                    "busy": w.item_id is not None and not w.paused,
                    "paused": w.paused,
                    "done": w.done,
                    "item_id": w.item_id,
                    "url": (cur or {}).get("url", ""),
                    "remaining": round(w.remaining, 1),
                    "round": w.round,
                    "error": acc.get("last_error", ""),
                })
            return {
                "running": self.running, "stopping": self.stopping,
                "mode": self.mode, "workers": ws,
                "total": len(items), "done": done, "failed": failed, "active": running,
                "round": self.round, "loop": self.loop_enabled,
                "loop_count": self.loop_count,
                "round_done": self._round_done, "round_total": self._round_all,
            }
