"""Live local dashboard: watch the factory's agents work.

  python3 -m factory dashboard --workdir DIR   # then open http://127.0.0.1:8765

Read-only: it only reads factory-logs/ (state, ledger, agent log) and never
changes the run. Bound to 127.0.0.1, so only this computer can open it.
Standard library only; the page refreshes itself every 2 seconds.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

from factory.ledger import TS_FORMAT, verify_ledger
from factory.reporter import STAGES

ROLES = ("manager", "builder", "tester", "reviewer")
NOW_FILE = "now.txt"


def _events(path: Path) -> List[Dict[str, Any]]:
    events = []
    if path.is_file():
        for line in path.read_text("utf-8", errors="replace").splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue  # a line being written right now
    return events


def _summary(event: Dict[str, Any]) -> str:
    p = event.get("payload", {})
    kind = event["type"]
    if kind == "model_call":
        return f"model {p.get('model')} · {p.get('tokens_in')}/{p.get('tokens_out')} tokens · {p.get('latency_ms', 0):.0f} ms"
    if kind == "tool_call":
        if p.get("kind"):
            return f"{p['kind']} {p.get('path') or p.get('name') or ''}".strip()
        return f"ran {' '.join(p.get('argv', []))[:80]} → exit {p.get('exit_code')}"
    if kind == "state_transition":
        changes = p.get("changes", [])
        runs = [c["run"] for c in changes if "run" in c]
        if runs:
            return f"stage {runs[-1]['from'].lower()} → {runs[-1]['to'].lower()}"
        tasks = [f"{c['task']} {c['to'].lower()}" for c in changes if "task" in c]
        return (p.get("action", "") + (": " + ", ".join(tasks[:4]) if tasks else "")).strip()
    if kind == "gate":
        return f"{p.get('gate')} {p.get('verdict')}" + (f" — {p['reasons'][0]}" if p.get("reasons") else "")
    if kind in ("handoff", "handoff_rejected"):
        return f"{p.get('type', 'hand-off')} {'accepted' if kind == 'handoff' else 'rejected'}"
    if kind == "test_run":
        if "passed" in p:
            return f"{p.get('step')}: {p['passed']} passed, {p['failed']} failed (exit {p.get('exit_code')})"
        return f"{p.get('step')}: exit {p.get('exit_code')}"
    if kind == "commit":
        return f"commit {p.get('sha', '')[:8]} {p.get('message', '')[:60]}"
    if kind == "failure":
        return f"{p.get('kind')}: {str(p.get('reason') or p.get('error') or '')[:80]}"
    if kind == "human_input":
        return f"person answered: {p.get('answer', '')[:80]}"
    if kind == "decision":
        return f"decision {p.get('decision_id')}: {p.get('summary', '')[:80]}"
    if kind == "delivery":
        return f"{p.get('status')} {p.get('reason', '')}".strip()
    return kind


def status(logs: Path, *, verify: bool = True) -> Dict[str, Any]:
    """Everything the page shows, derived only from recorded files."""
    logs = Path(logs)
    state_path = logs / "state.json"
    if not state_path.is_file():
        return {"ok": False, "error": f"no run found in {logs}"}
    state = json.loads(state_path.read_text("utf-8"))
    events = _events(logs / "ledger.jsonl")
    run_state = state["state"]

    tasks = []
    active: Dict[str, List[str]] = {role: [] for role in ROLES}
    for tid, t in sorted(state["tasks"].items(), key=lambda kv: int(kv[0].split("-")[1])):
        doing = None
        if t["status"] == "IN_PROGRESS":
            doing = t["verifier"] if t.get("verification") else t["owner"]
            active[doing].append(f"{tid} {t['title']}")
        tasks.append({"id": tid, "title": t["title"], "owner": t["owner"], "verifier": t.get("verifier"),
                      "phase": t["phase"].lower(), "status": t["status"], "attempts": t["attempts"],
                      "doing": doing, "last_failure": t.get("last_failure")})

    agent_log = (logs / "agent-log.txt").read_text("utf-8", errors="replace").splitlines() \
        if (logs / "agent-log.txt").is_file() else []
    last_by_role: Dict[str, str] = {}
    calls_by_role: Dict[str, int] = {role: 0 for role in ROLES}
    for event in events:
        actor = event.get("actor")
        if actor in ROLES:
            last_by_role[actor] = f"{event['ts'][11:19]} · {_summary(event)}"
            if event["type"] == "model_call":
                calls_by_role[actor] += 1

    usage: Dict[str, Dict[str, int]] = {}
    for e in events:
        if e["type"] == "model_call":
            p = e["payload"]
            u = usage.setdefault(p["model"], {"calls": 0, "input_tokens": 0, "output_tokens": 0})
            u["calls"] += 1
            u["input_tokens"] += p["tokens_in"] if isinstance(p.get("tokens_in"), int) else 0
            u["output_tokens"] += p["tokens_out"] if isinstance(p.get("tokens_out"), int) else 0
    tests = next((e["payload"] for e in reversed(events) if e["type"] == "test_run"), None)
    started = events[0]["ts"] if events else None
    elapsed = None
    if started:
        begin = datetime.strptime(started, TS_FORMAT).replace(tzinfo=timezone.utc)
        end_event = next((e for e in reversed(events) if e["type"] == "delivery"), None)
        end = datetime.strptime(end_event["ts"], TS_FORMAT).replace(tzinfo=timezone.utc) if end_event \
            else datetime.now(timezone.utc)
        elapsed = int((end - begin).total_seconds())

    integrity = None
    if verify:
        check = verify_ledger(logs / "ledger.jsonl")
        integrity = {"ok": check.ok, "events": check.events_checked,
                     "error": check.errors[0] if check.errors else None}

    current = run_state.lower()
    return {
        "ok": True,
        "run_id": state["run_id"],
        "state": run_state,
        "now": (logs / NOW_FILE).read_text("utf-8").strip() if (logs / NOW_FILE).is_file() else "",
        "stages": STAGES[:-1],
        "current_stage": current,
        "outcome": state.get("outcome"),
        "recovery": state.get("recovery"),
        "gates": {g: r["status"] for g, r in state["gates"].items()},
        "tasks": tasks,
        "agents": [{"role": r, "active": active[r], "last": last_by_role.get(r, ""), "model_calls": calls_by_role[r]}
                   for r in ROLES],
        "usage": usage,
        "tests": tests,
        "human_interventions": sum(e["type"] == "human_input" for e in events),
        "elapsed_s": elapsed,
        "feed": [{"ts": e["ts"][11:19], "actor": e.get("actor"), "type": e["type"], "text": _summary(e)}
                 for e in events[-40:]][::-1],
        "agent_log": agent_log[-25:][::-1],
        "integrity": integrity,
    }


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Factory dashboard</title>
<style>
:root{--bg:#eef3fb;--card:#fff;--ink:#1f2a44;--muted:#6b7a99;--line:#e3e9f4;--accent:#3f6fe8;
--ok:#12a150;--warn:#d98e04;--bad:#e5484d;--idle:#a9bde0}
@media (prefers-color-scheme:dark){:root{--bg:#0d1226;--card:#161e3f;--ink:#e8ecf8;--muted:#9aa6c7;--line:#26305a;
--accent:#6d93ff;--ok:#33c172;--warn:#f0b429;--bad:#f97066;--idle:#4a5a8a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 system-ui,-apple-system,Segoe UI,sans-serif}
main{max-width:1280px;margin:0 auto;padding:16px}h1{font-size:18px;margin:0}h2{font-size:13px;text-transform:uppercase;
letter-spacing:.06em;color:var(--muted);margin:0 0 10px}.card{background:var(--card);border:1px solid var(--line);
border-radius:18px;padding:16px;box-shadow:0 1px 2px rgba(31,42,68,.04),0 8px 24px rgba(31,42,68,.06)}.grid{display:grid;gap:12px}.top{display:flex;flex-wrap:wrap;gap:12px;align-items:center;
justify-content:space-between;margin-bottom:12px}.badge{display:inline-block;padding:2px 10px;border-radius:999px;
font-weight:600;font-size:12px;color:#fff;background:var(--idle)}.muted{color:var(--muted)}
.pipe{display:flex;flex-wrap:wrap;gap:6px}.step{flex:1 1 110px;padding:8px;border-radius:8px;border:1px solid var(--line);
text-align:center;font-size:12px;color:var(--muted)}.step.done{border-color:var(--ok);color:var(--ok)}
.step.cur{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
.agents{grid-template-columns:repeat(auto-fit,minmax(230px,1fr))}.agent .name{font-weight:700;text-transform:capitalize}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--idle);margin-right:6px}
.dot.on{background:var(--ok);box-shadow:0 0 0 4px color-mix(in srgb,var(--ok) 25%,transparent)}
.cols{grid-template-columns:repeat(auto-fit,minmax(220px,1fr))}.task{border:1px solid var(--line);border-radius:8px;
padding:8px;margin-bottom:8px;font-size:13px}.task .id{font-weight:700}.gates{display:flex;flex-wrap:wrap;gap:6px}
.gate{padding:4px 10px;border-radius:6px;font-weight:600;font-size:12px;border:1px solid var(--line)}
.PASS{color:var(--ok);border-color:var(--ok)}.FAIL{color:var(--bad);border-color:var(--bad)}
.STALE{color:var(--warn);border-color:var(--warn)}table{width:100%;border-collapse:collapse;font-size:13px}
td,th{padding:4px 6px;border-bottom:1px solid var(--line);text-align:left}.feed{max-height:340px;overflow:auto;font-size:12.5px}
.feed div{padding:3px 0;border-bottom:1px dashed var(--line)}.two{grid-template-columns:2fr 1fr}
@media (max-width:820px){.two{grid-template-columns:1fr}}code{font-size:12px}
</style></head><body><main>
<div class="top"><div><h1 id="title">Factory dashboard</h1><div class="muted" id="now">loading…</div></div>
<div><span class="badge" id="state">…</span> <span class="muted" id="elapsed"></span></div></div>
<div class="card" style="margin-bottom:12px"><h2>Stages</h2><div class="pipe" id="pipe"></div>
<div class="muted" id="note" style="margin-top:8px"></div></div>
<h2>Agents</h2><div class="grid agents" id="agents" style="margin-bottom:12px"></div>
<div class="grid two" style="margin-bottom:12px">
<div class="card"><h2>Tasks</h2><div class="grid cols" id="board"></div></div>
<div class="grid"><div class="card"><h2>Quality gates</h2><div class="gates" id="gates"></div></div>
<div class="card"><h2>Tests</h2><div id="tests" class="muted">no test run yet</div></div>
<div class="card"><h2>Model usage</h2><table id="usage"></table><div class="muted" id="humans" style="margin-top:8px"></div></div>
<div class="card"><h2>Trail</h2><div id="integrity" class="muted"></div></div></div></div>
<div class="grid two"><div class="card"><h2>Live activity (ledger)</h2><div class="feed" id="feed"></div></div>
<div class="card"><h2>Agent log</h2><div class="feed" id="log"></div></div></div>
</main><script>
const COLOR={DELIVERED:'var(--ok)',BLOCKED:'var(--bad)',RECOVERING:'var(--warn)'};
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmt=s=>s==null?'':`${Math.floor(s/3600)}h ${Math.floor(s%3600/60)}m ${s%60}s`;
async function tick(){let d;try{d=await (await fetch('api/status',{cache:'no-store'})).json()}catch(e){
document.getElementById('now').textContent='dashboard cannot reach the factory files';return}
if(!d.ok){document.getElementById('now').textContent=d.error;return}
document.getElementById('title').textContent='Factory · '+d.run_id;
document.getElementById('now').textContent=d.now||d.current_stage.replace(/_/g,' ');
const st=document.getElementById('state');st.textContent=d.state;st.style.background=COLOR[d.state]||'var(--accent)';
document.getElementById('elapsed').textContent=fmt(d.elapsed_s);
const idx=d.stages.indexOf(d.current_stage);const finished=d.state==='DELIVERED';
document.getElementById('pipe').innerHTML=d.stages.map((s,i)=>`<div class="step ${finished||i<idx?'done':i===idx?'cur':''}">${esc(s.replace(/_/g,' '))}</div>`).join('');
let note='';if(d.recovery)note='Recovering: '+esc(JSON.stringify(d.recovery.causes).slice(0,240));
if(d.outcome)note=esc(d.outcome.status+(d.outcome.reason?': '+d.outcome.reason:''));
document.getElementById('note').innerHTML=note;
document.getElementById('agents').innerHTML=d.agents.map(a=>`<div class="card agent"><div class="name"><span class="dot ${a.active.length?'on':''}"></span>${a.role}</div>
<div>${a.active.length?esc(a.active.join(', ')):'<span class=muted>idle</span>'}</div>
<div class="muted" style="margin-top:6px;font-size:12px">${esc(a.last)||'no actions yet'}</div>
<div class="muted" style="font-size:12px">${a.model_calls} model calls</div></div>`).join('');
const groups={'Waiting':['PENDING','READY','ASSIGNED'],'In progress':['IN_PROGRESS'],'Verified':['COMPLETED'],'Failed / blocked':['FAILED','BLOCKED']};
document.getElementById('board').innerHTML=Object.entries(groups).map(([name,sts])=>{const ts=d.tasks.filter(t=>sts.includes(t.status));
return `<div><div class="muted" style="font-weight:600;margin-bottom:6px">${name} (${ts.length})</div>${ts.map(t=>`<div class="task"><span class="id">${t.id}</span> ${esc(t.title)}
<div class="muted">${t.owner}${t.verifier?' → verified by '+t.verifier:''} · ${t.phase.replace(/_/g,' ')} · attempt ${t.attempts}</div>
${t.doing?`<div style="color:var(--ok)">● ${t.doing} working</div>`:''}${t.last_failure&&t.status!=='COMPLETED'?`<div style="color:var(--bad)">${esc(t.last_failure).slice(0,140)}</div>`:''}</div>`).join('')}</div>`}).join('');
document.getElementById('gates').innerHTML=Object.entries(d.gates).map(([g,s])=>`<span class="gate ${s}">${g} ${s}</span>`).join('');
const t=d.tests;document.getElementById('tests').innerHTML=t?(t.passed!=null?`<b style="color:var(--ok)">${t.passed} passed</b> · <b style="color:${t.failed?'var(--bad)':'var(--muted)'}">${t.failed} failed</b> · ${esc(t.step)} (exit ${t.exit_code})`:`${esc(t.step)}: exit ${t.exit_code} (counts unavailable)`):'no test run yet';
document.getElementById('usage').innerHTML='<tr><th>model</th><th>calls</th><th>tokens in</th><th>out</th></tr>'+Object.entries(d.usage).map(([m,u])=>`<tr><td><code>${esc(m)}</code></td><td>${u.calls}</td><td>${u.input_tokens}</td><td>${u.output_tokens}</td></tr>`).join('');
document.getElementById('humans').textContent=`Human interventions: ${d.human_interventions}`;
const i=d.integrity;document.getElementById('integrity').innerHTML=i?(i.ok?`<span style="color:var(--ok)">Ledger verified</span> · ${i.events} events`:`<span style="color:var(--bad)">Ledger problem: ${esc(i.error)}</span>`):'';
document.getElementById('feed').innerHTML=d.feed.map(e=>`<div><span class="muted">${e.ts}</span> <b>${esc(e.actor)}</b> ${esc(e.text)}</div>`).join('');
document.getElementById('log').innerHTML=d.agent_log.map(l=>`<div>${esc(l)}</div>`).join('')||'<span class="muted">no model calls yet</span>';}
tick();setInterval(tick,2000);
</script></body></html>"""


def make_server(logs: Path, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    logs = Path(logs)
    cache: Dict[str, Any] = {"size": -1, "integrity": None}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def _send(self, code: int, body: bytes, kind: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path.split("?")[0] == "/api/status":
                try:
                    size = (logs / "ledger.jsonl").stat().st_size if (logs / "ledger.jsonl").exists() else 0
                    data = status(logs, verify=size != cache["size"])
                    if data.get("integrity") is not None:
                        cache.update(size=size, integrity=data["integrity"])
                    else:
                        data["integrity"] = cache["integrity"]
                    body = json.dumps(data).encode()
                except Exception as exc:  # a half-written file must not break the page
                    body = json.dumps({"ok": False, "error": f"reading the run: {type(exc).__name__}"}).encode()
                self._send(200, body, "application/json")
            elif self.path.split("?")[0] in ("/", "/index.html"):
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            else:
                self._send(404, b"not found", "text/plain")

    return ThreadingHTTPServer((host, port), Handler)


def serve(logs: Path, port: int = 8765) -> None:
    server = make_server(logs, port=port)
    print(f"Dashboard: http://127.0.0.1:{server.server_address[1]}  (Ctrl+C to stop; read-only)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
