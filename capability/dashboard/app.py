"""Catalog, run history, evidence, and a chat front door over invoke()."""

from __future__ import annotations

import json
import mimetypes
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from ..adapters.meridian import ARTIFACTS_DIR, REPO_ROOT
from ..chatbot.client import turn
from ..cli import _load_env
from ..mcp.read_api import handle_read
from ..mcp.runs import evidence_dirs, load_runs
from ..mcp.tools import catalog
from ..store import latest_by_id
from .handoff import DashboardEscalator

HOST = "127.0.0.1"
PORT = 8765
EVIDENCE_ROOT = REPO_ROOT / "evidence"
_HANDOFF_LOCK = threading.Lock()
_HANDOFF: DashboardEscalator | None = None


def _handoff_snapshot() -> dict:
    with _HANDOFF_LOCK:
        return _HANDOFF.snapshot() if _HANDOFF is not None else {"waiting": False}


def _set_handoff(esc: DashboardEscalator | None) -> None:
    global _HANDOFF
    with _HANDOFF_LOCK:
        _HANDOFF = esc


def _read_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def _snapshot() -> dict:
    artifacts = list(latest_by_id(ARTIFACTS_DIR).values())
    stored = load_runs()
    by_id = {row.get("run_id"): row for row in stored if row.get("run_id")}
    evidence = []
    for path in evidence_dirs()[:50]:
        result = _read_json(path / "result.json")
        evidence.append({"name": path.name, "result": result})
        if result and result.get("run_id") and result["run_id"] not in by_id:
            by_id[result["run_id"]] = result
    runs = sorted(by_id.values(), key=lambda row: str(row.get("run_id") or ""), reverse=True)
    return {"tools": catalog(artifacts), "runs": runs, "evidence": evidence}


def _page() -> bytes:
    payload = json.dumps(_snapshot(), default=str)
    return _HTML.replace("__DATA__", payload).encode("utf-8")


def _json_response(handler: BaseHTTPRequestHandler, payload: object, status: int = 200) -> None:
    body = json.dumps(payload, default=str).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


_HTML = r"""<!DOCTYPE html>
<html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MERIDIAN CORE</title>
<style>
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; }
  body { font: 14px/1.45 ui-sans-serif, system-ui, sans-serif; background: #0b1220; color: #e2e8f0; }
  a { color: #7dd3fc; }
  .shell { display: grid; grid-template-rows: auto 1fr; height: 100vh; }
  .top { display: flex; align-items: baseline; justify-content: space-between; gap: 16px;
         padding: 12px 20px; border-bottom: 1px solid #1e293b; background: #0f172a; }
  .top h1 { font-size: 16px; margin: 0; letter-spacing: .02em; }
  .top .muted { margin: 2px 0 0; font-size: 12px; }
  .live { font-size: 11px; color: #86efac; }
  .live::before { content: ""; display: inline-block; width: 7px; height: 7px; margin-right: 6px;
                  border-radius: 99px; background: #22c55e; }
  .layout { display: grid; grid-template-columns: minmax(360px, 40%) 1fr; min-height: 0; }
  @media (max-width: 900px) { .layout { grid-template-columns: 1fr; } }
  .chat, .ops { display: flex; flex-direction: column; min-height: 0; }
  .chat { border-right: 1px solid #1e293b; background: #0f172a; }
  .muted { color: #94a3b8; }
  .log { flex: 1; overflow: auto; padding: 12px 16px; display: flex; flex-direction: column; gap: 10px; }
  .bubble { max-width: 92%; padding: 10px 12px; border-radius: 14px; white-space: pre-wrap; }
  .bubble.user { align-self: flex-end; background: #1d4ed8; }
  .bubble.bot { align-self: flex-start; background: #1e293b; border: 1px solid #334155; }
  .bubble.busy { color: #94a3b8; font-style: italic; }
  .meta { font-size: 11px; color: #94a3b8; }
  .composer { padding: 12px 16px 16px; border-top: 1px solid #1e293b; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; }
  .chip { background: #1e293b; border: 1px solid #334155; color: #e2e8f0; border-radius: 999px;
          padding: 4px 10px; cursor: pointer; font-size: 12px; }
  .chip:hover { border-color: #38bdf8; }
  .row { display: flex; gap: 8px; }
  textarea { flex: 1; resize: none; height: 56px; background: #0b1220; color: #e2e8f0;
             border: 1px solid #334155; border-radius: 10px; padding: 8px 10px; font: inherit; }
  button.send { background: #2563eb; color: white; border: 0; border-radius: 10px; padding: 0 16px; cursor: pointer; }
  button.send:disabled { opacity: .5; cursor: default; }
  .ops { overflow: hidden; background: #0b1220; }
  .tabs { display: flex; gap: 4px; padding: 10px 16px 0; border-bottom: 1px solid #1e293b; }
  .tab { background: transparent; border: 0; color: #94a3b8; padding: 8px 12px; cursor: pointer; font: inherit; }
  .tab.on { color: #e2e8f0; border-bottom: 2px solid #38bdf8; }
  .counts { display: flex; flex-wrap: wrap; gap: 6px; padding: 10px 16px 0; }
  .panel { flex: 1; overflow: auto; padding: 8px 16px 32px; }
  .badge { display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 12px; }
  .success { background: #14532d; } .business_outcome { background: #1e3a5f; }
  .failed { background: #7f1d1d; } .escalated { background: #7c2d12; }
  .handoff { display: none; margin: 0 16px 10px; padding: 10px 12px; border: 1px solid #c2410c;
             background: #431407; border-radius: 10px; }
  .handoff.on { display: block; }
  .handoff strong { display: block; margin-bottom: 4px; }
  .handoff .row { margin-top: 8px; }
  .handoff button { border: 0; border-radius: 8px; padding: 6px 12px; cursor: pointer; font: inherit; }
  .handoff #resume { background: #16a34a; color: white; }
  .handoff #abort { background: #7f1d1d; color: white; }
  table { border-collapse: collapse; width: 100%; }
  td, th { border-bottom: 1px solid #1e293b; padding: 7px 8px; text-align: left; vertical-align: top; }
  tr.latest td { background: #172033; }
  pre { white-space: pre-wrap; margin: 0; font-size: 12px; }
</style>
</head><body>
<div class="shell">
  <div class="top">
    <div>
      <h1>MERIDIAN CORE</h1>
      <p class="muted">Chat picks a recorded capability. Replay runs it. Guardrails stay on the driver.</p>
    </div>
    <div class="live" id="live">watching runs</div>
  </div>
  <div class="layout">
    <section class="chat">
      <div class="log" id="log"></div>
      <div class="composer">
        <div class="chips">
          <button class="chip" data-q="what can you do">what can you do</button>
          <button class="chip" data-q="check the balance for member 100234">balance 100234</button>
          <button class="chip" data-q="transfer 1 from 100987-S0001 to 100987-MMKT-3 for 100987">transfer 100987</button>
          <button class="chip" data-q="check the balance for member 999999">no such member</button>
          <button class="chip" data-q="open a new share for 102777">open share 102777</button>
          <button class="chip" data-q="place a hold on 101555">hold 101555</button>
          <button class="chip" data-q="find member by last name Johnson">last name Johnson</button>
          <button class="chip" data-q="update info for member 103001">update 103001</button>
        </div>
        <div id="handoff" class="handoff">
          <strong>Handoff — look at the live browser</strong>
          <div class="muted" id="handoff-why"></div>
          <div class="row">
            <button type="button" id="resume">Resume</button>
            <button type="button" id="abort">Abort</button>
          </div>
        </div>
        <div class="row">
          <textarea id="input" placeholder="Ask in plain language"></textarea>
          <button class="send" id="send">Send</button>
        </div>
        <p class="muted" style="margin:8px 0 0">
          <label><input type="checkbox" id="headed" checked> Show the live browser (stays open on the last page)</label>
          &nbsp;
          <label><input type="checkbox" id="confirm"> Ask me before irreversible clicks</label>
          &nbsp;
          <label><input type="checkbox" id="fallback"> Skip the model (known phrases only)</label>
        </p>
      </div>
    </section>
    <section class="ops">
      <div class="tabs">
        <button class="tab on" data-tab="runs">Runs</button>
        <button class="tab" data-tab="catalog">Catalog</button>
        <button class="tab" data-tab="evidence">Evidence</button>
      </div>
      <div class="counts" id="counts"></div>
      <div class="panel" id="panel">Loading…</div>
    </section>
  </div>
</div>
<script>
const DATA = __DATA__;
let SNAP = DATA;
let TAB = 'runs';
function badge(s) {
  return '<span class="badge ' + (s || '') + '">' + (s || '') + '</span>';
}
function tail(p) {
  if (!p) return '';
  const parts = String(p).split(/[/\\]/);
  return parts[parts.length - 1] || p;
}
function esc(s) {
  return String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
}
function counts(data) {
  const c = {success:0, business_outcome:0, escalated:0, failed:0};
  (data.runs||[]).forEach(r => { if (c[r.status] != null) c[r.status]++; });
  document.getElementById('counts').innerHTML =
    Object.entries(c).map(([k,v]) => badge(k) + ' ' + v).join(' &nbsp; ');
}
function renderPanel() {
  const data = SNAP;
  counts(data);
  const el = document.getElementById('panel');
  if (TAB === 'catalog') {
    el.innerHTML = '<table><tr><th>tool</th><th>description</th><th>role</th></tr>' +
      (data.tools||[]).map(t => `<tr>
        <td><code>${esc(t.name)}</code></td>
        <td>${esc(t.description)}</td>
        <td>${esc(t.risk.required_role)}${t.risk.has_risky_steps ? ' (risky)' : ''}</td>
      </tr>`).join('') + '</table>';
    return;
  }
  if (TAB === 'evidence') {
    el.innerHTML = '<table><tr><th>dir</th><th>status</th><th>capability</th></tr>' +
      (data.evidence||[]).map(e => {
        const r = e.result || {};
        return `<tr><td><a href="/evidence/${encodeURIComponent(e.name)}/">${esc(e.name)}</a></td>
          <td>${badge(r.status)}</td><td><code>${esc(r.capability_id || '')}</code></td></tr>`;
      }).join('') + '</table>';
    return;
  }
  const rows = data.runs || [];
  if (!rows.length) { el.innerHTML = '<p class="muted">No runs yet. Send a chat request or replay from the CLI.</p>'; return; }
  el.innerHTML = '<table><tr><th>status</th><th>capability</th><th>run</th><th>detail</th><th>evidence</th></tr>' +
    rows.map((r, i) => `<tr class="${i===0?'latest':''}">
      <td>${badge(r.status)}</td>
      <td><code>${esc(r.capability_id)}</code></td>
      <td><code>${esc(r.run_id)}</code><br><span class="muted">${esc(r.duration_ms)}ms · ${esc(r.steps_executed)}/${esc(r.steps_total)} steps</span></td>
      <td><pre>${esc(JSON.stringify(r.outputs || r.outcome || r.failure, null, 2))}</pre></td>
      <td><a href="/evidence/${encodeURIComponent(tail(r.evidence_dir))}/">${esc(tail(r.evidence_dir))}</a></td>
    </tr>`).join('') + '</table>';
}
function addBubble(who, text, extra) {
  const el = document.createElement('div');
  el.className = 'bubble ' + who + (extra || '');
  el.textContent = text;
  document.getElementById('log').appendChild(el);
  el.scrollIntoView({ behavior: 'smooth', block: 'end' });
  return el;
}
async function refresh() {
  try {
    SNAP = await fetch('/api/snapshot').then(x => x.json());
    renderPanel();
  } catch (e) {}
}
async function send(text) {
  text = (text || '').trim();
  if (!text) return;
  const input = document.getElementById('input');
  const btn = document.getElementById('send');
  input.value = '';
  addBubble('user', text);
  const busy = addBubble('bot', 'One moment…', ' busy');
  btn.disabled = true;
  const poll = setInterval(pollHandoff, 400);
  try {
    const confirm = document.getElementById('confirm').checked;
    const r = await fetch('/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text,
        fallback: document.getElementById('fallback').checked,
        headed: document.getElementById('headed').checked || confirm,
        confirm,
      }),
    });
    const j = await r.json();
    busy.remove();
    const result = j.result || {};
    const status = (result.status || j.reason || 'ok');
    addBubble('bot', j.reply || '(no reply)');
    if (j.tool) {
      const meta = document.createElement('div');
      meta.className = 'meta';
      meta.innerHTML = badge(status) + ' <code>' + esc(j.tool) + '</code> · ' + esc(j.reason || '');
      document.getElementById('log').appendChild(meta);
    }
    await refresh();
  } catch (err) {
    busy.remove();
    addBubble('bot', 'Request failed: ' + err);
  } finally {
    clearInterval(poll);
    document.getElementById('handoff').classList.remove('on');
    btn.disabled = false;
    input.focus();
  }
}
async function pollHandoff() {
  try {
    const j = await fetch('/api/handoff').then(x => x.json());
    const box = document.getElementById('handoff');
    if (j.waiting) {
      box.classList.add('on');
      document.getElementById('handoff-why').textContent =
        (j.step || '') + (j.why ? ' — ' + j.why : '');
    } else {
      box.classList.remove('on');
    }
  } catch (e) {}
}
async function answerHandoff(resume) {
  await fetch('/api/handoff', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: resume ? 'resume' : 'abort' }),
  });
}
document.querySelectorAll('.tab').forEach(t => t.onclick = () => {
  TAB = t.dataset.tab;
  document.querySelectorAll('.tab').forEach(x => x.classList.toggle('on', x === t));
  renderPanel();
});
renderPanel();
addBubble('bot', 'Hi. I can check a member balance, transfer funds, open a new share, or place a hold. Ask what I can do. If it is not on that list, I will say no.');
document.getElementById('send').onclick = () => send(document.getElementById('input').value);
document.getElementById('input').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(document.getElementById('input').value); }
});
document.querySelectorAll('.chip').forEach(c => c.onclick = () => send(c.dataset.q));
document.getElementById('resume').onclick = () => answerHandoff(true);
document.getElementById('abort').onclick = () => answerHandoff(false);
setInterval(refresh, 4000);
</script>
</body></html>
"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if path in {"/", "/index.html", "/dashboard", "/chat"}:
            body = _page()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/snapshot":
            _json_response(self, _snapshot())
            return

        if path == "/api/handoff":
            _json_response(self, _handoff_snapshot())
            return

        if handle_read(self):
            return

        if path.startswith("/evidence/"):
            rel = unquote(path[len("/evidence/") :])
            if rel.endswith("/"):
                rel = rel[:-1]
            target = (EVIDENCE_ROOT / rel).resolve()
            if EVIDENCE_ROOT.resolve() not in target.parents and target != EVIDENCE_ROOT.resolve():
                self.send_error(403)
                return
            if target.is_dir():
                listing = "".join(
                    f'<li><a href="{p.name}{"/" if p.is_dir() else ""}">{p.name}</a></li>'
                    for p in sorted(target.iterdir())
                )
                body = f"<html><body><h1>{target.name}</h1><ul>{listing}</ul></body></html>".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if not target.is_file():
                self.send_error(404)
                return
            data = target.read_bytes()
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/api/handoff":
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                _json_response(self, {"ok": False}, status=400)
                return
            action = str(body.get("action") or "").strip().lower()
            with _HANDOFF_LOCK:
                esc = _HANDOFF
            ok = bool(esc and esc.resolve(action != "abort", str(body.get("note") or "")))
            _json_response(self, {"ok": ok, "waiting": _handoff_snapshot().get("waiting")})
            return
        if parsed.path != "/api/chat":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            _json_response(self, {"ok": False, "reply": "invalid JSON"}, status=400)
            return
        text = str(body.get("text") or "").strip()
        if not text:
            _json_response(self, {"ok": False, "reply": "Say what you want me to do."}, status=400)
            return
        fallback = bool(body.get("fallback", False))
        confirm = bool(body.get("confirm", False))
        headed = bool(body.get("headed", True)) or confirm
        operator = DashboardEscalator() if confirm else None
        if operator is not None:
            _set_handoff(operator)
        try:
            payload = turn(
                text,
                prefer_fallback=fallback,
                headed=headed,
                unattended=confirm,
                operator=operator,
            )
        except Exception as exc:  # noqa: BLE001 — surface to the chat, do not crash the server
            _json_response(self, {"ok": False, "reply": f"Run failed: {exc}", "tool": None, "result": None})
            return
        finally:
            _set_handoff(None)
        _json_response(self, payload)

    def log_message(self, fmt: str, *args) -> None:
        print("%s - %s" % (self.address_string(), fmt % args), flush=True)


def main(port: int = PORT) -> None:
    _load_env()
    class Server(ThreadingHTTPServer):
        allow_reuse_address = False

    server = Server((HOST, port), Handler)
    print(f"chat + dashboard on http://{HOST}:{port}/", flush=True)
    print("  left: chat   right: runs / catalog / evidence", flush=True)
    print("  POST /api/chat   GET /api/snapshot   GET /api/runs", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
