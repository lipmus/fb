"""Tes auto_like tanpa FB: halaman lokal dengan tombol Like meniru FB.

Jalankan: py -3.12 tests\\autolike.py
"""
import os
import shutil
import socket
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp(prefix="faw-like-"))
os.environ["FAW_DATA_DIR"] = str(TMP / "data")
os.environ["FAW_IO_DIR"] = str(TMP / "io")

FAIL = []


def check(name, cond, extra=""):
    print(("  OK   " if cond else "  FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


# tombol Like meniru FB: aria-label berubah jadi "Remove Like" setelah diklik
PAGE = """<html><body><div id="box" style="width:400px;height:400px">
<div id="likebtn" aria-label="Like" tabindex="0"
  style="width:100px;height:40px;cursor:pointer">Like</div></div>
<script>
document.getElementById('likebtn').addEventListener('click', function(){
  this.setAttribute('aria-label', 'Remove Like');
  this.textContent = 'Like (on)';
});
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main():
    from app.runner import auto_like
    from playwright.sync_api import sync_playwright

    port = free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        pg = b.new_page()
        pg.goto(f"http://127.0.0.1:{port}/")
        pg.wait_for_timeout(300)

        r1 = auto_like(pg)
        check("klik pertama -> liked", r1 == "liked", r1)
        r2 = auto_like(pg)
        check("sudah like -> already (tidak dobel klik)", r2 == "already", r2)

        pg.reload()
        pg.wait_for_timeout(300)
        r3 = auto_like(pg)
        check("reload -> liked lagi", r3 == "liked", r3)

        # halaman tanpa tombol -> none
        pg.goto("http://127.0.0.1:%d/none" % port)
        pg.wait_for_timeout(200)
        pg.evaluate("document.body.innerHTML='<p>kosong</p>'")
        r4 = auto_like(pg)
        check("tanpa tombol -> none", r4 == "none", r4)
        b.close()

    httpd.shutdown()
    shutil.rmtree(TMP, ignore_errors=True)
    print("\n" + "=" * 55)
    if FAIL:
        print(f"GAGAL {len(FAIL)}: " + ", ".join(FAIL))
        return 1
    print("TES AUTO LIKE LULUS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
