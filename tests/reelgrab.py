"""Tes grab reel tanpa FB: parser payload + scan DOM + export Excel, pakai server lokal.

Jalankan: py -3.12 tests\\reelgrab.py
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
TMP = Path(tempfile.mkdtemp(prefix="faw-grab-"))
os.environ["FAW_DATA_DIR"] = str(TMP / "data")
os.environ["FAW_IO_DIR"] = str(TMP / "io")

FAIL = []


def check(name, cond, extra=""):
    print(("  OK   " if cond else "  FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


# halaman tiruan: reel ditambahkan dinamis tiap scroll (seperti FB lazy-load)
PAGE = """<html><body><div id="root"><h1>Halaman uji</h1></div>
<script>
let n = 0;
function addBatch(){
  const root = document.getElementById('root');
  for (let i = 0; i < 3; i++){
    n++;
    const a = document.createElement('a');
    a.href = 'https://www.facebook.com/reel/' + (1000000000 + n) + '/?s=share&__cft__=abc';
    a.textContent = 'reel ' + n;
    root.appendChild(a);
  }
}
addBatch();
// trigger lazy-load: wheel/scroll seperti browser sungguhan
addEventListener('wheel', () => { if (document.body.scrollHeight < 6000) addBatch(); });
addEventListener('scroll', () => { if (document.body.scrollHeight < 6000) addBatch(); });
for (let i = 0; i < 40; i++) document.body.appendChild(document.createElement('div'));
</script></body></html>"""

PAYLOAD = ('{"node":{"shortcode":"reel","id":"1234567890",'
           '"video_view_url":"https:\\/\\/www.facebook.com\\/reel\\/1234567890\\/"}}')


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/data"):
            body, ctype = PAYLOAD.encode(), "application/json"
        else:
            body, ctype = PAGE.encode(), "text/html"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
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
    from app.downloader import canon_reel
    from app.reelgrab import DOM_JS, Grabber, reels_from_payload
    from app.xlsxio import read_rows

    print("\n== canon_reel ==")
    check("path polos",
          canon_reel("https://www.facebook.com/reel/123456789/") ==
          "https://www.facebook.com/reel/123456789/")
    check("username di depan id",
          canon_reel("https://www.facebook.com/username/reel/987654321/?s=share") ==
          "https://www.facebook.com/reel/987654321/")
    check("id dari query s=",
          canon_reel("https://www.facebook.com/share/r/abc/?s=555666777") ==
          "https://www.facebook.com/reel/555666777/")
    check("bukan URL -> kosong", canon_reel("halo") == "")

    print("\n== parser payload respons ==")
    got = reels_from_payload(PAYLOAD)
    check("id dari JSON GraphQL", got == ["https://www.facebook.com/reel/1234567890/"], str(got))
    check("payload kosong aman", reels_from_payload("") == [])

    print("\n== scan DOM halaman lokal ==")
    from playwright.sync_api import sync_playwright
    port = free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        pg = b.new_page()
        pg.goto(f"http://127.0.0.1:{port}/")
        pg.wait_for_timeout(500)
        hrefs = pg.evaluate(DOM_JS)
        ids = {canon_reel(h) for h in hrefs}
        check("DOM scan menemukan link reel", len(ids) >= 3, f"{len(ids)} unik")
        check("query pelacak sudah dibuang",
              all("__cft__" not in u for u in ids if u))
        # scroll memicu batch baru
        pg.mouse.wheel(0, 3000)
        pg.wait_for_timeout(400)
        hrefs2 = pg.evaluate(DOM_JS)
        check("scroll menambah link baru", len(hrefs2) > len(hrefs), f"{len(hrefs)} -> {len(hrefs2)}")
        b.close()
    httpd.shutdown()

    print("\n== export Excel ==")
    g = Grabber()
    urls = ["https://www.facebook.com/reel/111111111/", "https://www.facebook.com/reel/222222222/"]
    r = g.export(urls)
    check("file Excel dibuat", r.get("ok") and Path(r["path"]).exists(), r.get("path", ""))
    rows = read_rows(r["path"], ["url", "reel_id"])
    check("isi Excel 2 baris", len(rows) == 2, str(len(rows)))
    check("kolom url kompatibel impor antrean",
          rows and str(rows[0].get("url", "")).startswith("https://www.facebook.com/reel/"))

    shutil.rmtree(TMP, ignore_errors=True)
    print("\n" + "=" * 55)
    if FAIL:
        print(f"GAGAL {len(FAIL)}: " + ", ".join(FAIL))
        return 1
    print("TES GRAB REEL LULUS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
