#!/usr/bin/env python3
"""Local server for the BD tax return helper.

Serves the static UI from ./static and stores one JSON file per person and
assessment year in ./data/people/<person>/<year>.json, plus each person's documents
(returns, tax cards, certificates) in ./data/people/<person>/docs/. No third-party dependencies. Binds to 127.0.0.1 by default
(--host 0.0.0.0 inside Docker, where the port is published to localhost only).

    python3 server.py            # http://127.0.0.1:8765
    python3 server.py --port 9000
"""
import argparse
import json
import os
import re
import secrets
import shutil
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pdftext

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
DATA = ROOT / "data"
PEOPLE = DATA / "people"
REMOVED = DATA / "removed"
MAX_PDF_BYTES = 20 * 1024 * 1024
YEAR_RE = re.compile(r"^\d{4}-\d{4}$")  # e.g. 2026-2027 (assessment year)
PID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
MAX_BACKUPS_PER_YEAR = 30
YEARS_URL = re.compile(r"^/api/people/([^/]+)/years(?:/([^/?]+))?/?(?:\?.*)?$")
PERSON_URL = re.compile(r"^/api/people/([^/?]+)/?(?:\?.*)?$")
VERSIONS_URL = re.compile(r"^/api/people/([^/]+)/years/(\d{4}-\d{4})/versions(?:/([^/?]+))?/?(?:\?.*)?$")
AUTO_BACKUP_RE = re.compile(r"^\d{8}-\d{4}$")         # rolling autosave backups, e.g. 20261129-2339
LABEL_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")        # named backups, e.g. before-import
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
DOCS_URL = re.compile(r"^/api/people/([^/]+)/docs(?:/([^/?]+))?/?(?:\?.*)?$")
DOC_ID_RE = re.compile(r"^[a-f0-9]{16}$")
DOC_KINDS = ("return", "taxcard", "other")
# what a document's bytes start with -> (content type, file extension). Only these are kept.
DOC_TYPES = ((b"%PDF-", "application/pdf", ".pdf"), (b"\x89PNG\r\n\x1a\n", "image/png", ".png"), (b"\xff\xd8\xff", "image/jpeg", ".jpg"))
docs_lock = threading.Lock()  # one writer at a time for a person's docs/index.json
# The latest fill plan the app sent for autofill.py (GET/PUT /api/autofill). Kept in memory only, never written to disk.
autofill_plan = {"plan": None}


def person_dir(pid):
    return PEOPLE / pid


def person_name(pid):
    try:
        return json.loads((person_dir(pid) / "person.json").read_text("utf-8")).get("name") or pid
    except (OSError, ValueError):
        return pid


def person_years(pid):
    return sorted(p.stem for p in person_dir(pid).glob("*.json") if YEAR_RE.match(p.stem))


def list_people():
    if not PEOPLE.exists():
        return []
    out = [{"id": d.name, "name": person_name(d.name), "years": person_years(d.name)}
           for d in PEOPLE.iterdir() if d.is_dir() and PID_RE.match(d.name)]
    return sorted(out, key=lambda x: x["name"].lower())


def write_json(path, obj):
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, path)


def backup_dir(pid, year):
    d = person_dir(pid) / "backups" / year
    d.mkdir(parents=True, exist_ok=True)
    return d


def backup_now(pid, year, label=None):
    """Copy a year's file into its backups folder before it changes.

    Without a label it's a rolling autosave backup: at most one a minute, and only the last
    MAX_BACKUPS_PER_YEAR are kept. With a label (e.g. "before-import") it gets its own file that's never rotated away,
    so an undo or restore always has the version from just before the change."""
    p = person_dir(pid) / f"{year}.json"
    if not p.exists():
        return None
    d = backup_dir(pid, year)
    if label:
        dest = d / f"{label}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    else:
        dest = d / f"{time.strftime('%Y%m%d-%H%M')}.json"
    shutil.copy2(p, dest)
    autos = sorted(x for x in d.glob("*.json") if AUTO_BACKUP_RE.match(x.stem))
    for old in autos[:-MAX_BACKUPS_PER_YEAR]:
        old.unlink()
    return dest


def version_info(path):
    """A backup's name and time, plus who and what it's for, so the right one can be picked from a list."""
    info = {"name": path.stem, "savedAt": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(path.stat().st_mtime))}
    m = re.search(r"(\d{8})-(\d{4,6})$", path.stem)
    if m:  # the time it was taken is in the name; mtime is the time of the version it holds
        d, t = m.groups()
        info["takenAt"] = f"{d[:4]}-{d[4:6]}-{d[6:]} {t[:2]}:{t[2:4]}" + (f":{t[4:]}" if len(t) == 6 else "")
    try:
        doc = json.loads(path.read_text("utf-8"))
        prof, sub = doc.get("profile") or {}, doc.get("submission") or {}
        info.update(profileName=prof.get("name", ""), tin=prof.get("tin", ""), ackNo=sub.get("ackNo", ""),
                    locked=bool(doc.get("locked")), notes=(sub.get("notes") or "")[:160])
    except (OSError, ValueError):
        info["unreadable"] = True
    return info


def docs_dir(pid):
    return person_dir(pid) / "docs"


def read_docs(pid):
    """A person's documents: [{id, name, type, size, kind, ay, label, checklist, effects, addedAt}]."""
    try:
        docs = json.loads((docs_dir(pid) / "index.json").read_text("utf-8"))
        return docs if isinstance(docs, list) else []
    except (OSError, ValueError):
        return []


def write_docs(pid, docs):
    docs_dir(pid).mkdir(parents=True, exist_ok=True)
    write_json(docs_dir(pid) / "index.json", docs)


def doc_file(pid, doc):
    ext = next((e for _, t, e in DOC_TYPES if t == doc.get("type")), ".bin")
    return docs_dir(pid) / f"{doc['id']}{ext}"


def clean_doc_meta(body):
    """The parts of a document's record the app may set, checked. Anything else in the body is ignored."""
    out = {}
    if "kind" in body:
        out["kind"] = body["kind"] if body["kind"] in DOC_KINDS else "other"
    if "ay" in body:
        out["ay"] = body["ay"] if isinstance(body["ay"], str) and YEAR_RE.match(body["ay"]) else ""
    for k in ("label", "checklist"):
        if k in body:
            out[k] = str(body[k] or "").strip()[:120]
    if "effects" in body:
        out["effects"] = body["effects"] if isinstance(body["effects"], dict) else {}
    return out


def slugify(name):
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30] or "person"
    pid, n = base, 2
    while person_dir(pid).exists():
        pid, n = f"{base}-{n}", n + 1
    return pid


def migrate_single_user():
    """Older versions kept one person's years directly in ./data. Move them into a "me" profile."""
    old = [p for p in DATA.glob("*.json") if YEAR_RE.match(p.stem)]
    if not old:
        return
    me = person_dir("me")
    if me.exists():
        print(f"Not migrating {len(old)} year file(s) in {DATA}: {me} already exists.", flush=True)
        return
    me.mkdir(parents=True)
    write_json(me / "person.json", {"name": "Me"})
    for p in old:
        os.replace(p, me / p.name)
    if (DATA / "backups").exists():
        os.replace(DATA / "backups", me / "backups")
    print(f"Moved {len(old)} year file(s) into {me}", flush=True)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC), **kwargs)

    def log_message(self, fmt, *args):
        pass  # keep the terminal quiet

    def end_headers(self):
        # make browsers revalidate the UI files so app updates show up on refresh
        if not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def send_json(self, obj, status=HTTPStatus.OK):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self.send_json({"error": "invalid JSON"}, HTTPStatus.BAD_REQUEST)
            return None

    def match_years(self):
        """(person id, year or None) for /api/people/<id>/years[/<year>], else None after an error."""
        m = YEARS_URL.match(self.path)
        if not m or not PID_RE.match(m.group(1)) or (m.group(2) and not YEAR_RE.match(m.group(2))):
            self.send_json({"error": "bad path"}, HTTPStatus.BAD_REQUEST)
            return None
        if not person_dir(m.group(1)).is_dir():
            self.send_json({"error": "no such person"}, HTTPStatus.NOT_FOUND)
            return None
        return m.group(1), m.group(2)

    def match_person(self):
        m = PERSON_URL.match(self.path)
        if not m or not PID_RE.match(m.group(1)) or not person_dir(m.group(1)).is_dir():
            self.send_json({"error": "no such person"}, HTTPStatus.NOT_FOUND)
            return None
        return m.group(1)

    def do_GET(self):
        if self.path.split("?")[0] == "/api/autofill":
            return self.send_json(autofill_plan)
        if self.path.split("?")[0] in ("/api/people", "/api/people/"):
            return self.send_json({"people": list_people()})
        if VERSIONS_URL.match(self.path):
            return self.get_versions()
        if DOCS_URL.match(self.path):
            return self.get_docs()
        if YEARS_URL.match(self.path):
            got = self.match_years()
            if got is None:
                return
            pid, year = got
            if year is None:
                return self.send_json({"years": person_years(pid)})
            p = person_dir(pid) / f"{year}.json"
            if not p.exists():
                return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            return self.send_json(json.loads(p.read_text("utf-8")))
        if self.path.startswith("/api/"):
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        return super().do_GET()

    def get_versions(self):
        """GET .../years/<year>/versions lists a year's backups, newest first; .../versions/<name> returns one."""
        m = VERSIONS_URL.match(self.path)
        pid, year, name = m.groups()
        if not PID_RE.match(pid) or not person_dir(pid).is_dir():
            return self.send_json({"error": "no such person"}, HTTPStatus.NOT_FOUND)
        d = person_dir(pid) / "backups" / year
        if name is None:
            files = sorted(d.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True) if d.is_dir() else []
            return self.send_json({"versions": [version_info(x) for x in files]})
        name = urllib.parse.unquote(name)
        p = d / f"{name}.json"
        if not VERSION_RE.match(name) or not p.is_file():
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        return self.send_json(json.loads(p.read_text("utf-8")))

    def match_docs(self):
        """(person id, document id or None) for /api/people/<id>/docs[/<doc>], else None after an error."""
        m = DOCS_URL.match(self.path)
        pid, did = m.groups()
        if not PID_RE.match(pid) or not person_dir(pid).is_dir():
            self.send_json({"error": "no such person"}, HTTPStatus.NOT_FOUND)
            return None
        if did is not None and not DOC_ID_RE.match(did):
            self.send_json({"error": "no such document"}, HTTPStatus.NOT_FOUND)
            return None
        return pid, did

    def get_docs(self):
        """GET .../docs lists a person's documents; .../docs/<id> returns the file itself, to view in the browser."""
        got = self.match_docs()
        if got is None:
            return
        pid, did = got
        docs = read_docs(pid)
        if did is None:
            return self.send_json({"docs": docs})
        doc = next((d for d in docs if d.get("id") == did), None)
        p = doc and doc_file(pid, doc)
        if not p or not p.is_file():
            return self.send_json({"error": "no such document"}, HTTPStatus.NOT_FOUND)
        data = p.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", doc["type"])
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", "inline; filename*=UTF-8''" + urllib.parse.quote(doc.get("name") or p.name))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def add_doc(self):
        """POST .../docs?name=&kind=&ay=&label=&checklist= with the file as the body. Keeps it in the person's docs folder."""
        got = self.match_docs()
        if got is None:
            return
        pid, did = got
        if did is not None:
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        length = int(self.headers.get("Content-Length", 0))
        if not 0 < length <= MAX_PDF_BYTES:
            return self.send_json({"error": "The file is empty or larger than 20 MB."}, HTTPStatus.BAD_REQUEST)
        data = self.rfile.read(length)
        kind = next(((t, e) for magic, t, e in DOC_TYPES if data.startswith(magic)), None)
        if not kind:
            return self.send_json({"error": "Only PDF, PNG and JPEG files can be kept."}, HTTPStatus.BAD_REQUEST)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).items()}
        name = Path(q.get("name", "")).name.strip()[:120] or f"document{kind[1]}"
        doc = {"id": secrets.token_hex(8), "name": name, "type": kind[0], "size": length, "kind": "other", "ay": "",
               "label": "", "checklist": "", "effects": {}, "addedAt": time.strftime("%Y-%m-%d %H:%M:%S")}
        doc.update(clean_doc_meta(q))
        with docs_lock:
            docs = read_docs(pid)
            docs_dir(pid).mkdir(parents=True, exist_ok=True)
            tmp = doc_file(pid, doc).with_suffix(".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, doc_file(pid, doc))
            write_docs(pid, docs + [doc])
        return self.send_json(doc)

    def update_doc(self):
        """PUT .../docs/<id> {kind?, ay?, label?, checklist?, effects?} changes a document's record, not the file."""
        got = self.match_docs()
        if got is None:
            return
        pid, did = got
        body = self.read_body()
        if body is None:
            return
        if did is None or not isinstance(body, dict):
            return self.send_json({"error": "bad request"}, HTTPStatus.BAD_REQUEST)
        with docs_lock:
            docs = read_docs(pid)
            doc = next((d for d in docs if d.get("id") == did), None)
            if doc is None:
                return self.send_json({"error": "no such document"}, HTTPStatus.NOT_FOUND)
            doc.update(clean_doc_meta(body))
            write_docs(pid, docs)
        return self.send_json(doc)

    def delete_doc(self):
        """DELETE .../docs/<id> deletes the file for good. The app undoes what it filled in before calling this."""
        got = self.match_docs()
        if got is None:
            return
        pid, did = got
        if did is None:
            return self.send_json({"error": "bad request"}, HTTPStatus.BAD_REQUEST)
        with docs_lock:
            docs = read_docs(pid)
            doc = next((d for d in docs if d.get("id") == did), None)
            if doc is None:
                return self.send_json({"error": "no such document"}, HTTPStatus.NOT_FOUND)
            doc_file(pid, doc).unlink(missing_ok=True)
            write_docs(pid, [d for d in docs if d.get("id") != did])
        return self.send_json({"ok": True})

    def do_POST(self):
        if self.path.split("?")[0] == "/api/pdf-text":
            return self.pdf_text()
        if DOCS_URL.match(self.path):
            return self.add_doc()
        # add a person: {"name": "..."}
        if self.path.split("?")[0] not in ("/api/people", "/api/people/"):
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        body = self.read_body()
        if body is None:
            return
        name = str(body.get("name", "")).strip()[:80]
        if not name:
            return self.send_json({"error": "name required"}, HTTPStatus.BAD_REQUEST)
        pid = slugify(name)
        person_dir(pid).mkdir(parents=True)
        write_json(person_dir(pid) / "person.json", {"name": name})
        return self.send_json({"id": pid, "name": name, "years": []})

    def pdf_text(self):
        # text of an uploaded PDF (a filed return), read in memory and never written to disk
        length = int(self.headers.get("Content-Length", 0))
        if not 0 < length <= MAX_PDF_BYTES:
            return self.send_json({"error": "The file is empty or larger than 20 MB."}, HTTPStatus.BAD_REQUEST)
        data = self.rfile.read(length)
        try:
            return self.send_json({"pages": pdftext.extract(data)})
        except pdftext.PDFError as e:
            return self.send_json({"error": f"Couldn't read the PDF: {e}."}, HTTPStatus.BAD_REQUEST)
        except Exception:  # malformed or unusual PDF
            return self.send_json({"error": "Couldn't read the PDF. Save the return from the website's Return View as a PDF and try that file."}, HTTPStatus.BAD_REQUEST)

    def do_DELETE(self):
        if DOCS_URL.match(self.path):
            return self.delete_doc()
        if YEARS_URL.match(self.path):
            # remove a year (used to undo an import that created it): the file moves into its backups, nothing is deleted
            got = self.match_years()
            if got is None:
                return
            pid, year = got
            p = person_dir(pid) / f"{year}.json"
            if year is None or not p.exists():
                return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            os.replace(p, backup_dir(pid, year) / f"removed-{time.strftime('%Y%m%d-%H%M%S')}.json")
            return self.send_json({"ok": True})
        # remove a person: their folder moves to data/removed/, nothing is deleted
        if not PERSON_URL.match(self.path):
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        pid = self.match_person()
        if pid is None:
            return
        REMOVED.mkdir(parents=True, exist_ok=True)
        os.replace(person_dir(pid), REMOVED / f"{pid}-{time.strftime('%Y%m%d-%H%M%S')}")
        return self.send_json({"ok": True})

    def do_PUT(self):
        if self.path.split("?")[0] == "/api/autofill":
            plan = self.read_body()
            if plan is None:
                return
            if not isinstance(plan, dict) or not isinstance(plan.get("pages"), list):
                return self.send_json({"error": "bad plan"}, HTTPStatus.BAD_REQUEST)
            autofill_plan["plan"] = plan
            return self.send_json({"ok": True})
        if DOCS_URL.match(self.path):
            return self.update_doc()
        if PERSON_URL.match(self.path):  # rename: {"name": "..."}
            pid = self.match_person()
            if pid is None:
                return
            body = self.read_body()
            if body is None:
                return
            name = str(body.get("name", "")).strip()[:80]
            if not name:
                return self.send_json({"error": "name required"}, HTTPStatus.BAD_REQUEST)
            write_json(person_dir(pid) / "person.json", {"name": name})
            return self.send_json({"id": pid, "name": name})
        if not YEARS_URL.match(self.path):
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        got = self.match_years()
        if got is None:
            return
        pid, year = got
        if year is None:
            return self.send_json({"error": "bad path"}, HTTPStatus.BAD_REQUEST)
        doc = self.read_body()
        if doc is None:
            return
        # ?backup=<label> (e.g. before-import) keeps a named copy of the current version that isn't rotated away
        label = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("backup", [""])[0]
        if label and not LABEL_RE.match(label):
            return self.send_json({"error": "bad backup label"}, HTTPStatus.BAD_REQUEST)
        kept = backup_now(pid, year, label or None)
        write_json(person_dir(pid) / f"{year}.json", doc)
        # the named backup's version name, so the app can put this version back later (e.g. when a document is removed)
        return self.send_json({"ok": True, "savedAt": time.strftime("%Y-%m-%d %H:%M:%S"), "backup": kept.stem if kept and label else ""})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=os.environ.get("TAX_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("TAX_PORT", 8765)))
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    DATA.mkdir(exist_ok=True)
    migrate_single_user()
    PEOPLE.mkdir(exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Tax helper running at {url}  (Ctrl+C to stop)", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
