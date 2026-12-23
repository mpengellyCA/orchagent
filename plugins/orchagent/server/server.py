#!/usr/bin/env python3
"""orchAgent Mission Control dashboard: http://127.0.0.1:<port> (localhost only).

Reads the orchAgent config (ORCH_CONFIG or ~/.config/orchagent/config.toml). Writes only inside the state
directory. Rescans every 45 s in the background.
"""
import json, threading, time, uuid, datetime as dt, sys, os
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "lib"))
import scanner  # noqa: E402
import store  # noqa: E402
from orchagent import config, launcher, policy, queue  # noqa: E402
from orchagent import relay as orch_relay  # noqa: E402

WEB = HERE / "web"
CFG = DATA = INBOX = INSIGHTS = OVERRIDES = None
PORT = 7420
def with_view(item):
    """An open item with all of it as text (request_screen.plain). Without it the dashboard doesn't let it be approved."""
    from orchagent import request_screen
    if item.get("status") not in queue.OPEN:
        return item
    try:
        return {**item, "view": request_screen.plain(item)}
    except Exception as e:
        print(f"{item.get('id')}: can't be shown: {e!r}", flush=True)
        return item


class BadRequest(Exception):
    pass


lock = threading.Lock()
state = {"inv": None, "scanning": False}


def init(cfg, port=None):
    global CFG, DATA, INBOX, INSIGHTS, OVERRIDES, PORT
    CFG = cfg
    store.init(cfg)
    scanner.init(cfg)
    DATA = Path(cfg.state_dir)
    INBOX = DATA / "inbox.json"
    INSIGHTS = DATA / "insights.json"
    OVERRIDES = DATA / "projects.overrides.json"
    PORT = int(port if port is not None else os.environ.get("ORCH_PORT") or cfg.port)
    state["inv"] = None


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def read_json(p, default):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def write_json(p, obj):
    from orchagent import store as _st
    _st.replace_json(p, obj)


_scan_lock = threading.Lock()


def rescan():
    if not _scan_lock.acquire(blocking=False):
        return  # one scan at a time (the check and the set are one step)
    state["scanning"] = True
    try:
        inv = scanner.main()
        with lock:
            state["inv"] = inv
    except Exception as e:
        print("scan failed:", e, file=sys.stderr)
    finally:
        state["scanning"] = False
        _scan_lock.release()


def loop():
    while True:
        rescan()
        time.sleep(45)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else (json.dumps(body) if ctype == "application/json" else body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    MAX_BODY = 1 << 20

    def body(self):
        """The JSON request body (an object). A missing, negative, huge or non-numeric Content-Length, or a body
        that isn't a JSON object, raises BadRequest (answered 400) instead of crashing the request thread."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise BadRequest("bad Content-Length")
        if n < 0 or n > self.MAX_BODY:
            raise BadRequest("bad Content-Length")
        try:
            obj = json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, UnicodeDecodeError):
            raise BadRequest("body is not JSON")
        if not isinstance(obj, dict):
            raise BadRequest("body must be a JSON object")
        return obj

    def do_GET(self):
        if self.headers.get("Host", "") not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
            return self.send(403, {"error": "bad host"})  # DNS rebinding: another site's page reading the API
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            return self.send(200, (WEB / "index.html").read_bytes(), "text/html")
        if u.path.startswith("/web/"):
            f = (WEB / u.path[5:]).resolve()
            if WEB in f.parents and f.is_file():
                ct = {".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml"}.get(f.suffix, "text/plain")
                return self.send(200, f.read_bytes(), ct)
            return self.send(404, {"error": "not found"})
        if u.path == "/api/inventory":
            if q.get("refresh") or state["inv"] is None:
                rescan()
            with lock:
                inv = state["inv"] or read_json(DATA / "inventory.json", {})
            return self.send(200, inv)
        if u.path == "/api/insights":
            return self.send(200, read_json(INSIGHTS, {}))
        if u.path == "/api/inbox":
            return self.send(200, store.read())
        if u.path == "/api/managed":
            return self.send(200, launcher.overview(CFG))
        if u.path == "/api/queue":
            return self.send(200, [with_view(i) for i in queue.list(CFG, (q.get("status") or [None])[0] or None)])
        if u.path == "/api/delegations":
            return self.send(200, policy.list_delegations(CFG))
        if u.path == "/api/config":
            return self.send(200, {"userName": CFG.user_name, "port": PORT,
                                   "floor": policy.floor_names(CFG)})
        if u.path == "/api/relay":
            return self.send(200, read_json(DATA / "relay.json", {}))
        if u.path == "/api/session-requests":
            with store.requests(write=False) as r:
                return self.send(200, r)
        if u.path == "/api/dispatcher":
            return self.send(200, read_json(DATA / "dispatcher.json", {}))
        if u.path == "/api/doc":
            proj, rel = q.get("project", [""])[0], q.get("path", [""])[0]
            try:
                base = launcher.project_dir(CFG, proj)
            except ValueError:
                return self.send(404, {"error": "not found"})
            f = (base / rel).resolve()
            if base in f.parents and f.suffix.lower() == ".md" and f.is_file():
                return self.send(200, f.read_text(errors="ignore")[:400_000], "text/plain")
            return self.send(404, {"error": "not found"})
        return self.send(404, {"error": "not found"})

    def same_origin(self):
        """Block cross-site and DNS-rebinding requests: POSTs here can start agents."""
        host = self.headers.get("Host", "")
        if host not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
            return False
        origin = self.headers.get("Origin")
        # browsers always send Origin on a POST; a missing one means a script (e.g. curl from a child session)
        if origin not in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"):
            return False
        return (self.headers.get("Content-Type") or "").startswith("application/json")

    def queue_action(self, item_id, action, b):
        """Dashboard buttons: the user decides or answers a queued item (by is always "user")."""
        from orchagent import cli
        if not queue.get(CFG, item_id):
            return self.send(404, {"error": f"no queue item {item_id}"})
        try:
            if action == "decide":
                behavior = b.get("behavior")
                if behavior == "escalate":
                    return self.send(400, {"error": "the dashboard decides; escalation is the master's"})
                item = cli.apply_decision(CFG, item_id, behavior, b.get("scope") or "once", "user",
                                          (b.get("reason") or "").strip() or ("approved on the dashboard"
                                                                              if behavior == "allow" else "denied on the dashboard"),
                                          rev=b.get("rev"))
            elif action == "answer":
                text = (b.get("text") or "").strip()
                if not text:
                    return self.send(400, {"error": "empty answer"})
                item = cli.apply_answer(CFG, item_id, text, "user")
            else:
                return self.send(400, {"error": "bad action"})
        except queue.Changed:  # its own text is for the master
            return self.send(400, {"error": f"{item_id} changed since this page showed it: read it again"})
        except (ValueError, KeyError) as ex:
            return self.send(400, {"error": str(ex.args[0] if ex.args else ex)})
        return self.send(200, item)

    def do_POST(self):
        try:
            return self._post()
        except BadRequest as e:
            return self.send(400, {"error": str(e)})

    def _post(self):
        u = urlparse(self.path)
        if not self.same_origin():
            return self.send(403, {"error": "forbidden"})
        if u.path == "/api/inbox":
            b = self.body()
            text = (b.get("text") or "").strip()
            if not text:
                return self.send(400, {"error": "empty"})
            known = {p["name"] for p in (state["inv"] or {}).get("projects", [])}
            projs = b.get("projects") or ([b["project"]] if b.get("project") else [])
            projs = [p for p in dict.fromkeys(str(x) for x in projs) if not known or p in known][:8]
            m = {"id": uuid.uuid4().hex[:10], "ts": now(), "from": "user", "text": text[:8000],
                 "projects": projs, "project": projs[0] if projs else None, "status": "new", "replies": []}
            with store.inbox() as msgs:
                msgs.append(m)
            return self.send(200, m)
        if u.path == "/api/launch":
            b = self.body()
            project, prompt = (b.get("project") or "").strip(), (b.get("prompt") or "").strip()
            if not project or not prompt:
                return self.send(400, {"error": "project and prompt are required"})
            if b.get("type") == "desktop":
                with store.requests() as reqs:
                    r = {"id": uuid.uuid4().hex[:10], "ts": now(), "kind": "launch_desktop", "sessionId": None,
                         "title": (b.get("name") or project)[:60], "project": project, "text": prompt[:8000],
                         "name": (b.get("name") or "")[:60], "permission": b.get("permission") or "acceptEdits",
                         "model": b.get("model") or None, "status": "queued"}
                    reqs.append(r)
                return self.send(200, {"queued": r})
            try:
                e = launcher.launch(CFG, project, prompt, b.get("name"), b.get("permission"),
                                    b.get("model") or None, b.get("rc"))
            except Exception as ex:
                return self.send(400, {"error": str(ex)})
            return self.send(200, e)
        mparts = u.path.strip("/").split("/")  # api/managed/<key>/<action>
        if len(mparts) == 4 and mparts[:2] == ["api", "managed"]:
            key, action = mparts[2], mparts[3]
            b = self.body()
            try:
                if action == "message":
                    text = (b.get("text") or "").strip()
                    kind = "pause_report" if b.get("kind") == "pause_report" else "message"
                    if kind == "pause_report":
                        text = orch_relay.PAUSE_TEXT.format(user=CFG.user_name)
                    if not text:
                        return self.send(400, {"error": "empty"})
                    return self.send(200, launcher.message(CFG, key, text, kind))
                if action == "stop":
                    return self.send(200, launcher.stop(CFG, key))
                if action == "forget":
                    return self.send(200, launcher.forget(CFG, key))
            except Exception as ex:
                return self.send(400, {"error": str(ex)})
            return self.send(400, {"error": "bad action"})
        if u.path == "/api/session-requests":
            b = self.body()
            sid, kind = b.get("sessionId") or "", b.get("kind")
            text = (b.get("text") or "").strip()
            if not sid.startswith("local_") or kind not in ("pause_report", "message") or (kind == "message" and not text):
                return self.send(400, {"error": "need a desktop sessionId, kind pause_report|message, and text for messages"})
            sess = next((s for s in (state["inv"] or {}).get("sessions", []) + (state["inv"] or {}).get("otherSessions", []) if s["id"] == sid), None)
            if not sess:
                return self.send(404, {"error": "unknown session"})
            with store.requests() as reqs:
                if any(r["sessionId"] == sid and r["status"] == "queued" and r["kind"] == kind for r in reqs):
                    return self.send(409, {"error": "already queued for that session"})
                r = {"id": uuid.uuid4().hex[:10], "ts": now(), "sessionId": sid, "title": sess["title"], "project": sess.get("project"),
                     "kind": kind, "text": text[:4000], "status": "queued"}
                reqs.append(r)
                del reqs[:-200]
            return self.send(200, r)
        if u.path.startswith("/api/session-requests/") and u.path.endswith("/cancel"):
            rid = u.path.split("/")[3]
            with store.requests() as reqs:
                r = next((x for x in reqs if x["id"] == rid and x["status"] == "queued"), None)
                if not r:
                    return self.send(409, {"error": "not queued"})
                r["status"] = "cancelled"
            return self.send(200, r)
        qparts = u.path.strip("/").split("/")  # api/queue/<id>/decide|answer, api/delegations/<id>/revoke
        if len(qparts) == 4 and qparts[:2] == ["api", "queue"]:
            return self.queue_action(qparts[2], qparts[3], self.body())
        if len(qparts) == 4 and qparts[:2] == ["api", "delegations"] and qparts[3] == "revoke":
            try:
                return self.send(200, policy.revoke_delegation(CFG, qparts[2]))
            except KeyError as ex:
                return self.send(404, {"error": str(ex.args[0])})
        parts = u.path.strip("/").split("/")  # api/inbox/<id>/<action>
        if len(parts) == 4 and parts[:2] == ["api", "inbox"]:
            mid, action = parts[2], parts[3]
            b = self.body()
            with store.inbox() as msgs:
                m = store.find(msgs, mid)
                if not m:
                    return self.send(404, {"error": "no such message"})
                if action == "stop":
                    if m.get("status") == "new":
                        m["status"] = "stopped"
                        m.setdefault("replies", []).append({"ts": now(), "from": "agent", "text": "Cancelled before an agent started.", "mode": "stopped"})
                    elif m.get("status") == "working":
                        m["stopRequested"] = True  # dispatcher kills the agent's process group
                    else:
                        return self.send(409, {"error": "nothing running"})
                    return self.send(200, dict(m))
                if m.get("status") == "working" and action != "status":
                    return self.send(409, {"error": "agent is still working on this"})
                if action == "reply":
                    text = (b.get("text") or "").strip()
                    if not text:
                        return self.send(400, {"error": "empty"})
                    m.setdefault("replies", []).append({"ts": now(), "from": "user", "text": text[:8000]})
                    m["status"] = "new"
                elif action == "approve":
                    m.setdefault("replies", []).append({"ts": now(), "from": "user", "text": (b.get("text") or "Approved. Go ahead.")[:8000], "approval": True})
                    m["approved"] = True
                    m["status"] = "new"
                elif action == "status" and b.get("status") in ("done", "new"):
                    m["status"] = b["status"]
                else:
                    return self.send(400, {"error": "bad action"})
                out = dict(m)
            return self.send(200, out)
        if u.path == "/api/overrides":
            b = self.body()
            name = b.get("project")
            if not name:
                return self.send(400, {"error": "project required"})
            from orchagent import store as _st
            with _st.locked(OVERRIDES, {}) as ov:  # two edits at once must not drop one
                cur = ov.get(name, {})
                for k in ("priority", "status", "notes", "family", "summary"):
                    if k in b:
                        if b[k] in (None, ""):
                            cur.pop(k, None)
                        else:
                            cur[k] = b[k]
                ov[name] = cur
                cur = dict(cur)
            threading.Thread(target=rescan, daemon=True).start()
            return self.send(200, cur)
        return self.send(404, {"error": "not found"})


def make_server(cfg, port=None, scan=True):
    init(cfg, port)
    DATA.mkdir(parents=True, exist_ok=True)
    httpd = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    init_port = httpd.server_address[1]
    globals()["PORT"] = init_port
    if scan:
        threading.Thread(target=loop, daemon=True).start()
    return httpd


if __name__ == "__main__":
    try:
        cfg = config.load()
    except config.NotConfigured as e:
        sys.exit(f"orchAgent isn't set up on this machine: run `orchagent setup` ({e})")
    httpd = make_server(cfg)
    print(f"orchAgent Mission Control on http://127.0.0.1:{PORT}", flush=True)
    httpd.serve_forever()
