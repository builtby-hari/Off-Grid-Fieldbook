"""Off-Grid Fieldbook for Windows: the local web server every screen talks to.

The Mac app is a window plus a tiny HTTP server (app/macos/*.swift). The screens in app/web/
do not care which server they talk to, so on Windows the whole "app" is this one file:
Python standard library only, no install, no service, nothing that starts with Windows.

    python app/windows/server.py            # http://127.0.0.1:8700, this PC only
    python app/windows/server.py --lan      # also reachable from phones on the home network;
                                            # record writes are still accepted from this PC only

What it serves (same routes as app/macos/Server.swift):
    /hub/...            the screens (app/web), with a small Windows add-on (app/windows/web)
    /api/manifest       books, wiki collections, maps, plan pages, the wiki reader's address
    /api/data/<file>    your records: GET reads, PUT saves with the revision check and 40 backups
    /api/media          POST stores a photo or file, served back from /media/<name>
    /api/packs          map packs (one folder per state with pack.json)
    /packs/..., /maps/..., /media/...   files with HTTP Range (PMTiles maps need it)
    /api/setup/...      the Get maps screen: runs tools/packs/offgrid-pack.py
    /wiki/...           the Kiwix library, proxied to kiwix-serve (started on demand)
    /api/kiwix/...      the library reader's state, and starting it
    /api/ask            Ask: search the library, then have the local Ollama model answer with sources

Your data lives in %LOCALAPPDATA%\\OffGridFieldbook (or OFFGRID_DATA): records.json, media/,
backups/, packs/, content/ and config.json. Rebuilding or updating the code never touches it.
"""

import argparse
import html
import http.client
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.normpath(os.path.join(HERE, "..", ".."))
WEB = os.path.join(REPO, "app", "web")
WIN_WEB = os.path.join(HERE, "web")
TOOLS = os.path.join(REPO, "tools")

MAX_BODY = 40 << 20          # same limit as the Mac app
BACKUPS_KEPT = 40
DEFAULT_PORT = 8700

MIME = {
    "html": "text/html; charset=utf-8", "js": "text/javascript", "css": "text/css",
    "json": "application/json", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "svg": "image/svg+xml",
    "pdf": "application/pdf", "pbf": "application/x-protobuf", "md": "text/plain; charset=utf-8",
    "txt": "text/plain; charset=utf-8", "geojson": "application/geo+json", "gpx": "application/gpx+xml",
    "mp4": "video/mp4", "m4a": "audio/mp4", "mov": "video/quicktime", "webp": "image/webp", "heic": "image/heic",
    "csv": "text/csv", "pmtiles": "application/octet-stream", "woff2": "font/woff2", "ico": "image/x-icon",
}
MEDIA_EXT = {"image/png": "png", "image/jpeg": "jpg", "application/pdf": "pdf", "video/mp4": "mp4",
             "audio/mp4": "m4a", "image/heic": "heic", "video/quicktime": "mov"}
# kiwix-serve links to its own pages from the root (/content/..., /skin/...). Those prefixes are not used
# by Fieldbook, so they are passed through to the reader too. That way a kiwix-serve started without
# --urlRootLocation (as the library's own start script does) still works inside the Wiki tab.
KIWIX_ROOT_PREFIXES = ("/content/", "/skin/", "/viewer", "/search", "/suggest", "/random", "/catalog/",
                       "/raw/", "/nojs", "/catch/", "/favicon")


# ---------------------------------------------------------------- small helpers

def data_name_ok(n):
    """Same rule as the Mac app: a plain file name, letters, digits, - _ . only, not hidden."""
    return bool(n) and len(n) < 80 and not n.startswith(".") and all(c.isalnum() or c in "-_." for c in n)


def revision(data):
    """A fingerprint of a file's bytes (64-bit FNV-1a, hex), identical to Records.swift. "0" = no file."""
    if data is None:
        return "0"
    h = 0xcbf29ce484222325
    for b in data:
        h ^= b
        h = (h * 0x100000001b3) & 0xFFFFFFFFFFFFFFFF
    return format(h, "x")


def read_bytes(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def inside(root, path):
    """True if path is root or below it (after resolving .. and links)."""
    try:
        root = os.path.realpath(root)
        path = os.path.realpath(path)
        return os.path.commonpath([root, path]) == root
    except ValueError:      # different drives on Windows
        return False


def safe_join(root, rel):
    """Map a URL path piece to a file under root, or None if it tries to leave root or names a hidden file."""
    rel = rel.replace("\\", "/")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if any(p == ".." or p.startswith(".") or ":" in p for p in parts):
        return None
    full = os.path.join(root, *parts) if parts else root
    return full if inside(root, full) else None


def is_loopback(ip):
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
        if a.version == 6 and a.ipv4_mapped:
            a = a.ipv4_mapped
        return a.is_loopback
    except ValueError:
        return False


def port_open(host, port, timeout=0.5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def is_local_url(url):
    host = urllib.parse.urlsplit(url).hostname or ""
    return host in ("127.0.0.1", "localhost", "::1")


def now_stamp():
    t = datetime.now(timezone.utc)
    return t.strftime("%Y-%m-%dT%H%M%S.") + "%03dZ" % (t.microsecond // 1000)


def files_with_ext(base, ext):
    out = []
    if not base or not os.path.isdir(base):
        return out
    for d, dirs, files in os.walk(base):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        for f in files:
            if not f.startswith(".") and f.lower().endswith("." + ext):
                out.append(os.path.join(d, f))
    return sorted(out, key=lambda p: p.lower())


def size_mb(path):
    try:
        return os.path.getsize(path) // 1_000_000
    except OSError:
        return 0


# ---------------------------------------------------------------- configuration

def default_data_dir():
    if os.environ.get("OFFGRID_DATA"):
        return os.path.abspath(os.environ["OFFGRID_DATA"])
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "OffGridFieldbook")


DEFAULTS = {
    # Folder that holds the offline library kit (kiwix-tools\kiwix-serve.exe, library.xml, zim\, maps\).
    # Filling this in sets the five paths below that are left empty.
    "library_root": "",
    "kiwix_url": "http://127.0.0.1:8090/",
    "kiwix_serve": "",          # path to kiwix-serve.exe; Fieldbook starts it when Learn or the wiki is opened
    "kiwix_library": "",        # path to library.xml
    "library_dirs": [],         # folders with .zim files (listed even while the reader is stopped)
    "pack_roots": [],           # folders that hold map packs: <root>\<state>\pack.json
    "maps_dirs": [],            # folders with loose .pmtiles files, overlays\ and terrain\
    "plans_dirs": [],           # folders with your plan pages (.md or .html)
    "packs_home": "",           # where Get maps downloads to (default: <data>\packs)
    "maps_note": "",            # shown on the Map while there is no map yet, e.g. "Texas is being built now."
    "ollama_url": "http://127.0.0.1:11434",
    "ollama_app": "",           # default: %LOCALAPPDATA%\Programs\Ollama\ollama app.exe
    "ask_model": "qwen35-4b-abliterated",
    "ask_num_ctx": 16384,
    "ask_think": False,         # true lets a reasoning model think first (slower); null leaves it to the model
    "ask_passages": 4,
}


class Config:
    def __init__(self, data_dir, overrides=None):
        self.data_dir = os.path.abspath(data_dir)
        self.path = os.path.join(self.data_dir, "config.json")
        self.overrides = dict(overrides or {})
        for sub in ("", "media", "backups", "packs", "content"):
            os.makedirs(os.path.join(self.data_dir, sub), exist_ok=True)
        if not os.path.exists(self.path):
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(DEFAULTS, f, indent=2)
        self.mtime = None
        self.refresh()

    def refresh(self):
        """Reads config.json again if it changed since the last look (one stat per request), so a
        changed setting such as library_root counts without restarting Fieldbook."""
        try:
            mt = os.path.getmtime(self.path)
        except OSError:
            mt = 0
        if mt == self.mtime:
            return
        self.mtime = mt
        saved = {}
        try:
            with open(self.path, encoding="utf-8-sig") as f:
                saved = json.load(f)
        except (OSError, ValueError):
            saved = {}
        if not isinstance(saved, dict):
            saved = {}
        v = dict(DEFAULTS)
        v.update({k: saved[k] for k in saved if not k.startswith("_") and k in DEFAULTS})
        v.update(self.overrides)
        if os.environ.get("OFFGRID_LIBRARY"):
            v["library_root"] = os.environ["OFFGRID_LIBRARY"]
        root = v.get("library_root") or ""
        if root:
            v["kiwix_serve"] = v["kiwix_serve"] or os.path.join(root, "kiwix-tools", "kiwix-serve.exe")
            v["kiwix_library"] = v["kiwix_library"] or os.path.join(root, "library.xml")
            v["library_dirs"] = v["library_dirs"] or [os.path.join(root, "zim")]
            v["pack_roots"] = v["pack_roots"] or [os.path.join(root, "maps"), os.path.join(root, "maps", "packs")]
            v["maps_dirs"] = v["maps_dirs"] or [os.path.join(root, "maps")]
            v["packs_home"] = v["packs_home"] or os.path.join(root, "maps")
        if os.environ.get("OFFGRID_PACKS"):
            v["pack_roots"] = list(v["pack_roots"]) + [os.environ["OFFGRID_PACKS"]]
        v["packs_home"] = v["packs_home"] or os.path.join(self.data_dir, "packs")
        if not v["ollama_app"]:
            la = os.environ.get("LOCALAPPDATA", "")
            v["ollama_app"] = os.path.join(la, "Programs", "Ollama", "ollama app.exe") if la else ""
        self.v = v

    def __getitem__(self, k):
        return self.v[k]

    @property
    def content(self):
        return os.environ.get("OFFGRID_CONTENT") or os.path.join(self.data_dir, "content")


# ---------------------------------------------------------------- records (Records.swift)

class Records:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()

    def file(self, name):
        return os.path.join(self.cfg.data_dir, name)

    def read(self, name):
        with self.lock:
            return read_bytes(self.file(name))

    def save(self, name, body, base):
        """Check the revision and write as one step. Returns (status, new_or_current_revision)."""
        with self.lock:
            path = self.file(name)
            now = revision(read_bytes(path))
            if base is not None and base != now:
                return 409, now
            bak = os.path.join(self.cfg.data_dir, "backups")
            os.makedirs(bak, exist_ok=True)
            if os.path.exists(path):
                # Keep the last 40 versions of every file, so a bad save can be rolled back.
                try:
                    shutil.copy2(path, os.path.join(bak, now_stamp() + "-" + name))
                except OSError:
                    pass
                old = sorted(f for f in os.listdir(bak) if f.endswith("-" + name))
                for f in old[:-BACKUPS_KEPT]:
                    try:
                        os.remove(os.path.join(bak, f))
                    except OSError:
                        pass
            tmp = path + ".tmp-" + uuid.uuid4().hex[:8]
            try:
                with open(tmp, "wb") as f:
                    f.write(body)
                    f.flush()
                    os.fsync(f.fileno())
                for attempt in range(20):      # another program (a virus scanner) can hold the file for a moment
                    try:
                        os.replace(tmp, path)
                        break
                    except PermissionError:
                        time.sleep(0.05)
                else:
                    raise OSError("could not replace " + path)
            except OSError:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                return 500, now
            return 200, revision(body)


# ---------------------------------------------------------------- map packs (Packs.swift)

def pack_roots(cfg):
    roots = list(cfg["pack_roots"])
    # the offgrid-pack tool keeps its own list of pack folders
    for reg in (os.path.join(os.path.expanduser("~"), "Library", "Application Support", "Off-Grid", "packs.json"),
                os.path.join(cfg.data_dir, "packs.json")):
        try:
            with open(reg, encoding="utf-8") as f:
                roots += json.load(f).get("roots", [])
        except (OSError, ValueError, AttributeError):
            pass
    roots.append(os.path.join(cfg.data_dir, "packs"))
    out = []
    for r in roots:
        r = os.path.abspath(r)
        if r not in out:
            out.append(r)
    return out


def pack_dir(cfg, slug):
    if not data_name_ok(slug):
        return None
    for r in pack_roots(cfg):
        d = os.path.join(r, slug)
        if os.path.isfile(os.path.join(d, "pack.json")):
            return d
    return None


def pack_list(cfg):
    seen, out = set(), []
    for r in pack_roots(cfg):
        try:
            names = sorted(os.listdir(r))
        except OSError:
            continue
        for slug in names:
            if slug in seen or not data_name_ok(slug):
                continue
            try:
                with open(os.path.join(r, slug, "pack.json"), encoding="utf-8") as f:
                    o = json.load(f)
            except (OSError, ValueError):
                continue
            seen.add(slug)
            out.append(o)
    return out


def pack_file(cfg, url_path):
    rest = urllib.parse.unquote(url_path)[len("/packs/"):]
    if "/" not in rest:
        return None
    slug, inner = rest.split("/", 1)
    d = pack_dir(cfg, slug)
    if not d:
        return None
    f = safe_join(d, inner)
    return f if f and f != d else None


# ---------------------------------------------------------------- the wiki library (Kiwix.swift)

class Kiwix:
    """Points at kiwix-serve on kiwix_url. Starts it (only on demand) when it is not running and the
    reader and library.xml are there. Never starts anything with Windows."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.proc = None
        self.lock = threading.Lock()
        self.last_error = ""

    @property
    def host(self):
        return urllib.parse.urlsplit(self.cfg["kiwix_url"]).hostname or "127.0.0.1"

    @property
    def port(self):
        return urllib.parse.urlsplit(self.cfg["kiwix_url"]).port or 80

    @property
    def base(self):
        return self.cfg["kiwix_url"].rstrip("/")

    def running(self):
        return port_open(self.host, self.port, 0.4)

    def books(self):
        """Wiki collections: from library.xml (books whose file is there), else every .zim in the library folders."""
        out, seen = [], set()
        xml = self.cfg["kiwix_library"]
        if xml and os.path.isfile(xml):
            try:
                root = ET.parse(xml).getroot()
                for b in root.iter("book"):
                    p = b.get("path") or ""
                    full = p if os.path.isabs(p) else os.path.join(os.path.dirname(xml), p)
                    if not os.path.isfile(full):
                        continue
                    seen.add(os.path.normcase(os.path.abspath(full)))
                    out.append({"folder": os.path.basename(os.path.dirname(full)),
                                "name": os.path.splitext(os.path.basename(full))[0],
                                "title": b.get("title") or "", "book": b.get("name") or "", "mb": size_mb(full)})
            except (ET.ParseError, OSError):
                pass
            else:
                return out          # library.xml decides what the reader serves
        for d in list(self.cfg["library_dirs"]) + [os.path.join(self.cfg.content, "library")]:
            for z in files_with_ext(d, "zim"):
                if os.path.normcase(os.path.abspath(z)) in seen:
                    continue
                seen.add(os.path.normcase(os.path.abspath(z)))
                out.append({"folder": os.path.basename(os.path.dirname(z)),
                            "name": os.path.splitext(os.path.basename(z))[0], "mb": size_mb(z)})
        return out

    def partial_downloads(self):
        n = 0
        for d in self.cfg["library_dirs"]:
            n += len(files_with_ext(d, "part"))
        return n

    def status(self):
        if self.running():
            return {"state": "running", "url": "/wiki/", "message": "The library reader is running."}
        if not is_local_url(self.cfg["kiwix_url"]):
            return {"state": "stopped", "url": "", "message": "The library reader at " + self.cfg["kiwix_url"] + " is not answering."}
        exe, xml = self.cfg["kiwix_serve"], self.cfg["kiwix_library"]
        books = self.books()
        if not exe or not os.path.isfile(exe):
            return {"state": "missing-reader", "url": "",
                    "message": ("The offline library reader is still being installed. This page will work in a few minutes."
                                if self.cfg["library_root"] else
                                "The offline library is not set up on this PC yet. Everything else in Fieldbook works without it.")}
        if not xml or not os.path.isfile(xml) or not books:
            part = self.partial_downloads()
            return {"state": "downloading", "url": "",
                    "message": "The library is still downloading" + (" (%d files in progress)" % part if part else "")
                               + ". Wiki articles will open here when it is ready. Everything else works now."}
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return {"state": "starting", "url": "", "message": "The library reader is starting…"}
        return {"state": "stopped", "url": "", "message": self.last_error or "The library reader is not running. It starts when you open the library."}

    def _launch(self, exe, xml):
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.Popen([exe, "--address=" + self.host, "--port=%d" % self.port, "--monitorLibrary",
                                 "--skipInvalid", "--library", xml],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=flags)

    def start(self, wait=15.0):
        st = self.status()
        if st["state"] != "stopped" or not is_local_url(self.cfg["kiwix_url"]):
            if st["state"] == "starting":
                return self._wait(wait)
            return st
        with self.lock:
            if not (self.proc and self.proc.poll() is None):
                try:
                    self.proc = self._launch(self.cfg["kiwix_serve"], self.cfg["kiwix_library"])
                    self.last_error = ""
                except OSError as e:
                    self.last_error = "The library reader could not start: %s" % e
                    return {"state": "failed", "url": "", "message": self.last_error}
        return self._wait(wait)

    def _wait(self, wait):
        end = time.time() + wait
        while time.time() < end:
            if self.running():
                return self.status()
            with self.lock:
                if self.proc and self.proc.poll() is not None:
                    self.last_error = "The library reader stopped right after starting (exit %s)." % self.proc.returncode
                    self.proc = None
                    return {"state": "failed", "url": "", "message": self.last_error}
            time.sleep(0.2)
        return {"state": "starting", "url": "", "message": "The library reader is still starting. Try again in a moment."}

    def stop(self):
        """Stops only a reader this server started."""
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
            self.proc = None

    # ----- search (used by Ask) -----
    def search(self, q, limit=8, books=None):
        """Full-text search through kiwix-serve. Returns [{title, path, snippet, book}]."""
        def one(params):
            url = self.base + "/search?" + urllib.parse.urlencode(params)
            with urllib.request.urlopen(url, timeout=20) as r:
                return parse_kiwix_rss(r.read())
        hits = []
        try:
            hits = one({"pattern": q, "format": "xml", "pageLength": limit})
        except Exception:       # several languages or an old reader: search book by book
            hits = []
        if not hits:
            names = books if books is not None else [b["name"] for b in self.books()]   # kiwix-serve 3.x: the file name
            for n in names:
                try:
                    hits += one({"books.name": n, "pattern": q, "format": "xml", "pageLength": 3})
                except Exception:
                    continue
        return hits[:limit]

    def article_text(self, path, chars=1800, words=()):
        url = self.base + "/" + path.lstrip("/")
        with urllib.request.urlopen(url, timeout=20) as r:
            raw = r.read(3_000_000).decode("utf-8", "replace")
        text = html_to_text(raw)
        low = text.lower()
        at = -1
        for w in words:
            at = low.find(w.lower())
            if at >= 0:
                break
        start = max(0, at - chars // 3) if at >= 0 else 0
        return text[start:start + chars].strip()


def parse_kiwix_rss(data):
    out = []
    root = ET.fromstring(data)
    for it in root.iter("item"):
        link = (it.findtext("link") or "").strip()
        if not link:
            continue
        path = urllib.parse.urlsplit(link).path if "://" in link else link
        q = urllib.parse.urlsplit(link).query if "://" in link else ""
        snippet = html_to_text(it.findtext("description") or "")
        book = (it.findtext("book/title") or "").strip()
        out.append({"title": (it.findtext("title") or path).strip(), "path": path.lstrip("/") + ("?" + q if q else ""),
                    "snippet": snippet[:400], "book": book})
    return out


class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "head", "nav", "footer"}
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "section", "dd", "dt"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, d):
        if not self.skip:
            self.out.append(d)


def html_to_text(s):
    p = _Text()
    try:
        p.feed(s)
        p.close()
    except Exception:
        pass
    t = "".join(p.out)
    t = re.sub(r"[ \t\r\f\v]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n\n", t)
    return t.strip()


# ---------------------------------------------------------------- Ask (Windows only for now)

class Ollama:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()

    @property
    def base(self):
        return self.cfg["ollama_url"].rstrip("/")

    def up(self):
        try:
            with urllib.request.urlopen(self.base + "/api/version", timeout=2) as r:
                return r.status == 200
        except Exception:
            return False

    def _launch(self, app):
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return subprocess.Popen([app], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=flags, close_fds=True)

    def ensure(self, wait=60.0, say=lambda s: None):
        """Ollama answering, or start the Ollama app (on demand only) and wait for it. Returns (ok, message)."""
        if self.up():
            return True, ""
        if not is_local_url(self.base):
            return False, "The AI model server at %s is not answering." % self.base
        app = self.cfg["ollama_app"]
        if not app or not os.path.isfile(app):
            return False, "Ollama is not installed on this PC, so Ask cannot answer. The library search still works."
        with self.lock:
            if not self.up():
                say("Starting the AI model (Ollama)…")
                try:
                    self._launch(app)
                except OSError as e:
                    return False, "Ollama could not start: %s" % e
        end = time.time() + wait
        while time.time() < end:
            if self.up():
                return True, ""
            time.sleep(0.5)
        return False, "Ollama did not start within %d seconds." % wait

    def chat_stream(self, messages, on_thinking=lambda: None):
        req_body = {"model": self.cfg["ask_model"], "messages": messages, "stream": True,
                    "options": {"num_ctx": int(self.cfg["ask_num_ctx"])}}
        if self.cfg["ask_think"] is not None:
            req_body["think"] = bool(self.cfg["ask_think"])     # off by default: a direct answer comes much sooner
        body = json.dumps(req_body).encode()
        req = urllib.request.Request(self.base + "/api/chat", data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=600) as r:
            for line in r:
                line = line.strip()
                if not line:
                    continue
                o = json.loads(line)
                if o.get("error"):
                    raise RuntimeError(o["error"])
                msg = o.get("message") or {}
                if msg.get("thinking"):
                    on_thinking()
                piece = msg.get("content") or ""
                if piece:
                    yield piece
                if o.get("done"):
                    return


ASK_SYSTEM = (
    "You answer questions for someone who may be without power, internet or outside help. "
    "Use the numbered library passages below as your source. Cite them like [1] or [2] right after the facts they support. "
    "If the passages do not answer the question, say so plainly, then give careful general guidance and say it is not from the library. "
    "Be short, concrete and practical: steps first. For medical or life-safety questions, say when to get professional help if any can be reached."
)

STOP = set("a an the and or of to in on for with is are was were be how what why when where which who do does can i my me we "
           "should would could it this that from at by about into your you".split())


def ask_keywords(q):
    words = [w for w in re.findall(r"[\w'-]+", q.lower()) if w not in STOP and len(w) > 2]
    return words or q.split()


# ---------------------------------------------------------------- Get maps (Setup.swift)

class SetupJob:
    """One map download at a time, run with this same Python. The Get maps screen polls status."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.proc, self.lines, self.title = None, [], ""
        self.running_, self.cancelled, self.exit = False, False, None

    def tool(self):
        return os.path.join(TOOLS, "packs", "offgrid-pack.py")

    def env(self):
        e = dict(os.environ)
        e["PYTHONUNBUFFERED"] = "1"
        e["OFFGRID_VENV"] = os.path.join(self.cfg.data_dir, "venv")
        e["OFFGRID_LAYERS_SCRIPT"] = os.path.join(TOOLS, "build-survival-layers.py")
        return e

    def add(self, text):
        with self.lock:
            for l in re.split(r"[\r\n]+", text):
                if l.strip():
                    self.lines.append(l)
            self.lines = self.lines[-300:]

    def snapshot(self):
        with self.lock:
            return {"running": self.running_, "title": self.title, "lines": self.lines[-60:], "exit": self.exit}

    def cancel(self):
        with self.lock:
            self.cancelled = True
            p = self.proc
        if p and p.poll() is None:
            p.terminate()

    def start(self, title, steps):
        with self.lock:
            if self.running_:
                return False
            self.running_, self.cancelled, self.title, self.lines, self.exit = True, False, title, [], None
        threading.Thread(target=self._run, args=(steps,), daemon=True).start()
        return True

    def _run(self, steps):
        last = 0
        for label, args in steps:
            with self.lock:
                if self.cancelled:
                    break
            self.add(label)
            try:
                p = subprocess.Popen([sys.executable, "-I", self.tool()] + args, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, env=self.env(),
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except OSError as e:
                self.add("Could not start: %s" % e)
                last = 1
                break
            with self.lock:
                self.proc = p
            for raw in p.stdout:
                self.add(raw.decode("utf-8", "replace"))
            last = p.wait()
            if last != 0 and args[0] != "setup":
                break
            if last != 0:
                self.add("The layer builder could not be set up. The base map and terrain will still download.")
                last = 0
        with self.lock:
            if self.cancelled:
                self.lines.append("Stopped. Press Download again to pick up where it left off.")
            self.running_, self.proc = False, None
            self.exit = -1 if self.cancelled else last


def known_region(slug):
    if not data_name_ok(slug) or "." in slug:
        return False
    if slug == "usa-overview":
        return True
    try:
        with open(os.path.join(TOOLS, "packs", "regions.json"), encoding="utf-8") as f:
            return any(r.get("slug") == slug for r in json.load(f).get("regions", []))
    except (OSError, ValueError):
        return False


# ---------------------------------------------------------------- the server

class App:
    def __init__(self, cfg, lan=False):
        self.cfg, self.lan = cfg, lan
        self.records = Records(cfg)
        self.kiwix = Kiwix(cfg)
        self.ollama = Ollama(cfg)
        self.setup = SetupJob(cfg)
        self.fake_client_ip = None       # tests only: pretend requests come from this address
        self._learn, self._learn_lock = None, threading.Lock()

    # ----- content: where a URL path lives on disk -----
    def plan_dirs(self):
        return list(self.cfg["plans_dirs"]) + [os.path.join(self.cfg.content, "docs")]

    def map_dirs(self):
        return list(self.cfg["maps_dirs"]) + [os.path.join(self.cfg.content, "maps")]

    def resolve(self, path):
        """URL path -> a file, following the same layout as the Mac app's Content folder."""
        p = urllib.parse.unquote(path)
        cands = []
        if p == "/hub/data/regions.json":
            cands.append(os.path.join(TOOLS, "packs", "regions.json"))
        if p.startswith("/hub/"):
            cands.append(safe_join(WEB, p[5:]))
        elif p.startswith("/win/"):
            cands.append(safe_join(WIN_WEB, p[5:]))
        elif p.startswith("/maps/"):
            rest = p[6:]
            cands.append(safe_join(os.path.join(WEB, "map"), rest))
            cands += [safe_join(d, rest) for d in self.map_dirs()]
        elif p.startswith("/learn/"):
            rest = p[7:]
            cands.append(safe_join(os.path.join(self.cfg.content, "learn"), rest))
            cands.append(safe_join(os.path.join(REPO, "content", "library"), rest))   # built by tools/library/build_index.py
        elif p.startswith("/docs/"):
            cands += [safe_join(d, p[6:]) for d in self.plan_dirs()]
        else:
            cands.append(safe_join(self.cfg.content, p.lstrip("/")))
        for c in cands:
            if c and os.path.isfile(c):
                return c
        return None

    def learn_index(self, which):
        """/learn/catalog.json and /learn/search-index.json when no built copy exists. The Mac build makes them
        with tools/library/build_index.py, which needs a Swift PDF tool for the PDF pages. Here the same code
        indexes the converted manuals in content/library (and PDF pages already extracted), with no Swift."""
        lib = os.path.join(REPO, "content", "library")
        stamp = []
        for d, _, files in os.walk(lib):
            for f in files:
                if f.endswith((".md", ".json")) and f not in ("catalog.json", "search-index.json"):
                    try:
                        stamp.append(os.path.getmtime(os.path.join(d, f)))
                    except OSError:
                        pass
        key = (len(stamp), max(stamp) if stamp else 0)
        with self._learn_lock:
            if self._learn and self._learn[0] == key:
                return self._learn[1][which]
            import importlib.util
            spec = importlib.util.spec_from_file_location("fieldbook_build_index", os.path.join(TOOLS, "library", "build_index.py"))
            bi = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(bi)
            with open(os.path.join(lib, "pdf-catalog.json"), encoding="utf-8") as f:
                pdf_catalog = json.load(f)
            entries, sections = [], []
            for e in pdf_catalog:
                e = dict(e)
                index = os.path.join(lib, e["slug"], "index.md")
                e["md"] = os.path.isfile(index)
                if e["md"]:
                    with open(index, encoding="utf-8") as f:
                        meta, body = bi.split_front_matter(f.read())
                    try:
                        pages = int(meta["pages"]) if meta.get("pages") is not None else None
                    except ValueError:
                        pages = None
                    pages = pages if pages is not None else bi.max_page(body)
                    if pages is not None:
                        e["pages"] = pages
                    sections += bi.section_entries(e["slug"], meta.get("title") or e.get("title") or e["slug"], body)
                entries.append(e)
            pages = [p for e in entries if e.get("pdf") for p in bi.page_entries(e, bi.PAGE_CUT)]
            out = {"catalog.json": json.dumps(entries, ensure_ascii=False).encode("utf-8"),
                   "search-index.json": json.dumps(sections + pages, ensure_ascii=False).encode("utf-8")}
            self._learn = (key, out)
            return out[which]

    def manifest(self):
        c = self.cfg.content
        books = [{"category": os.path.basename(os.path.dirname(u)), "title": os.path.splitext(os.path.basename(u))[0],
                  "path": "/" + os.path.relpath(u, c).replace(os.sep, "/"), "mb": size_mb(u)}
                 for u in files_with_ext(os.path.join(c, "books"), "pdf")]
        zims = [{"folder": b["folder"], "name": b["name"], "mb": b["mb"]} for b in self.kiwix.books()]
        maps = self.map_files()
        docs, seen = [], set()
        for d in self.plan_dirs():
            for u in files_with_ext(d, "html") + files_with_ext(d, "md"):
                rel = os.path.relpath(u, d).replace(os.sep, "/")
                if rel in seen:
                    continue
                seen.add(rel)
                docs.append({"title": os.path.splitext(os.path.basename(u))[0], "path": "/docs/" + rel,
                             "kind": os.path.splitext(u)[1][1:]})
        kiwix = "/wiki/" if self.kiwix.running() else ""
        return {"books": books, "zims": zims, "maps": maps, "docs": docs, "kiwix": kiwix, "shell": "windows"}

    def map_files(self):
        out = []
        for d in self.map_dirs():
            try:
                names = sorted(os.listdir(d), key=str.lower)
            except OSError:
                continue
            for n in names:
                if n.lower().endswith(".pmtiles") and not n.startswith(".") and n not in out and os.path.isfile(os.path.join(d, n)):
                    out.append(n)
        return out


class Handler(BaseHTTPRequestHandler):
    server_version = "OffGridFieldbook"
    sys_version = ""
    app = None          # set by make_server

    def log_message(self, fmt, *args):
        if os.environ.get("OFFGRID_LOG"):
            sys.stderr.write("%s %s\n" % (self.client_ip(), fmt % args))

    # ----- plumbing -----
    def client_ip(self):
        return self.app.fake_client_ip or self.client_address[0]

    def local_client(self):
        return is_loopback(self.client_ip())

    def send(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except OSError:
                pass

    def send_json(self, code, obj, extra=None):
        self.send(code, json.dumps(obj).encode("utf-8"), "application/json", extra)

    def read_body(self):
        n = self.headers.get("Content-Length")
        if not n:
            return b""
        try:
            n = int(n)
        except ValueError:
            return None
        if n > MAX_BODY:
            return None
        return self.rfile.read(n)

    def host_ok(self):
        """Refuses pages that reach this server under some other name (DNS rebinding)."""
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            name = host[1:host.find("]")] if "]" in host else host
        else:
            name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        if not name or name in ("127.0.0.1", "localhost", "::1"):
            return True
        if not self.app.lan:
            return False
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            me = socket.gethostname().lower()
            return name in (me, me + ".local", me + ".lan", me + ".home")

    # ----- methods -----
    def do_GET(self):
        self.route()

    def do_HEAD(self):
        self.route()

    def do_PUT(self):
        self.route()

    def do_POST(self):
        self.route()

    def route(self):
        self.app.cfg.refresh()
        if not self.host_ok():
            return self.send(403, "refused: unknown host name")
        url = urllib.parse.urlsplit(self.path)
        path, query = url.path or "/", url.query
        m = self.command
        trusted = self.headers.get("X-OffGrid") == "1"

        if path == "/":
            return self.send(302, b"", extra={"Location": "/hub/index.html"})
        # the wiki library, through kiwix-serve
        if path == "/wiki" or path.startswith("/wiki/"):
            return self.proxy_kiwix(path[5:] or "/", query)
        if path.startswith(KIWIX_ROOT_PREFIXES):
            return self.proxy_kiwix(path, query)
        if path.endswith("/"):
            path += "index.html"
        if path == "/api/manifest":
            return self.send_json(200, self.app.manifest())

        # Your records. Writes need the X-OffGrid header (a page on another site can't send it)
        # and, on the home network, must come from this PC: phones can read, not change.
        if path.startswith("/api/data/"):
            name = path[len("/api/data/"):]
            if not data_name_ok(name):
                return self.send(400, "bad name")
            if m == "PUT":
                body = self.read_body()
                if body is None:
                    return self.send(413, "That file is over 40 MB.")
                if not trusted or not self.local_client():
                    return self.send(403, "refused")
                try:
                    json.loads(body.decode("utf-8"))
                except ValueError:
                    return self.send(403, "refused")
                code, rev = self.app.records.save(name, body, self.headers.get("X-OffGrid-Base"))
                if code == 409:
                    return self.send(409, b'{"error":"changed"}', "application/json", {"X-Rev": rev})
                return self.send(code, b'{"ok":true}', "application/json", {"X-Rev": rev})
            if m not in ("GET", "HEAD"):
                return self.send(405, "Method not allowed")
            data = self.app.records.read(name)
            return self.send(200, data if data is not None else b"null", "application/json", {"X-Rev": revision(data)})

        if path == "/api/media" and m == "POST":
            body = self.read_body()
            if body is None:
                return self.send(413, "That file is over 40 MB.")
            if not trusted or not body or not self.local_client():
                return self.send(403, "refused")
            ext = MEDIA_EXT.get((self.headers.get("Content-Type") or "").split(";")[0].strip(), "bin")
            d = os.path.join(self.app.cfg.data_dir, "media")
            os.makedirs(d, exist_ok=True)
            name = str(uuid.uuid4()) + "." + ext
            try:
                with open(os.path.join(d, name), "wb") as f:
                    f.write(body)
            except OSError:
                return self.send(500, "")
            return self.send_json(200, {"url": "/media/" + name})

        if path.startswith("/api/setup/"):
            return self.setup_api(path[len("/api/setup/"):], m, trusted)
        if path.startswith("/api/kiwix/"):
            return self.kiwix_api(path[len("/api/kiwix/"):], m, trusted)
        if path == "/api/ask":
            if m != "POST" or not trusted:
                return self.send(403, "refused")
            return self.ask()

        if m not in ("GET", "HEAD"):
            return self.send(405, "Method not allowed")
        if path == "/maps/maps.json":
            return self.send_json(200, self.app.map_files())
        if path == "/api/packs":
            return self.send_json(200, pack_list(self.app.cfg))
        if path.startswith("/packs/"):
            f = pack_file(self.app.cfg, path)
            return self.send_file(f) if f else self.send(404, "Not found")
        if path.startswith("/media/"):
            name = urllib.parse.unquote(path[7:])
            if not data_name_ok(name):
                return self.send(404, "Not found")
            return self.send_file(os.path.join(self.app.cfg.data_dir, "media", name))
        if path == "/hub/index.html":
            return self.send_with_addon(os.path.join(WEB, "index.html"), "/win/shell.js")
        if path == "/maps/index.html":
            return self.send_with_addon(os.path.join(WEB, "map", "index.html"), "/win/map.js")
        f = self.app.resolve(path)
        if not f and path in ("/learn/catalog.json", "/learn/search-index.json"):
            try:
                return self.send(200, self.app.learn_index(path[7:]), "application/json")
            except (OSError, ValueError, KeyError, ImportError) as e:
                return self.send(404, "The library index could not be built: %s" % e)
        return self.send_file(f)

    # ----- files with Range (Server.swift) -----
    def send_file(self, f):
        if not f or not os.path.isfile(f):
            return self.send(404, "Not found")
        try:
            fh = open(f, "rb")
        except OSError:
            return self.send(404, "Not found")
        with fh:
            size = os.fstat(fh.fileno()).st_size
            ext = os.path.splitext(f)[1][1:].lower()
            mime = MIME.get(ext) or mimetypes.guess_type(f)[0] or "application/octet-stream"
            start, end, status = 0, size - 1, 200
            r = self.headers.get("Range") or ""
            if r.startswith("bytes=") and "," not in r:
                spec = r[6:].split("-")
                if len(spec) == 2:
                    a, b = spec[0].strip(), spec[1].strip()
                    try:
                        if not a and b:
                            start = max(0, size - int(b))
                            status = 206
                        elif a:
                            start = int(a)
                            if b:
                                end = min(int(b), size - 1)
                            status = 206
                    except ValueError:
                        start, end, status = 0, size - 1, 200
                if status == 206 and (start > end or start >= size):
                    return self.send(416, b"", extra={"Content-Range": "bytes */%d" % size})
            length = max(0, end - start + 1)
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-cache")
            if status == 206:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            self.end_headers()
            if self.command == "HEAD":
                return
            fh.seek(start)
            left = length
            try:
                while left > 0:
                    chunk = fh.read(min(left, 1 << 20))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except OSError:
                pass

    def send_with_addon(self, f, script):
        """A page from app/web plus its Windows add-on, loaded after the page's own script:
        the shell gets the Ask tab and the library starter, the Map gets the "maps on the way" state."""
        page = read_bytes(f)
        if page is None:
            return self.send(404, "Not found")
        tag = b'<script src="' + script.encode() + b'"></script>\n</body>'
        page = page.replace(b"</body>", tag, 1) if b"</body>" in page else page + tag
        return self.send(200, page, MIME["html"])

    # ----- /api/kiwix -----
    def kiwix_api(self, sub, m, trusted):
        k = self.app.kiwix
        if sub == "status" and m in ("GET", "HEAD"):
            st = k.status()
            st["books"] = len(k.books())
            return self.send_json(200, st)
        if sub == "start" and m == "POST":
            if not trusted:
                return self.send(403, "refused")
            return self.send_json(200, k.start())
        return self.send(404, "not found")

    def proxy_kiwix(self, rest, query):
        k = self.app.kiwix
        if self.command not in ("GET", "HEAD"):
            return self.send(405, "Method not allowed")
        if not k.running():
            st = k.status()
            page = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                    "<link rel=stylesheet href='/hub/ui.css'><title>Wiki library</title>"
                    "<body class='topo'><div class='page'><h1>Wiki library</h1><div class='card'><p>%s</p>"
                    "<p class='muted'>Your records, maps, manuals and guides do not need it. This page tries again by itself.</p></div></div>"
                    # start the reader if it can be started; otherwise look again in 15 s (it may be installed by then)
                    "<script>fetch('/api/kiwix/start',{method:'POST',headers:{'X-OffGrid':'1'}}).then(r=>r.json())"
                    ".then(s=>setTimeout(()=>location.reload(),s.url?1000:15000))"
                    ".catch(()=>setTimeout(()=>location.reload(),15000))</script>"
                    % html.escape(st["message"]))
            return self.send(503, page, MIME["html"], {"X-Library-State": st["state"]})
        target = rest if rest.startswith("/") else "/" + rest
        conn = http.client.HTTPConnection(k.host, k.port, timeout=30)
        try:
            hdrs = {"Accept-Encoding": "identity", "Host": "%s:%d" % (k.host, k.port)}
            for h in ("Range", "Accept", "Accept-Language", "If-None-Match", "If-Modified-Since"):
                if self.headers.get(h):
                    hdrs[h] = self.headers[h]
            conn.request(self.command, target + ("?" + query if query else ""), headers=hdrs)
            r = conn.getresponse()
            self.send_response(r.status)
            for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "ETag", "Last-Modified",
                      "Cache-Control", "Content-Encoding"):
                v = r.getheader(h)
                if v:
                    self.send_header(h, v)
            loc = r.getheader("Location")
            if loc:
                u = urllib.parse.urlsplit(loc)
                if u.netloc in ("%s:%d" % (k.host, k.port), "127.0.0.1:%d" % k.port, "localhost:%d" % k.port):
                    loc = urllib.parse.urlunsplit(("", "", u.path, u.query, u.fragment))
                self.send_header("Location", loc)
            if not r.getheader("Content-Length"):
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            if self.command != "HEAD":
                while True:
                    chunk = r.read(1 << 16)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (OSError, http.client.HTTPException):
            try:
                self.send(502, "The library reader stopped answering.")
            except OSError:
                pass
        finally:
            conn.close()

    # ----- /api/setup (Get maps) -----
    def setup_api(self, sub, m, trusted):
        job, cfg = self.app.setup, self.app.cfg
        if sub == "status" and m in ("GET", "HEAD"):
            try:
                free = shutil.disk_usage(cfg["packs_home"] if os.path.isdir(cfg["packs_home"]) else cfg.data_dir).free
            except OSError:
                free = 0
            return self.send_json(200, {"python": True, "tools": os.path.isfile(job.tool()), "free": free,
                                        "packs": pack_list(cfg), "packsDir": cfg["packs_home"], "job": job.snapshot(),
                                        "mapsNote": str(cfg["maps_note"] or ""),
                                        "packRoots": [r for r in pack_roots(cfg) if r != os.path.join(cfg.data_dir, "packs")]
                                                     + [d for d in cfg["maps_dirs"] if d not in cfg["pack_roots"]]})
        body = self.read_body()
        if m != "POST" or not trusted or not self.local_client():
            return self.send_json(403, {"error": "refused"})
        if sub == "cancel":
            job.cancel()
            return self.send_json(200, {"ok": True})
        if sub == "tools":
            return self.send_json(200, {"ok": True})     # Python is this server's own Python on Windows
        try:
            o = json.loads((body or b"{}").decode("utf-8"))
        except ValueError:
            o = {}
        region, level = o.get("region"), o.get("level")
        if not isinstance(region, str) or not known_region(region) or level not in ("lite", "standard", "full"):
            return self.send_json(400, {"error": "Pick a state and a size."})
        home = cfg["packs_home"]
        os.makedirs(home, exist_ok=True)
        if sub == "plan":
            try:
                r = subprocess.run([sys.executable, "-I", job.tool(), "plan", region, "--level", level, "--json", "--to", home],
                                   capture_output=True, env=job.env(), timeout=300,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                json.loads(r.stdout)
                if r.returncode != 0:
                    raise ValueError
            except (OSError, ValueError, subprocess.SubprocessError):
                return self.send_json(502, {"error": "Could not check the size. This step needs the internet."})
            return self.send(200, r.stdout, "application/json")
        if sub == "get":
            layers = o.get("layers", True) is not False
            steps = []
            if layers:
                steps.append(("Getting the map layer builder ready (one time)", ["setup"]))
            steps.append(("Downloading the map", ["get", region, "--level", level, "--to", home, "--parts",
                                                  "basemap,terrain,layers" if layers else "basemap,terrain"]))
            if job.start("%s (%s)" % (region, level), steps):
                return self.send_json(200, {"ok": True})
            return self.send_json(409, {"error": "A download is already running."})
        return self.send_json(404, {"error": "not found"})

    # ----- /api/ask -----
    def ask(self):
        body = self.read_body()
        try:
            o = json.loads((body or b"{}").decode("utf-8"))
            q = str(o.get("q") or o.get("question") or "").strip()
        except ValueError:
            q = ""
        if not q or len(q) > 2000:
            return self.send_json(400, {"error": "Type a question."})
        # Stream newline-delimited JSON: status lines, the sources, then the answer piece by piece.
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def emit(**kw):
            try:
                self.wfile.write((json.dumps(kw) + "\n").encode("utf-8"))
                self.wfile.flush()
            except OSError:
                raise ConnectionAbortedError

        try:
            app = self.app
            sources, passages = [], []
            emit(type="status", text="Searching the library…")
            st = app.kiwix.status()
            if st["state"] == "stopped":
                st = app.kiwix.start()
            if st["state"] == "running":
                words = ask_keywords(q)
                want = int(app.cfg["ask_passages"]) * 2
                # Kiwix matches every word, so a long question often finds nothing. Widen step by step:
                # all key words, then the two longest, then each of the three longest on its own.
                longest = sorted(words, key=len, reverse=True)
                tries = [" ".join(words[:8]), " ".join(longest[:2])] + longest[:3]
                hits, seen_paths = [], set()
                for t in dict.fromkeys(x for x in tries if x):
                    if len(hits) >= want:
                        break
                    try:
                        found = app.kiwix.search(t, limit=want)
                    except Exception:
                        found = []
                    for h in found:
                        if h["path"] not in seen_paths:
                            seen_paths.add(h["path"])
                            hits.append(h)
                for h in hits:
                    if len(passages) >= int(app.cfg["ask_passages"]):
                        break
                    try:
                        text = app.kiwix.article_text(h["path"], words=words)
                    except Exception:
                        text = h.get("snippet") or ""
                    if not text:
                        continue
                    n = len(passages) + 1
                    passages.append("[%d] %s%s\n%s" % (n, h["title"], " (" + h["book"] + ")" if h.get("book") else "", text))
                    sources.append({"n": n, "title": h["title"], "book": h.get("book", ""), "route": "wiki/" + h["path"],
                                    "snippet": h.get("snippet", "")})
            else:
                emit(type="status", text=st["message"])
            emit(type="sources", sources=sources, library=st["state"])
            ok, msg = app.ollama.ensure(say=lambda s: emit(type="status", text=s))
            if not ok:
                emit(type="error", text=msg)
                return
            emit(type="status", text="Thinking…")
            user = ("Question: %s\n\nLibrary passages:\n\n%s" % (q, "\n\n".join(passages))) if passages else \
                   ("Question: %s\n\n(No library passages were found for this question.)" % q)
            last = [0.0]

            def thinking():
                if time.time() - last[0] > 2:
                    last[0] = time.time()
                    emit(type="status", text="The model is thinking it through…")
            try:
                for piece in app.ollama.chat_stream([{"role": "system", "content": ASK_SYSTEM}, {"role": "user", "content": user}], thinking):
                    emit(type="token", text=piece)
            except ConnectionAbortedError:
                raise
            except Exception as e:
                emit(type="error", text="The AI model stopped: %s" % e)
                return
            emit(type="done")
        except ConnectionAbortedError:
            return


def make_server(app, host, port):
    handler = type("BoundHandler", (Handler,), {"app": app})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def lan_addresses():
    out = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and not ip.startswith("169.254."):
                out.add(ip)
    except OSError:
        pass
    return sorted(out)


def build_parser():
    ap = argparse.ArgumentParser(description="Off-Grid Fieldbook for Windows: the local server.")
    ap.add_argument("-Lan", "--lan", action="store_true",
                    help="also listen on the home network (0.0.0.0) so phones can open it; record changes stay PC-only")
    ap.add_argument("-Port", "--port", type=int, default=None, help="port (default 8700)")
    ap.add_argument("-Data", "--data", default=None, help="data folder (default %%LOCALAPPDATA%%\\OffGridFieldbook)")
    ap.add_argument("-Library", "--library", default=None, help="offline library folder (sets library_root for this run)")
    ap.add_argument("-Open", "--open", action="store_true", help="open Fieldbook in the default browser once the server is up")
    return ap


def main(argv=None):
    a = build_parser().parse_args(argv)
    overrides = {"library_root": a.library} if a.library else {}
    cfg = Config(a.data or default_data_dir(), overrides)
    port = a.port or int(os.environ.get("OFFGRID_PORT") or DEFAULT_PORT)
    app = App(cfg, lan=a.lan)
    host = "0.0.0.0" if a.lan else "127.0.0.1"
    try:
        srv = make_server(app, host, port)
    except OSError as e:
        print("Fieldbook could not use port %d: %s" % (port, e))
        print("Is it already running? Open http://127.0.0.1:%d/" % port)
        return 1
    print("Off-Grid Fieldbook is running: http://127.0.0.1:%d/" % port)
    if a.lan:
        for ip in lan_addresses():
            print("  phones on the home network: http://%s:%d/  (read-only for records)" % (ip, port))
    print("  your data: %s" % cfg.data_dir)
    print("Close this window (or press Ctrl+C) to stop it.")
    sys.stdout.flush()
    # Closing the console window: stop the library reader this server started (only that one), then exit.
    import signal

    def on_close(*_):
        app.kiwix.stop()
        app.setup.cancel()
        os._exit(0)
    for sig in ("SIGBREAK", "SIGTERM"):
        if hasattr(signal, sig):
            try:
                signal.signal(getattr(signal, sig), on_close)
            except (OSError, ValueError):
                pass
    if a.open:
        import webbrowser
        threading.Timer(0.5, webbrowser.open, ["http://127.0.0.1:%d/" % port]).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        app.kiwix.stop()
        app.setup.cancel()
    return 0


if __name__ == "__main__":
    sys.exit(main())
