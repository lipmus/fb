"""Ambil semua link reel dari satu halaman FB (profil / reels tab / video tab).

Pakai sesi akun yang sudah login (context Chrome yang sama dengan runner), buka halaman,
kumpulkan /reel/<id> dari DOM + dari respons GraphQL, scroll sampai tidak ada link baru.
Hasil ditulis ke Excel supaya bisa dimasukkan ke antrean nonton.
"""
import json
import re
import threading
import time
from pathlib import Path

from .downloader import canon_reel
from .io_paths import io_dir
from .paths import data_dir, session_path
from .runner import dismiss_cookie_wall, gotoC, launch

REEL_RE = re.compile(r"/reel/(\d{6,})")

# ambil href mentah + teks di body (FB kadang menyembunyikan href asli di span anchor)
DOM_JS = """
() => {
  const out = [];
  for (const a of document.querySelectorAll('a[href*="/reel/"]')) out.push(a.href);
  for (const m of document.body.innerText.matchAll(/facebook\\.com\\/reel\\/(\\d{6,})/g))
    out.push('https://www.facebook.com/reel/' + m[1]);
  return out;
}
"""


def reels_from_payload(text):
    """Cari id reel di blob JSON/HTML respons (FB escape slash jadi \\/). Kembalikan list URL kanonik."""
    if not text:
        return []
    text = text.replace("\\/", "/")   # JSON escape -> slash asli
    return [f"https://www.facebook.com/reel/{m}/" for m in REEL_RE.findall(text)]


class Grabber:
    def __init__(self):
        self.state = {}
        self._lock = threading.Lock()

    def _set(self, **kw):
        with self._lock:
            self.state.update(kw)

    def status(self):
        with self._lock:
            return dict(self.state)

    def start(self, page_url, account_id=None, max_scroll=200, pause_ms=1800):
        page_url = (page_url or "").strip()
        if not page_url.startswith("http"):
            return {"ok": False, "error": "isi URL halaman FB (https://...)"}
        key = f"grab_{int(time.time())}"
        self._set(key=key, running=True, page_url=page_url, found=0, scroll=0,
                  error="", done=False, urls=[], xlsx="", stop=False)
        threading.Thread(target=self._run, args=(key, page_url, account_id,
                                                 int(max_scroll), int(pause_ms)),
                         daemon=True).start()
        return {"ok": True, "key": key}

    def stop(self):
        self._set(stop=True)
        return {"ok": True}

    def export(self, urls=None):
        """Tulis Excel dari hasil terakhir. Kolom 'url' kompatibel impor antrean."""
        urls = urls if urls is not None else (self.status().get("urls") or [])
        if not urls:
            return {"ok": False, "error": "belum ada hasil untuk diekspor"}
        from .xlsxio import write_reels
        out = io_dir() / f"reels_{time.strftime('%Y%m%d_%H%M%S')}.xlsx"
        write_reels(out, urls)
        return {"ok": True, "path": str(out), "count": len(urls)}

    def _run(self, key, page_url, account_id, max_scroll, pause_ms):
        from playwright.sync_api import sync_playwright
        urls = {}   # id -> url kanonik, urutan sesuai penemuan
        try:
            acc = None
            from .db import DB
            from .paths import db_path
            db = DB(db_path())
            if account_id:
                acc = db.account(int(account_id))
            else:
                for a in db.accounts():
                    if session_path(data_dir(), a["id"]).exists():
                        acc = a
                        break
            if not acc:
                self._set(running=False, done=True,
                          error="tidak ada akun dengan sesi login tersimpan")
                return
            if not session_path(data_dir(), acc["id"]).exists():
                self._set(running=False, done=True,
                          error=f"akun {acc['name']} belum login")
                return
            from .crypto import load as sess_load
            state = json.loads(sess_load(session_path(data_dir(), acc["id"])))
            settings = db.settings()
            with sync_playwright() as pw:
                b = pw.chromium.launch(channel="chrome",
                                      headless=bool(settings.get("headless")),
                                      args=["--disable-blink-features=AutomationControlled",
                                            "--no-first-run", "--no-default-browser-check"])
                ctx = launch(b, acc, settings, state)
                page = ctx.new_page()

                def on_resp(resp):
                    try:
                        ct = (resp.headers or {}).get("content-type", "")
                        if "json" not in ct and "html" not in ct:
                            return
                        for u in reels_from_payload(resp.text()):
                            rid = u.rsplit("/", 2)[1]
                            urls.setdefault(rid, u)
                    except Exception:
                        pass   # body yang sudah dibuang / bukan teks

                page.on("response", on_resp)
                gotoC(page, page_url)
                page.wait_for_timeout(3000)
                dismiss_cookie_wall(page)

                stale = 0
                for i in range(max_scroll):
                    if self.status().get("stop"):
                        break
                    try:
                        for href in page.evaluate(DOM_JS):
                            u = canon_reel(href)
                            m = re.search(r"/reel/(\d+)", u)
                            if m:
                                urls.setdefault(m.group(1), u)
                    except Exception:
                        pass
                    before = len(urls)
                    page.mouse.wheel(0, 2400 + (i % 3) * 400)
                    page.wait_for_timeout(pause_ms)
                    self._set(found=len(urls), scroll=i + 1, urls=list(urls.values()))
                    if len(urls) == before:
                        stale += 1
                        if stale >= 6:   # 6 scroll tanpa link baru = habis
                            break
                    else:
                        stale = 0
                ctx.close()
                b.close()
            result = list(urls.values())
            xlsx = ""
            if result:
                from .xlsxio import write_reels
                p = io_dir() / f"reels_{time.strftime('%Y%m%d_%H%M%S')}.xlsx"
                write_reels(p, result)
                xlsx = str(p)
            self._set(running=False, done=True, urls=result, found=len(result),
                      xlsx=xlsx, error="" if result else "tidak ada reel ditemukan di halaman itu")
        except Exception as e:
            self._set(running=False, done=True, error=f"{type(e).__name__}: {e}")
