"""Tests for the Windows server. Standard library only:

    python app/windows/test_server.py

Each test starts the real server on a free port with a throwaway data folder. Kiwix and Ollama are
replaced by small fake servers, so the tests run with no library and no AI model installed.
"""

import http.client
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server  # noqa: E402

for k in ("OFFGRID_DATA", "OFFGRID_LIBRARY", "OFFGRID_PACKS", "OFFGRID_CONTENT", "OFFGRID_PORT"):
    os.environ.pop(k, None)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------- fakes

ARTICLES = {
    "/content/fieldbook_test/A/Water_purification": "<html><head><style>x{}</style></head><body><h1>Water purification</h1>"
        "<p>Bring water to a rolling boil for one minute to kill germs. At high altitude boil for three minutes.</p></body></html>",
    "/content/fieldbook_test/A/Bleach": "<html><body><p>Add 8 drops of plain unscented bleach per gallon of clear water and wait 30 minutes.</p></body></html>",
}
RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Search</title>
<item><title>Water purification</title><link>/content/fieldbook_test/A/Water_purification</link>
<description>Bring <b>water</b> to a rolling boil</description><book><title>Test Library</title></book></item>
<item><title>Bleach</title><link>/content/fieldbook_test/A/Bleach</link>
<description>8 drops of bleach per gallon of <b>water</b></description><book><title>Test Library</title></book></item>
</channel></rss>"""


class FakeKiwix(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        FakeKiwix.seen.append(self.path)
        path = self.path.split("?")[0]
        if path == "/":
            body, ctype, code = b"<html><body>Welcome to the library</body></html>", "text/html", 200
        elif path == "/search":
            body, ctype, code = RSS.encode(), "application/rss+xml", 200
        elif path in ARTICLES:
            body, ctype, code = ARTICLES[path].encode(), "text/html", 200
        elif path == "/skin/test.css":
            body, ctype, code = b"body{}", "text/css", 200
        else:
            body, ctype, code = b"no", "text/plain", 404
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeOllama(BaseHTTPRequestHandler):
    requests = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/api/version":
            body = b'{"version":"0.0.0-test"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        FakeOllama.requests.append(json.loads(self.rfile.read(n)))
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        for piece in ("Boil it ", "for one minute [1]", "."):
            self.wfile.write((json.dumps({"message": {"role": "assistant", "content": piece}, "done": False}) + "\n").encode())
            self.wfile.flush()
        self.wfile.write(b'{"message":{"role":"assistant","content":""},"done":true}\n')


class FakeProc:
    """Stands in for a started process: still running, can be terminated."""

    def __init__(self, srv):
        self.srv, self.returncode = srv, None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 0
        self.srv.shutdown()
        self.srv.server_close()


def start_fake(handler, port):
    srv = ThreadingHTTPServer(("127.0.0.1", port), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# ---------------------------------------------------------------- base

class Base(unittest.TestCase):
    config = {}

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fieldbook-test-")
        self.data = os.path.join(self.tmp, "data")
        self.kiwix_port, self.ollama_port = free_port(), free_port()
        cfg = {"kiwix_url": "http://127.0.0.1:%d/" % self.kiwix_port,
               "ollama_url": "http://127.0.0.1:%d" % self.ollama_port, "ollama_app": ""}
        cfg.update(self.config)
        self.cfg = server.Config(self.data, cfg)
        self.app = server.App(self.cfg)
        self.srv = server.make_server(self.app, "127.0.0.1", 0)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.fakes = []

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.app.kiwix.stop()
        for f in self.fakes:
            try:
                f.shutdown()
                f.server_close()
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def req(self, method, path, body=None, headers=None, port=None, host=None):
        c = http.client.HTTPConnection(host or "127.0.0.1", port or self.port, timeout=30)
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, dict((k.lower(), v) for k, v in r.getheaders()), data

    def write(self, rel, data):
        p = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode())
        return p


W = {"X-OffGrid": "1", "Content-Type": "application/json"}


# ---------------------------------------------------------------- screens and files

class TestScreens(Base):
    def test_root_redirects_to_shell(self):
        code, h, _ = self.req("GET", "/")
        self.assertEqual(code, 302)
        self.assertEqual(h["location"], "/hub/index.html")

    def test_shell_gets_windows_addon(self):
        code, h, body = self.req("GET", "/hub/index.html")
        self.assertEqual(code, 200)
        self.assertIn("text/html", h["content-type"])
        self.assertIn(b'<script src="/win/shell.js"></script>', body)
        self.assertIn(b"Off-Grid Fieldbook", body)

    def test_screens_and_addon_files(self):
        for p in ("/hub/home.html", "/hub/place.html", "/hub/learn.html", "/hub/ui.css", "/hub/og.js",
                  "/hub/data/scenarios.json", "/hub/data/regions.json", "/maps/index.html", "/maps/lib/pmtiles.js",
                  "/win/shell.js", "/win/ask.html"):
            code, _, body = self.req("GET", p)
            self.assertEqual(code, 200, p)
            self.assertTrue(body, p)

    def test_paths_cannot_leave_the_app(self):
        for p in ("/hub/../../README.md", "/hub/%2e%2e/%2e%2e/README.md", "/hub/..%5c..%5cREADME.md",
                  "/learn/../../../LICENSE", "/media/..%2fconfig.json", "/hub/.hidden"):
            code, _, _ = self.req("GET", p)
            self.assertEqual(code, 404, p)

    def test_learn_index_built_without_swift(self):
        code, _, body = self.req("GET", "/learn/catalog.json")
        self.assertEqual(code, 200)
        cat = json.loads(body)
        rpo = next(e for e in cat if e["slug"] == "ready-power-outage")
        self.assertTrue(rpo["md"])
        code, _, body = self.req("GET", "/learn/search-index.json")
        self.assertEqual(code, 200)
        self.assertTrue(any(x["s"] == "ready-power-outage" for x in json.loads(body)))
        code, _, body = self.req("GET", "/learn/ready-power-outage/index.md")
        self.assertEqual(code, 200)
        self.assertGreater(len(body), 200)

    def test_manifest_shape(self):
        code, _, body = self.req("GET", "/api/manifest")
        self.assertEqual(code, 200)
        m = json.loads(body)
        for k in ("books", "zims", "maps", "docs", "kiwix"):
            self.assertIn(k, m)
        self.assertEqual(m["kiwix"], "")      # reader not running

    def test_head_and_unknown_method(self):
        code, h, body = self.req("HEAD", "/hub/ui.css")
        self.assertEqual(code, 200)
        self.assertEqual(body, b"")
        self.assertGreater(int(h["content-length"]), 100)
        code, _, _ = self.req("POST", "/hub/ui.css", b"x")
        self.assertEqual(code, 405)

    def test_data_folder_created(self):
        for sub in ("media", "backups", "packs", "content"):
            self.assertTrue(os.path.isdir(os.path.join(self.data, sub)), sub)
        self.assertTrue(os.path.isfile(os.path.join(self.data, "config.json")))

    def test_map_addon_and_status(self):
        code, _, body = self.req("GET", "/maps/index.html")
        self.assertEqual(code, 200)
        self.assertIn(b'<script src="/win/map.js"></script>', body)
        code, _, body = self.req("GET", "/maps/")
        self.assertIn(b"/win/map.js", body)
        code, _, body = self.req("GET", "/win/map.js")
        self.assertEqual(code, 200)
        self.assertIn(b"No offline maps yet", body)
        s = json.loads(self.req("GET", "/api/setup/status")[2])
        self.assertIn("packRoots", s)
        self.assertEqual(s["mapsNote"], "")

    def test_unknown_host_name_refused(self):
        code, _, _ = self.req("GET", "/api/data/records.json", headers={"Host": "evil.example:8700"})
        self.assertEqual(code, 403)
        code, _, _ = self.req("GET", "/api/manifest", headers={"Host": "localhost:8700"})
        self.assertEqual(code, 200)


# ---------------------------------------------------------------- records

class TestRecords(Base):
    def test_revision_matches_the_mac_app(self):
        # 64-bit FNV-1a, the same function as Records.swift
        self.assertEqual(server.revision(None), "0")
        self.assertEqual(server.revision(b""), "cbf29ce484222325")
        self.assertEqual(server.revision(b"a"), "af63dc4c8601ec8c")

    def test_read_empty(self):
        code, h, body = self.req("GET", "/api/data/records.json")
        self.assertEqual((code, body, h["x-rev"]), (200, b"null", "0"))

    def test_write_read_and_revision_conflict(self):
        doc1 = {"version": 2, "items": [{"id": "a1", "name": "Rain barrel"}]}
        code, h, _ = self.req("PUT", "/api/data/records.json", doc1, W)
        self.assertEqual(code, 200)
        rev1 = h["x-rev"]
        code, h, body = self.req("GET", "/api/data/records.json")
        self.assertEqual(json.loads(body), doc1)
        self.assertEqual(h["x-rev"], rev1)
        self.assertEqual(rev1, server.revision(body))
        # a save based on the current revision works
        doc2 = {"version": 2, "items": [{"id": "a1", "name": "Rain barrel 2"}]}
        code, h, _ = self.req("PUT", "/api/data/records.json", doc2, dict(W, **{"X-OffGrid-Base": rev1}))
        self.assertEqual(code, 200)
        rev2 = h["x-rev"]
        # a second screen still holding rev1 is refused and told the current revision
        stale = {"version": 2, "items": []}
        code, h, body = self.req("PUT", "/api/data/records.json", stale, dict(W, **{"X-OffGrid-Base": rev1}))
        self.assertEqual(code, 409)
        self.assertEqual(json.loads(body), {"error": "changed"})
        self.assertEqual(h["x-rev"], rev2)
        code, _, body = self.req("GET", "/api/data/records.json")
        self.assertEqual(json.loads(body), doc2)       # nothing was overwritten

    def test_new_file_with_base_zero(self):
        code, _, _ = self.req("PUT", "/api/data/other.json", {"a": 1}, dict(W, **{"X-OffGrid-Base": "0"}))
        self.assertEqual(code, 200)
        code, _, _ = self.req("PUT", "/api/data/other.json", {"a": 2}, dict(W, **{"X-OffGrid-Base": "0"}))
        self.assertEqual(code, 409)

    def test_writes_need_header_and_valid_json(self):
        code, _, _ = self.req("PUT", "/api/data/records.json", {"items": []}, {"Content-Type": "application/json"})
        self.assertEqual(code, 403)
        code, _, _ = self.req("PUT", "/api/data/records.json", b"{not json", W)
        self.assertEqual(code, 403)
        code, _, _ = self.req("GET", "/api/data/..%2fconfig.json")
        self.assertEqual(code, 400)
        self.assertFalse(os.path.exists(os.path.join(self.data, "records.json")))

    def test_backups_keep_40(self):
        for i in range(45):
            code, _, _ = self.req("PUT", "/api/data/records.json", {"version": 2, "items": [], "n": i}, W)
            self.assertEqual(code, 200)
        baks = [f for f in os.listdir(os.path.join(self.data, "backups")) if f.endswith("-records.json")]
        self.assertEqual(len(baks), 40)
        newest = sorted(baks)[-1]
        with open(os.path.join(self.data, "backups", newest), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["n"], 43)    # the version before the last save

    def test_parallel_saves_both_survive(self):
        """Two screens saving at once: the revision check makes the loser merge and retry, like og.js does."""
        self.req("PUT", "/api/data/records.json", {"version": 2, "items": []}, W)

        def screen(item):
            for _ in range(50):
                _, h, body = self.req("GET", "/api/data/records.json")
                doc = json.loads(body)
                doc["items"].append(item)
                code, _, _ = self.req("PUT", "/api/data/records.json", doc, dict(W, **{"X-OffGrid-Base": h["x-rev"]}))
                if code == 200:
                    return
                time.sleep(0.01)
        ts = [threading.Thread(target=screen, args=({"id": "s%d" % i},)) for i in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        _, _, body = self.req("GET", "/api/data/records.json")
        self.assertEqual(sorted(x["id"] for x in json.loads(body)["items"]), ["s%d" % i for i in range(6)])

    def test_too_big(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest("PUT", "/api/data/records.json")
        c.putheader("X-OffGrid", "1")
        c.putheader("Content-Length", str(server.MAX_BODY + 1))
        c.endheaders()
        r = c.getresponse()
        self.assertEqual(r.status, 413)
        c.close()


class TestMedia(Base):
    def test_upload_and_range(self):
        img = bytes(range(256)) * 10
        code, _, body = self.req("POST", "/api/media", img, {"X-OffGrid": "1", "Content-Type": "image/png"})
        self.assertEqual(code, 200)
        url = json.loads(body)["url"]
        self.assertRegex(url, r"^/media/[0-9a-f-]{36}\.png$")
        code, h, body = self.req("GET", url)
        self.assertEqual((code, body, h["content-type"]), (200, img, "image/png"))
        code, h, body = self.req("GET", url, headers={"Range": "bytes=100-199"})
        self.assertEqual((code, body, h["content-range"]), (206, img[100:200], "bytes 100-199/2560"))

    def test_upload_refused_without_header(self):
        code, _, _ = self.req("POST", "/api/media", b"x", {"Content-Type": "image/png"})
        self.assertEqual(code, 403)


# ---------------------------------------------------------------- maps

class TestMaps(Base):
    def setUp(self):
        self.blob = bytes((i * 7) % 256 for i in range(5000))
        super().setUp()

    @property
    def config(self):
        root = os.path.join(tempfile.gettempdir(), "fieldbook-maps-%d" % os.getpid())
        return {"pack_roots": [os.path.join(root, "packs")], "maps_dirs": [os.path.join(root, "maps")]}

    def make_pack(self):
        root = self.cfg["pack_roots"][0]
        d = os.path.join(root, "texas")
        os.makedirs(os.path.join(d, "terrain", "5", "7"), exist_ok=True)
        with open(os.path.join(d, "pack.json"), "w") as f:
            json.dump({"slug": "texas", "name": "Texas", "parts": {"basemap": {"file": "basemap.pmtiles", "bytes": 5000}}}, f)
        with open(os.path.join(d, "basemap.pmtiles"), "wb") as f:
            f.write(self.blob)
        with open(os.path.join(d, "terrain", "5", "7", "12.png"), "wb") as f:
            f.write(b"\x89PNG fake")
        md = self.cfg["maps_dirs"][0]
        os.makedirs(md, exist_ok=True)
        with open(os.path.join(md, "home.pmtiles"), "wb") as f:
            f.write(self.blob)
        self.addCleanup(shutil.rmtree, os.path.dirname(root), True)

    def test_pack_list_and_range(self):
        self.make_pack()
        code, _, body = self.req("GET", "/api/packs")
        self.assertEqual(code, 200)
        self.assertEqual([p["slug"] for p in json.loads(body)], ["texas"])
        u = "/packs/texas/basemap.pmtiles"
        code, h, body = self.req("GET", u)
        self.assertEqual((code, len(body), h["accept-ranges"]), (200, 5000, "bytes"))
        code, h, body = self.req("GET", u, headers={"Range": "bytes=0-126"})       # what PMTiles reads first
        self.assertEqual((code, body, h["content-range"], h["content-length"]), (206, self.blob[:127], "bytes 0-126/5000", "127"))
        code, h, body = self.req("GET", u, headers={"Range": "bytes=4990-"})
        self.assertEqual((code, body), (206, self.blob[4990:]))
        code, h, body = self.req("GET", u, headers={"Range": "bytes=-16"})
        self.assertEqual((code, body, h["content-range"]), (206, self.blob[-16:], "bytes 4984-4999/5000"))
        code, h, body = self.req("GET", u, headers={"Range": "bytes=4000-99999"})
        self.assertEqual((code, len(body), h["content-range"]), (206, 1000, "bytes 4000-4999/5000"))
        code, h, _ = self.req("GET", u, headers={"Range": "bytes=6000-"})
        self.assertEqual((code, h["content-range"]), (416, "bytes */5000"))
        code, _, body = self.req("GET", u, headers={"Range": "bytes=1-2,5-6"})       # several ranges: whole file, like the Mac
        self.assertEqual((code, len(body)), (200, 5000))
        code, h, body = self.req("HEAD", u, headers={"Range": "bytes=0-9"})
        self.assertEqual((code, body, h["content-length"]), (206, b"", "10"))
        code, _, _ = self.req("HEAD", "/packs/texas/terrain/5/7/12.png")
        self.assertEqual(code, 200)

    def test_pack_paths_stay_inside(self):
        self.make_pack()
        for p in ("/packs/texas/../texas/pack.json", "/packs/texas/..%2f..%2fx", "/packs/nope/basemap.pmtiles", "/packs/texas"):
            code, _, _ = self.req("GET", p)
            self.assertIn(code, (404,), p)

    def test_loose_map_files(self):
        self.make_pack()
        code, _, body = self.req("GET", "/maps/maps.json")
        self.assertEqual(json.loads(body), ["home.pmtiles"])
        code, _, body = self.req("GET", "/maps/home.pmtiles", headers={"Range": "bytes=10-19"})
        self.assertEqual((code, body), (206, self.blob[10:20]))
        code, _, body = self.req("GET", "/api/manifest")
        self.assertEqual(json.loads(body)["maps"], ["home.pmtiles"])


# ---------------------------------------------------------------- plan pages

class TestPlan(Base):
    @property
    def config(self):
        return {"plans_dirs": [os.path.join(tempfile.gettempdir(), "fieldbook-plans-%d" % os.getpid())]}

    def test_plan_pages(self):
        d = self.cfg["plans_dirs"][0]
        os.makedirs(d, exist_ok=True)
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "01-Water.md"), "w", encoding="utf-8") as f:
            f.write("# Water\n- [ ] fill barrels\n")
        _, _, body = self.req("GET", "/api/manifest")
        docs = json.loads(body)["docs"]
        self.assertEqual(docs, [{"title": "01-Water", "path": "/docs/01-Water.md", "kind": "md"}])
        code, _, body = self.req("GET", "/docs/01-Water.md")
        self.assertEqual(code, 200)
        self.assertIn(b"fill barrels", body)


# ---------------------------------------------------------------- phones on the home network

class TestLan(Base):
    def setUp(self):
        super().setUp()
        self.app.lan = True
        self.req("PUT", "/api/data/records.json", {"version": 2, "items": [{"id": "x"}]}, W)
        self.app.fake_client_ip = "192.168.1.50"

    def test_phone_can_read_but_not_write(self):
        code, h, body = self.req("GET", "/api/data/records.json", headers={"Host": "192.168.1.10:8700"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["items"], [{"id": "x"}])
        code, _, _ = self.req("PUT", "/api/data/records.json", {"version": 2, "items": []},
                              dict(W, **{"X-OffGrid-Base": h["x-rev"], "Host": "192.168.1.10:8700"}))
        self.assertEqual(code, 403)
        code, _, _ = self.req("POST", "/api/media", b"img", {"X-OffGrid": "1", "Content-Type": "image/png"})
        self.assertEqual(code, 403)
        code, _, _ = self.req("POST", "/api/setup/cancel", b"{}", W)
        self.assertEqual(code, 403)
        _, _, body = self.req("GET", "/api/data/records.json")
        self.assertEqual(json.loads(body)["items"], [{"id": "x"}])
        self.assertEqual(os.listdir(os.path.join(self.data, "media")), [])

    def test_this_pc_can_still_write(self):
        self.app.fake_client_ip = None
        code, _, _ = self.req("PUT", "/api/data/records.json", {"version": 2, "items": []}, W)
        self.assertEqual(code, 200)

    def test_real_lan_socket(self):
        """Binds 0.0.0.0 and connects through this PC's own network address, when it has one."""
        ips = server.lan_addresses()
        if not ips:
            self.skipTest("no network address on this machine")
        self.app.fake_client_ip = None
        srv = server.make_server(self.app, "0.0.0.0", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.fakes.append(srv)
        port = srv.server_address[1]
        try:
            code, h, _ = self.req("GET", "/api/data/records.json", port=port, host=ips[0])
        except OSError as e:
            self.skipTest("cannot reach own address %s: %s" % (ips[0], e))
        self.assertEqual(code, 200)
        code, _, _ = self.req("PUT", "/api/data/records.json", {"version": 2, "items": []}, W, port=port, host=ips[0])
        self.assertEqual(code, 403)


# ---------------------------------------------------------------- the wiki library

class TestKiwixOffline(Base):
    def test_offline_wiki_is_a_clear_page(self):
        code, h, body = self.req("GET", "/wiki/search?pattern=water")
        self.assertEqual(code, 503)
        self.assertIn(b"Wiki library", body)
        self.assertEqual(h["x-library-state"], "missing-reader")
        code, _, _ = self.req("GET", "/content/x/A/y")
        self.assertEqual(code, 503)
        _, _, body = self.req("GET", "/api/kiwix/status")
        self.assertEqual(json.loads(body)["state"], "missing-reader")
        _, _, body = self.req("POST", "/api/kiwix/start", b"{}", W)
        self.assertEqual(json.loads(body)["state"], "missing-reader")

    def test_still_downloading(self):
        exe = self.write("lib/kiwix-tools/kiwix-serve.exe", b"MZ")
        self.write("lib/zim/wikipedia_en_medicine.zim.part", b"partial")
        self.app.cfg.v.update({"kiwix_serve": exe, "kiwix_library": os.path.join(self.tmp, "lib", "library.xml"),
                               "library_dirs": [os.path.join(self.tmp, "lib", "zim")]})
        _, _, body = self.req("GET", "/api/kiwix/status")
        st = json.loads(body)
        self.assertEqual(st["state"], "downloading")
        self.assertIn("still downloading", st["message"])
        code, h, body = self.req("GET", "/wiki/")
        self.assertEqual((code, h["x-library-state"]), (503, "downloading"))
        self.assertIn(b"still downloading", body)

    def test_start_requires_header(self):
        code, _, _ = self.req("POST", "/api/kiwix/start", b"{}")
        self.assertEqual(code, 403)


class TestKiwixOnDemand(Base):
    def setUp(self):
        super().setUp()
        exe = self.write("lib/kiwix-tools/kiwix-serve.exe", b"MZ")
        zim = self.write("lib/zim/fieldbook_test.zim", b"ZIM")
        xml = self.write("lib/library.xml", '<library version="20110515"><book id="1" path="zim\\fieldbook_test.zim" '
                         'title="Test Library" name="fieldbook_test_en"/><book id="2" path="zim\\gone.zim" title="Gone"/></library>')
        self.app.cfg.v.update({"kiwix_serve": exe, "kiwix_library": xml, "library_dirs": [os.path.dirname(zim)]})
        self.launched = []

        def launch(exe_, xml_):
            self.launched.append((exe_, xml_))
            srv = start_fake(FakeKiwix, self.kiwix_port)
            self.fakes.append(srv)
            return FakeProc(srv)
        self.app.kiwix._launch = launch

    def test_starts_on_demand_and_proxies(self):
        _, _, body = self.req("GET", "/api/kiwix/status")
        self.assertEqual(json.loads(body)["state"], "stopped")
        _, _, body = self.req("GET", "/api/manifest")
        m = json.loads(body)
        self.assertEqual([z["name"] for z in m["zims"]], ["fieldbook_test"])     # the missing book is left out
        self.assertEqual(m["kiwix"], "")
        code, _, body = self.req("POST", "/api/kiwix/start", b"{}", W)
        st = json.loads(body)
        self.assertEqual((code, st["state"], st["url"]), (200, "running", "/wiki/"))
        self.assertEqual(len(self.launched), 1)
        _, _, body = self.req("GET", "/api/manifest")
        self.assertEqual(json.loads(body)["kiwix"], "/wiki/")
        code, _, body = self.req("GET", "/wiki/")
        self.assertEqual((code, body), (200, b"<html><body>Welcome to the library</body></html>"))
        code, h, body = self.req("GET", "/wiki/search?pattern=water&format=xml")
        self.assertEqual(code, 200)
        self.assertIn(b"Water purification", body)
        self.assertIn("/search?pattern=water&format=xml", FakeKiwix.seen)
        code, _, body = self.req("GET", "/content/fieldbook_test/A/Bleach")      # kiwix's own root links
        self.assertEqual(code, 200)
        self.assertIn(b"8 drops", body)
        code, _, _ = self.req("GET", "/skin/test.css")
        self.assertEqual(code, 200)
        # starting again does not start a second reader
        self.req("POST", "/api/kiwix/start", b"{}", W)
        self.assertEqual(len(self.launched), 1)

    def test_search_helper(self):
        self.req("POST", "/api/kiwix/start", b"{}", W)
        hits = self.app.kiwix.search("water")
        self.assertEqual([h["path"] for h in hits], ["content/fieldbook_test/A/Water_purification", "content/fieldbook_test/A/Bleach"])
        text = self.app.kiwix.article_text(hits[0]["path"], words=["boil"])
        self.assertIn("rolling boil", text)
        self.assertNotIn("x{}", text)


# ---------------------------------------------------------------- Ask

def read_ndjson(body):
    return [json.loads(l) for l in body.decode().splitlines() if l.strip()]


class TestAsk(Base):
    def setUp(self):
        super().setUp()
        FakeOllama.requests = []
        FakeKiwix.seen = []
        exe =self.write("lib/kiwix-tools/kiwix-serve.exe", b"MZ")
        self.write("lib/zim/fieldbook_test.zim", b"ZIM")
        xml = self.write("lib/library.xml", '<library><book id="1" path="zim/fieldbook_test.zim" title="Test Library"/></library>')
        app_exe = self.write("ollama/ollama app.exe", b"MZ")
        self.app.cfg.v.update({"kiwix_serve": exe, "kiwix_library": xml, "ollama_app": app_exe, "ask_model": "test-model"})

        def launch_kiwix(exe_, xml_):
            srv = start_fake(FakeKiwix, self.kiwix_port)
            self.fakes.append(srv)
            return FakeProc(srv)
        self.ollama_launches = 0

        def launch_ollama(app_):
            self.ollama_launches += 1
            srv = start_fake(FakeOllama, self.ollama_port)
            self.fakes.append(srv)
            return FakeProc(srv)
        self.app.kiwix._launch = launch_kiwix
        self.app.ollama._launch = launch_ollama

    def test_ask_starts_library_and_model_and_cites_sources(self):
        code, h, body = self.req("POST", "/api/ask", {"q": "How do I make water safe to drink?"}, W)
        self.assertEqual(code, 200)
        self.assertIn("ndjson", h["content-type"])
        lines = read_ndjson(body)
        kinds = [l["type"] for l in lines]
        self.assertEqual(kinds[-1], "done", lines)
        src = next(l for l in lines if l["type"] == "sources")
        self.assertEqual(src["library"], "running")
        self.assertEqual([s["route"] for s in src["sources"]],
                         ["wiki/content/fieldbook_test/A/Water_purification", "wiki/content/fieldbook_test/A/Bleach"])
        self.assertEqual("".join(l["text"] for l in lines if l["type"] == "token"), "Boil it for one minute [1].")
        self.assertTrue(any("Starting the AI model" in l.get("text", "") for l in lines))
        self.assertEqual(self.ollama_launches, 1)
        sent = FakeOllama.requests[0]
        self.assertEqual(sent["model"], "test-model")
        self.assertTrue(sent["stream"])
        self.assertEqual(sent["options"]["num_ctx"], 16384)
        self.assertIs(sent["think"], False)
        searched = [p for p in FakeKiwix.seen if p.startswith("/search?")]
        self.assertTrue(searched and "pattern=make+water+safe+drink" in searched[0], searched)
        user = sent["messages"][-1]["content"]
        self.assertIn("rolling boil", user)
        self.assertIn("[2] Bleach", user)

    def test_ask_without_library(self):
        self.app.cfg.v["kiwix_library"] = os.path.join(self.tmp, "none.xml")
        _, _, body = self.req("POST", "/api/ask", {"q": "first aid for burns"}, W)
        lines = read_ndjson(body)
        src = next(l for l in lines if l["type"] == "sources")
        self.assertEqual((src["sources"], src["library"]), ([], "downloading"))
        self.assertEqual(lines[-1]["type"], "done")
        self.assertIn("No library passages", FakeOllama.requests[0]["messages"][-1]["content"])

    def test_ask_without_ollama(self):
        self.app.cfg.v["ollama_app"] = os.path.join(self.tmp, "missing.exe")
        _, _, body = self.req("POST", "/api/ask", {"q": "water"}, W)
        lines = read_ndjson(body)
        self.assertEqual(lines[-1]["type"], "error")
        self.assertIn("not installed", lines[-1]["text"])
        self.assertTrue(next(l for l in lines if l["type"] == "sources")["sources"])   # the library part still worked

    def test_ask_refusals(self):
        code, _, _ = self.req("POST", "/api/ask", {"q": "x"}, {"Content-Type": "application/json"})
        self.assertEqual(code, 403)
        code, _, _ = self.req("GET", "/api/ask")
        self.assertEqual(code, 403)
        code, _, _ = self.req("POST", "/api/ask", {"q": ""}, W)
        self.assertEqual(code, 400)


# ---------------------------------------------------------------- Get maps

class TestSetup(Base):
    def test_status_and_refusals(self):
        code, _, body = self.req("GET", "/api/setup/status")
        self.assertEqual(code, 200)
        s = json.loads(body)
        self.assertTrue(s["python"])
        self.assertTrue(s["tools"])
        self.assertFalse(s["job"]["running"])
        code, _, _ = self.req("POST", "/api/setup/get", {"region": "texas", "level": "full"})
        self.assertEqual(code, 403)
        code, _, body = self.req("POST", "/api/setup/get", {"region": "atlantis", "level": "full"}, W)
        self.assertEqual(code, 400)
        code, _, _ = self.req("POST", "/api/setup/plan", {"region": "texas", "level": "huge"}, W)
        self.assertEqual(code, 400)


class TestConfig(unittest.TestCase):
    def test_library_root_fills_paths(self):
        tmp = tempfile.mkdtemp(prefix="fieldbook-cfg-")
        try:
            c = server.Config(os.path.join(tmp, "d"), {"library_root": r"X:\Lib"})
            self.assertEqual(c["kiwix_serve"], os.path.join(r"X:\Lib", "kiwix-tools", "kiwix-serve.exe"))
            self.assertEqual(c["kiwix_library"], os.path.join(r"X:\Lib", "library.xml"))
            self.assertIn(os.path.join(r"X:\Lib", "maps"), c["pack_roots"])
            self.assertEqual(c["packs_home"], os.path.join(r"X:\Lib", "maps"))
            with open(os.path.join(tmp, "d", "config.json"), encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(saved["library_root"], "")         # overrides are not written back
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_cli_flags(self):
        p = server.build_parser()
        self.assertFalse(p.parse_args([]).lan)
        self.assertTrue(p.parse_args(["-Lan"]).lan)
        self.assertTrue(p.parse_args(["--lan"]).lan)
        self.assertEqual(p.parse_args(["--port", "9000"]).port, 9000)


class TestAutoPickup(Base):
    """Things that show up while Fieldbook is running are found without a restart or a config edit."""

    def set_config(self, **kw):
        with open(self.cfg.path, encoding="utf-8") as f:
            c = json.load(f)
        c.update(kw)
        time.sleep(0.05)
        # PowerShell writes a byte-order mark; that must still read
        with open(self.cfg.path, "w", encoding="utf-8-sig") as f:
            json.dump(c, f)
        st = os.stat(self.cfg.path)
        os.utime(self.cfg.path, (st.st_atime, st.st_mtime + 2))

    def test_library_root_set_while_running(self):
        lib = os.path.join(self.tmp, "Library")
        os.makedirs(lib)
        _, _, body = self.req("GET", "/api/kiwix/status")
        self.assertIn("not set up", json.loads(body)["message"])
        self.set_config(library_root=lib)
        # reader not installed yet: plain words, no config talk
        _, _, body = self.req("GET", "/api/kiwix/status")
        st = json.loads(body)
        self.assertEqual(st["state"], "missing-reader")
        self.assertIn("still being installed", st["message"])
        self.assertNotIn("config", st["message"])
        code, h, page = self.req("GET", "/wiki/")
        self.assertEqual(code, 503)
        self.assertIn(b"still being installed", page)
        self.assertIn(b"/api/kiwix/start", page)          # the page retries by itself
        # the library agent installs the reader and the first books: picked up on the next request
        self.write("Library/kiwix-tools/kiwix-serve.exe", b"MZ")
        self.write("Library/zim/first.zim", b"ZIM")
        self.write("Library/library.xml", '<library><book id="1" path="zim\\first.zim" title="First"/></library>')
        _, _, body = self.req("GET", "/api/kiwix/status")
        self.assertEqual(json.loads(body)["state"], "stopped")
        _, _, body = self.req("GET", "/api/manifest")
        self.assertEqual([z["name"] for z in json.loads(body)["zims"]], ["first"])
        # a second book added to library.xml appears too
        self.write("Library/zim/second.zim", b"ZIM")
        self.write("Library/library.xml", '<library><book id="1" path="zim\\first.zim"/><book id="2" path="zim\\second.zim"/></library>')
        _, _, body = self.req("GET", "/api/manifest")
        self.assertEqual([z["name"] for z in json.loads(body)["zims"]], ["first", "second"])

    def test_map_pack_appears_while_running(self):
        lib = os.path.join(self.tmp, "Library")
        os.makedirs(os.path.join(lib, "maps"))
        self.set_config(library_root=lib, maps_note="Texas is being built now.")
        self.assertEqual(json.loads(self.req("GET", "/api/packs")[2]), [])
        self.assertEqual(json.loads(self.req("GET", "/api/setup/status")[2])["mapsNote"], "Texas is being built now.")
        d = os.path.join(lib, "maps", "packs", "texas")
        os.makedirs(d)
        with open(os.path.join(d, "basemap.pmtiles"), "wb") as f:
            f.write(b"PMTiles\x03" + b"\0" * 200)
        with open(os.path.join(d, "pack.json"), "w") as f:
            json.dump({"slug": "texas", "name": "Texas", "parts": {"basemap": {"file": "basemap.pmtiles"}}}, f)
        self.assertEqual([p["slug"] for p in json.loads(self.req("GET", "/api/packs")[2])], ["texas"])
        code, _, body = self.req("GET", "/packs/texas/basemap.pmtiles", headers={"Range": "bytes=0-7"})
        self.assertEqual((code, body), (206, b"PMTiles\x03"))
        with open(os.path.join(lib, "maps", "overview.pmtiles"), "wb") as f:
            f.write(b"x")
        self.assertEqual(json.loads(self.req("GET", "/api/manifest")[2])["maps"], ["overview.pmtiles"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
