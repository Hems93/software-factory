"""Factory app: one local screen to check readiness, start jobs, watch agents and answer questions.

  python3 -m factory app            # then open http://127.0.0.1:8770

Local only (127.0.0.1). Actions that start a job or send an answer need a
per-session key embedded in the page, so other websites cannot trigger them.
Never shows secrets. Jobs live in ~/factory-jobs/<name>/ (override: --jobs-root).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from factory.dashboard import PAGE as JOB_PAGE
from factory.dashboard import status as job_status

FACTORY_REPO = Path(__file__).resolve().parent.parent
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")


class FactoryApp:
    def __init__(self, jobs_root: Path) -> None:
        self.jobs_root = Path(jobs_root).expanduser()
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self.key = secrets.token_urlsafe(24)
        self.processes: Dict[str, subprocess.Popen] = {}
        self._readiness: Dict[str, Any] = {"at": 0.0, "items": []}

    # -- data ------------------------------------------------------------------------

    def readiness(self) -> Any:
        if time.time() - self._readiness["at"] > 15:
            from factory.readiness import readiness
            self._readiness = {"at": time.time(), "items": readiness()}
        return self._readiness["items"]

    def logs(self, name: str) -> Path:
        return self.jobs_root / name / "repo" / "factory-logs"

    def running(self, name: str) -> bool:
        process = self.processes.get(name)
        return process is not None and process.poll() is None

    def jobs(self) -> Any:
        out = []
        for workdir in sorted(self.jobs_root.iterdir()):
            if not workdir.is_dir() or not NAME.match(workdir.name):
                continue
            state_file = self.logs(workdir.name) / "state.json"
            state = json.loads(state_file.read_text()) if state_file.is_file() else None
            tasks = state["tasks"].values() if state else []
            out.append({"name": workdir.name, "state": state["state"] if state else "STARTING",
                        "running": self.running(workdir.name),
                        "question": (workdir / "question.json").is_file(),
                        "done": sum(t["status"] == "COMPLETED" for t in tasks), "total": len(tasks)})
        return out

    def job(self, name: str) -> Dict[str, Any]:
        workdir = self.jobs_root / name
        question = None
        if (workdir / "question.json").is_file():
            try:
                question = json.loads((workdir / "question.json").read_text())
            except ValueError:
                question = None
        output = (workdir / "factory.out").read_text(errors="replace").splitlines()[-40:] \
            if (workdir / "factory.out").is_file() else []
        return {"name": name, "running": self.running(name), "question": question, "output": output}

    # -- actions ----------------------------------------------------------------------

    def start(self, name: str, repo: str, problem: str, repo_link: str = "") -> Dict[str, Any]:
        if not NAME.match(name):
            return {"ok": False, "error": "job name: lowercase letters, digits and dashes"}
        if not repo.strip() or not problem.strip():
            return {"ok": False, "error": "repository URL and problem statement are required"}
        workdir = self.jobs_root / name
        if workdir.exists():
            return {"ok": False, "error": f"job '{name}' already exists; resume it instead"}
        workdir.mkdir(parents=True)
        problem_file = self.jobs_root / f".{name}-problem.md"
        problem_file.write_text(problem, encoding="utf-8")
        argv = [sys.executable, "-m", "factory", "run", "--repo", repo.strip(), "--problem", str(problem_file),
                "--workdir", str(workdir)]
        if repo_link.strip():
            argv += ["--repo-link", repo_link.strip()]
        return self._spawn(name, argv)

    def resume(self, name: str) -> Dict[str, Any]:
        if not NAME.match(name) or not (self.logs(name) / "state.json").is_file():
            return {"ok": False, "error": "no such job"}
        if self.running(name):
            return {"ok": False, "error": "already running"}
        return self._spawn(name, [sys.executable, "-m", "factory", "resume", "--workdir", str(self.jobs_root / name)])

    def answer(self, name: str, qid: str, text: str) -> Dict[str, Any]:
        workdir = self.jobs_root / name
        if not NAME.match(name) or not (workdir / "question.json").is_file():
            return {"ok": False, "error": "no open question"}
        (workdir / "answer.json").write_text(json.dumps({"id": qid, "answer": text[:4000]}), encoding="utf-8")
        return {"ok": True}

    def _spawn(self, name: str, argv: list) -> Dict[str, Any]:
        workdir = self.jobs_root / name
        log = (workdir / "factory.out").open("ab")
        env = dict(os.environ, PYTHONUNBUFFERED="1")
        self.processes[name] = subprocess.Popen(argv, cwd=FACTORY_REPO, stdout=log, stderr=subprocess.STDOUT,
                                                stdin=subprocess.DEVNULL, env=env, start_new_session=True)
        log.close()
        return {"ok": True, "name": name}


def make_server(app: FactoryApp, port: int = 8770) -> ThreadingHTTPServer:
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def _send(self, code: int, body: Any, kind: str = "application/json") -> None:
            data = body if isinstance(body, bytes) else (body.encode() if isinstance(body, str) else json.dumps(body).encode())
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _host_ok(self) -> bool:
            actual = server.server_address[1]
            return self.headers.get("Host", "") in allowed_hosts | {f"127.0.0.1:{actual}", f"localhost:{actual}"}

        def do_GET(self) -> None:
            if not self._host_ok():
                return self._send(403, {"error": "local access only"})
            url = urlparse(self.path)
            parts = [p for p in url.path.split("/") if p]
            try:
                if not parts:
                    return self._send(200, APP_PAGE.replace("__KEY__", app.key), "text/html; charset=utf-8")
                if parts == ["api", "readiness"]:
                    return self._send(200, app.readiness())
                if parts == ["api", "jobs"]:
                    return self._send(200, app.jobs())
                if len(parts) == 3 and parts[:2] == ["api", "job"] and NAME.match(parts[2]):
                    return self._send(200, app.job(parts[2]))
                if len(parts) >= 2 and parts[0] == "job" and NAME.match(parts[1]):
                    if parts[2:] == []:
                        return self._send(200, JOB_PAGE, "text/html; charset=utf-8")
                    if parts[2:] == ["api", "status"]:
                        return self._send(200, job_status(app.logs(parts[1])))
            except Exception as exc:  # a half-written file must never break the screen
                return self._send(200, {"ok": False, "error": f"{type(exc).__name__}"})
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            if not self._host_ok() or self.headers.get("X-Factory-Key") != app.key:
                return self._send(403, {"ok": False, "error": "not allowed"})
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 1_000_000)) or b"{}")
            except ValueError:
                return self._send(400, {"ok": False, "error": "bad request"})
            path = urlparse(self.path).path
            if path == "/api/start":
                return self._send(200, app.start(str(body.get("name", "")), str(body.get("repo", "")),
                                                 str(body.get("problem", "")), str(body.get("repo_link", ""))))
            if path == "/api/resume":
                return self._send(200, app.resume(str(body.get("name", ""))))
            if path == "/api/answer":
                return self._send(200, app.answer(str(body.get("name", "")), str(body.get("id", "")),
                                                  str(body.get("answer", ""))))
            self._send(404, {"error": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    return server


def serve(jobs_root: Path, port: int = 8770) -> None:
    app = FactoryApp(jobs_root)
    server = make_server(app, port)
    print(f"Factory app: http://127.0.0.1:{server.server_address[1]}  (jobs in {app.jobs_root}; Ctrl+C to stop)",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


APP_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Hems Factory</title>
<style>
:root{--bg:#eef3fb;--side:#f7f9fd;--card:#fff;--ink:#1f2a44;--muted:#6b7a99;--line:#e3e9f4;--sky:#5bcef8;--blue:#3f6fe8;
--navy:#1e3a9a;--indigo:#120a5e;--violet:#6e3ce0;--soft:#dde7fb;--soft2:#eaf0fd;--ok:#12a150;--bad:#e5484d;--warn:#d98e04;
--shadow:0 1px 2px rgba(31,42,68,.04),0 8px 24px rgba(31,42,68,.06)}
@media (prefers-color-scheme:dark){:root{--bg:#0d1226;--side:#121937;--card:#161e3f;--ink:#e8ecf8;--muted:#9aa6c7;--line:#26305a;
--soft:#1f2c5c;--soft2:#1a2450;--shadow:none}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}
.shell{display:grid;grid-template-columns:250px 1fr;min-height:100vh}
aside{background:linear-gradient(180deg,var(--side),color-mix(in srgb,var(--violet) 5%,var(--side)));border-right:1px solid var(--line);padding:20px 14px;position:sticky;top:0;height:100vh}
.brand{display:flex;align-items:center;gap:10px;margin:0 6px 26px}.logo{width:40px;height:40px;border-radius:11px;
background:linear-gradient(135deg,var(--violet),var(--blue));display:grid;place-items:center;box-shadow:0 6px 16px color-mix(in srgb,var(--violet) 35%,transparent)}
.logo i{display:grid;grid-template-columns:repeat(3,5px);gap:3px}.logo i b{width:5px;height:5px;border-radius:50%;background:#fff}
.brand span{font-size:19px;font-weight:800;letter-spacing:-.01em}.brand small{display:block;font-size:11px;color:var(--muted);font-weight:500}
.navlabel{font-size:11px;font-weight:700;letter-spacing:.08em;color:var(--muted);margin:18px 10px 6px}
.nav{display:flex;align-items:center;gap:12px;width:100%;border:0;background:none;color:var(--ink);font:inherit;font-size:15px;
padding:10px 12px;border-radius:12px;cursor:pointer;text-align:left}.nav svg{width:20px;height:20px;stroke:currentColor;fill:none;stroke-width:1.8;flex:0 0 auto}
.nav:hover{background:var(--soft2)}.nav.on{background:var(--card);box-shadow:var(--shadow);color:var(--violet);font-weight:600}
.count{margin-left:auto;background:var(--card);color:var(--violet);font-weight:700;font-size:12px;border-radius:8px;padding:1px 8px;border:1px solid var(--line)}
.count.alert{background:var(--warn);color:#fff;border-color:var(--warn)}
main{padding:22px 26px;min-width:0}.hello{display:flex;justify-content:space-between;align-items:flex-end;margin-bottom:18px;gap:12px;flex-wrap:wrap}
.hello h1{margin:0;font-size:22px;font-weight:500}.hello h1 b{display:block;font-weight:800;color:var(--navy)}
@media (prefers-color-scheme:dark){.hello h1 b{color:var(--ink)}}
.card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:18px;margin-bottom:14px;box-shadow:var(--shadow)}
.tint{background:linear-gradient(160deg,var(--soft),var(--soft2));border-color:transparent}
h2{font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin:0 0 12px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px}
.stat .big{font-size:30px;font-weight:800;color:var(--navy)}@media (prefers-color-scheme:dark){.stat .big{color:var(--ink)}}
.row{display:flex;gap:10px;align-items:flex-start;padding:9px 0;border-bottom:1px solid var(--line)}.row:last-child{border-bottom:0}
.tag{font-size:12px;font-weight:600;padding:3px 10px;border-radius:8px;background:var(--card);border:1px solid var(--line);color:var(--blue);flex:0 0 auto}
.tag.ok{color:var(--ok)}.tag.bad{color:var(--bad)}.muted{color:var(--muted)}
.dots{display:flex;gap:5px;flex-wrap:wrap;margin-top:8px}.dots i{width:14px;height:14px;border-radius:50%;background:color-mix(in srgb,var(--blue) 22%,transparent)}
.dots i.on{background:var(--blue)}
input,textarea{width:100%;font:inherit;padding:10px 12px;border-radius:12px;border:1px solid var(--line);background:var(--soft2);color:var(--ink)}
input:focus,textarea:focus{outline:2px solid color-mix(in srgb,var(--blue) 45%,transparent);border-color:var(--blue)}
textarea{min-height:170px}label{display:block;font-weight:600;margin:12px 0 5px;color:var(--navy)}@media (prefers-color-scheme:dark){label{color:var(--ink)}}
.btn{background:linear-gradient(135deg,var(--blue),var(--violet));color:#fff;border:0;border-radius:12px;padding:10px 18px;font:inherit;font-weight:700;cursor:pointer;box-shadow:0 6px 16px color-mix(in srgb,var(--blue) 30%,transparent)}
.btn.ghost{background:var(--card);color:var(--blue);border:1px solid var(--blue);box-shadow:none}
.job{cursor:pointer;transition:transform .12s}.job:hover{transform:translateY(-2px);border-color:var(--blue)}
.state{font-size:12px;font-weight:700;padding:3px 10px;border-radius:8px;color:#fff;background:var(--blue)}
.state.DELIVERED{background:var(--ok)}.state.BLOCKED{background:var(--bad)}.state.RECOVERING{background:var(--warn)}
iframe{width:100%;height:1500px;border:0;border-radius:18px;background:var(--bg)}
.q{border:2px solid var(--warn)}pre{white-space:pre-wrap;font-size:12.5px;max-height:280px;overflow:auto;margin:0}
@media (max-width:860px){.shell{grid-template-columns:1fr}aside{position:static;height:auto}}
</style></head><body><div class="shell">
<aside><div class="brand"><div class="logo"><i>${'<b></b>'.repeat(9)}</i></div><div><span>Hems Factory</span><small>autonomous software factory</small></div></div>
<div id="nav"></div></aside>
<main><div class="hello"><h1>Welcome,<b>Hems Factory control room</b></h1><div class="muted" id="clock"></div></div><div id="main"></div></main></div>
<script>
document.querySelector('.logo i').innerHTML='<b></b>'.repeat(9);
const KEY="__KEY__";let view="overview",current=null,timer=null,counts={jobs:0,run:0,q:0,fix:0};
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const get=u=>fetch(u,{cache:'no-store'}).then(r=>r.json());
const post=(u,b)=>fetch(u,{method:'POST',headers:{'Content-Type':'application/json','X-Factory-Key':KEY},body:JSON.stringify(b)}).then(r=>r.json());
const ICON={overview:'<svg viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg>',
start:'<svg viewBox="0 0 24 24"><path d="M13 2 4 14h7l-1 8 9-12h-7z"/></svg>',
jobs:'<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/></svg>',
job:'<svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="17" rx="2"/><path d="M3 9h18M8 2v4M16 2v4"/></svg>',
ready:'<svg viewBox="0 0 24 24"><path d="M12 3 4 6v6c0 5 3.5 8 8 9 4.5-1 8-4 8-9V6z"/></svg>'};
function nav(){const items=[['overview','Overview',counts.fix?{n:counts.fix,a:true}:null],['start','Start a job',null],['jobs','Jobs',{n:counts.jobs,a:counts.q>0}]];
let h='<div class="navlabel">MAIN</div>'+items.map(([k,l,c])=>`<button class="nav ${view===k?'on':''}" onclick="go('${k}')">${ICON[k]}${l}${c?`<span class="count ${c.a?'alert':''}">${c.n}</span>`:''}</button>`).join('');
if(current)h+=`<div class="navlabel">CURRENT JOB</div><button class="nav ${view==='job'?'on':''}" onclick="go('job')">${ICON.job}${esc(current)}${counts.q?'<span class="count alert">?</span>':''}</button>`;
document.getElementById('nav').innerHTML=h}
function go(v,name){view=v;if(name)current=name;nav();render()}
function dots(done,total){const n=Math.min(total,14);const on=total?Math.round(done/total*n):0;return '<div class="dots">'+Array.from({length:n},(_,i)=>`<i class="${i<on?'on':''}"></i>`).join('')+'</div>'}
async function refreshCounts(){try{const j=await get('/api/jobs');counts.jobs=j.length;counts.run=j.filter(x=>x.running).length;counts.q=j.filter(x=>x.question).length;nav();return j}catch(e){return []}}
async function render(){clearInterval(timer);const m=document.getElementById('main');
if(view==='overview'){const [r,j]=await Promise.all([get('/api/readiness'),refreshCounts()]);counts.fix=r.filter(i=>!i.ok).length;nav();
m.innerHTML=`<div class="grid" style="margin-bottom:14px">
<div class="card stat tint"><h2>Readiness</h2><div class="big" style="color:${counts.fix?'var(--bad)':'var(--ok)'}">${counts.fix?counts.fix+' to fix':'Ready'}</div>${dots(r.length-counts.fix,r.length)}</div>
<div class="card stat"><h2>Jobs</h2><div class="big">${j.length}</div><div class="muted">${counts.run} running now</div></div>
<div class="card stat"><h2>Questions for you</h2><div class="big" style="color:${counts.q?'var(--warn)':'var(--navy)'}">${counts.q}</div><div class="muted">answered here, never by editing files</div></div></div>
<div class="card"><h2>Readiness checklist</h2>${r.map(i=>`<div class="row"><span class="tag ${i.ok?'ok':'bad'}">${i.ok?'ready':'to fix'}</span><div><b>${esc(i.label)}</b> <span class="muted">· ${esc(i.group)}${i.detail?' · '+esc(i.detail):''}</span>${!i.ok&&i.fix?`<div class="muted">→ ${esc(i.fix)}</div>`:''}</div></div>`).join('')}</div>`;
timer=setInterval(()=>view==='overview'&&render(),15000)}
if(view==='start'){m.innerHTML=`<div class="card tint"><h2>Start a job</h2>
<div class="muted">After you press Start it is hands off: the factory works alone. You only watch, restart, or answer its questions here.</div></div>
<div class="card"><label>Job name</label><input id="name" placeholder="e.g. challenge">
<label>Challenge repository URL</label><input id="repo" placeholder="https://github.com/owner/repo.git">
<label>Repository web link (shown on the big screen, optional)</label><input id="link" placeholder="https://github.com/owner/repo">
<label>Problem statement (paste exactly as given)</label><textarea id="problem"></textarea>
<div style="margin-top:14px"><button class="btn" onclick="start()">Start the factory</button> <span id="msg" class="muted"></span></div></div>`}
if(view==='jobs'){const j=await refreshCounts();m.innerHTML=`<div class="grid">${j.map(x=>`<div class="card job ${x.question?'q':''}" onclick="go('job','${x.name}')">
<div style="display:flex;justify-content:space-between;align-items:center;gap:8px"><b style="font-size:16px">${esc(x.name)}</b><span class="state ${x.state}">${esc(x.state.replace(/_/g,' '))}</span></div>
<div class="muted" style="margin-top:6px">${x.running?'● running':'not running'} · ${x.done}/${x.total} tasks verified</div>${dots(x.done,x.total)}
${x.question?'<div style="color:var(--warn);font-weight:700;margin-top:8px">● a question is waiting for you</div>':''}</div>`).join('')||'<div class="card tint muted">No jobs yet. Use “Start a job”.</div>'}</div>`;
timer=setInterval(()=>view==='jobs'&&render(),5000)}
if(view==='job'){m.innerHTML=`<div id="jobtop"></div><iframe src="/job/${current}/" title="live job view"></iframe>`;await jobTop();timer=setInterval(jobTop,3000)}}
async function jobTop(){if(view!=='job')return;const d=await get('/api/job/'+current);refreshCounts();const t=document.getElementById('jobtop');if(!t)return;
const keep=document.getElementById('ans');const typed=keep?keep.value:'';
t.innerHTML=`${d.question?`<div class="card q"><h2>The factory has a question</h2><pre style="font-size:14px">${esc(d.question.question)}</pre>
<label>Your answer (leave empty to let the factory decide)</label><textarea id="ans" style="min-height:80px"></textarea>
<div style="margin-top:10px"><button class="btn" onclick="answer('${d.question.id}')">Send answer</button></div></div>`:''}
<div class="card"><div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap"><h2 style="margin:0">Process</h2>
${d.running?'<span class="tag ok">● running</span>':'<span><span class="tag">not running</span> <button class="btn ghost" onclick="resume()">Resume</button></span>'}</div>
<details style="margin-top:10px"><summary class="muted">factory output</summary><pre>${esc(d.output.join('\\n'))}</pre></details></div>`;
const a=document.getElementById('ans');if(a)a.value=typed}
async function start(){const b={name:val('name'),repo:val('repo'),repo_link:val('link'),problem:val('problem')};
const r=await post('/api/start',b);if(r.ok){go('job',r.name)}else document.getElementById('msg').textContent=r.error}
async function resume(){const r=await post('/api/resume',{name:current});if(!r.ok)alert(r.error);jobTop()}
async function answer(id){const r=await post('/api/answer',{name:current,id,answer:val('ans')});if(!r.ok)alert(r.error);jobTop()}
const val=id=>document.getElementById(id).value;
setInterval(()=>document.getElementById('clock').textContent=new Date().toLocaleString(undefined,{weekday:'long',day:'numeric',month:'long',hour:'2-digit',minute:'2-digit',second:'2-digit'}),1000);
nav();render();
</script></body></html>"""
