#!/usr/bin/env python3
"""
zkt_editor.py - local Flask web UI to correct attendance punches (ATT_LOG) in a
ZKTeco K40 backup.

    python3 zkt_editor.py  backupdata.dat            # unpacks to backupdata_work/ if needed
    python3 zkt_editor.py  some_workdir/             # a folder made by zkt_backup.py unpack
    -> open http://127.0.0.1:5000

Safety:
  * The pristine DB is copied to <workdir>/ZKDB.db.orig the first time you run this.
  * Every add / edit / delete is written to <workdir>/audit.db (outside the packed
    files) and can be reverted from the "History" tab.
  * "Download .dat" repacks the edited DB with zkt_backup.py, ready to restore.
  * Listens on 127.0.0.1 only; changes need a per-run token.
"""
import argparse
import io
import json
import os
import secrets
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta

from flask import Flask, abort, jsonify, render_template_string, request, send_file

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zkt_backup  # noqa: E402

TIME_FMT = "%Y-%m-%dT%H:%M:%S"
DB_REL = os.path.join("files", "mnt", "mtdblock", "data", "ZKDB.db")
DUP_SECONDS = 120
STATUS_NAMES = {0: "Check-in", 1: "Check-out", 2: "Break-out", 3: "Break-in",
                4: "OT-in", 5: "OT-out"}

app = Flask(__name__)
CFG = {}


# ------------------------------------------------------------------ db helpers
def db():
    c = sqlite3.connect(CFG["db"], timeout=10)
    c.row_factory = sqlite3.Row
    return c


def audit_db():
    c = sqlite3.connect(CFG["audit"])
    c.row_factory = sqlite3.Row
    c.execute("""CREATE TABLE IF NOT EXISTS audit (
        n INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, action TEXT, log_id INTEGER,
        before TEXT, after TEXT, reverted INTEGER DEFAULT 0, note TEXT)""")
    return c


def log_audit(action, log_id, before, after, note=""):
    with audit_db() as a:
        a.execute("INSERT INTO audit(ts,action,log_id,before,after,note) VALUES(?,?,?,?,?,?)",
                  (datetime.now().strftime(TIME_FMT), action, log_id,
                   json.dumps(before), json.dumps(after), note))


def row_dict(r):
    return None if r is None else {k: r[k] for k in
        ("ID", "User_PIN", "Verify_Type", "Verify_Time", "Status", "Work_Code_ID",
         "Sensor_NO", "Att_Flag", "CREATE_ID", "MODIFY_TIME", "SEND_FLAG")}


def parse_time(s):
    try:
        return datetime.strptime(s, TIME_FMT)
    except (TypeError, ValueError):
        abort(400, f"bad time {s!r}; expected YYYY-MM-DDTHH:MM:SS")


def need_token():
    if request.headers.get("X-Token") != CFG["token"]:
        abort(403, "bad token - reload the page")


def clean_fields(d, partial=False):
    out = {}
    if "time" in d or not partial:
        out["Verify_Time"] = parse_time(d.get("time")).strftime(TIME_FMT)
    if "status" in d or not partial:
        try:
            out["Status"] = int(d.get("status"))
        except (TypeError, ValueError):
            abort(400, "status must be an integer")
    if "verify_type" in d or not partial:
        try:
            out["Verify_Type"] = int(d.get("verify_type", 1))
        except (TypeError, ValueError):
            abort(400, "verify_type must be an integer")
    return out


# ------------------------------------------------------------------ analysis
def load_rows(pin=None, q=None, dfrom=None, dto=None):
    sql = ("SELECT a.*, u.Name AS Name FROM ATT_LOG a "
           "LEFT JOIN USER_INFO u ON u.User_PIN = a.User_PIN WHERE 1=1")
    args = []
    if pin:
        sql += " AND a.User_PIN = ?"; args.append(pin)
    if q:
        sql += " AND (a.User_PIN LIKE ? OR u.Name LIKE ?)"; args += [f"%{q}%"] * 2
    if dfrom:
        sql += " AND a.Verify_Time >= ?"; args.append(dfrom + "T00:00:00")
    if dto:
        sql += " AND a.Verify_Time <= ?"; args.append(dto + "T23:59:59")
    sql += " ORDER BY a.User_PIN, a.Verify_Time, a.ID"
    with db() as c:
        return [dict(r) for r in c.execute(sql, args)]


def flag_rows(rows):
    """Annotate rows with issue flags.

    dup      - repeat tap within DUP_SECONDS of the previous punch (the extra taps only)
    future   - dated after now (usually a wrong device clock)
    odd_day  - the user's day has an odd number of *distinct* punches (bursts of repeat
               taps count once), i.e. probably a missing in or out
    """
    now = datetime.now().strftime(TIME_FMT)
    prev, distinct = {}, {}
    for r in rows:  # sorted by pin, time
        r["flags"] = []
        if r["Verify_Time"] > now:
            r["flags"].append("future")
        p = prev.get(r["User_PIN"])
        if p and (datetime.strptime(r["Verify_Time"], TIME_FMT) -
                  datetime.strptime(p["Verify_Time"], TIME_FMT)).total_seconds() <= DUP_SECONDS:
            r["flags"].append("dup")
        else:
            key = (r["User_PIN"], r["Verify_Time"][:10])
            distinct[key] = distinct.get(key, 0) + 1
        prev[r["User_PIN"]] = r
    for r in rows:
        if distinct.get((r["User_PIN"], r["Verify_Time"][:10]), 0) % 2:
            r["flags"].append("odd_day")
    return rows


# ------------------------------------------------------------------ API
@app.get("/api/users")
def api_users():
    with db() as c:
        rows = c.execute(
            "SELECT u.User_PIN pin, u.Name name, COUNT(a.ID) n FROM USER_INFO u "
            "LEFT JOIN ATT_LOG a ON a.User_PIN=u.User_PIN GROUP BY u.User_PIN ORDER BY u.Name").fetchall()
        orphans = c.execute(
            "SELECT User_PIN pin, '(not in USER_INFO)' name, COUNT(*) n FROM ATT_LOG "
            "WHERE User_PIN NOT IN (SELECT User_PIN FROM USER_INFO) GROUP BY User_PIN").fetchall()
    return jsonify([dict(r) for r in rows] + [dict(r) for r in orphans])


@app.get("/api/logs")
def api_logs():
    a = request.args
    rows = flag_rows(load_rows(a.get("pin"), a.get("q"), a.get("from"), a.get("to")))
    if a.get("status", "") != "":
        rows = [r for r in rows if r["Status"] == int(a["status"])]
    if a.get("issue"):
        rows = [r for r in rows if (a["issue"] == "any" and r["flags"]) or a["issue"] in r["flags"]]
    rows.sort(key=lambda r: (r["Verify_Time"], r["ID"]), reverse=True)
    per = min(int(a.get("per", 100)), 500)
    page = max(int(a.get("page", 1)), 1)
    return jsonify({"total": len(rows), "page": page, "per": per,
                    "rows": rows[(page - 1) * per: page * per]})


@app.get("/api/daily")
def api_daily():
    a = request.args
    if not a.get("pin"):
        abort(400, "pick an employee")
    rows = flag_rows(load_rows(a["pin"], None, a.get("from"), a.get("to")))
    days = {}
    for r in rows:
        days.setdefault(r["Verify_Time"][:10], []).append(r)
    out = []
    for day, rs in sorted(days.items(), reverse=True):
        t = [datetime.strptime(r["Verify_Time"], TIME_FMT) for r in rs]
        out.append({"date": day, "count": len(rs),
                    "first": rs[0]["Verify_Time"][11:], "last": rs[-1]["Verify_Time"][11:],
                    "hours": round((max(t) - min(t)).total_seconds() / 3600, 2),
                    "punches": [{"ID": r["ID"], "t": r["Verify_Time"][11:], "s": r["Status"],
                                 "flags": r["flags"]} for r in rs]})
    return jsonify(out)


@app.post("/api/logs")
def api_add():
    need_token()
    d = request.get_json(force=True)
    pin = str(d.get("pin", "")).strip()
    if not pin:
        abort(400, "pin required")
    f = clean_fields(d)
    with db() as c:
        cur = c.execute(
            "INSERT INTO ATT_LOG(User_PIN,Verify_Type,Verify_Time,Status,Work_Code_ID,SEND_FLAG) "
            "VALUES(?,?,?,?,0,0)", (pin, f["Verify_Type"], f["Verify_Time"], f["Status"]))
        new = row_dict(c.execute("SELECT * FROM ATT_LOG WHERE ID=?", (cur.lastrowid,)).fetchone())
    log_audit("add", new["ID"], None, new, d.get("note", ""))
    return jsonify(new)


@app.put("/api/logs/<int:lid>")
def api_edit(lid):
    need_token()
    d = request.get_json(force=True)
    f = clean_fields(d, partial=True)
    if not f:
        abort(400, "nothing to change")
    with db() as c:
        before = row_dict(c.execute("SELECT * FROM ATT_LOG WHERE ID=?", (lid,)).fetchone())
        if not before:
            abort(404)
        sets = ", ".join(f"{k}=?" for k in f)
        c.execute(f"UPDATE ATT_LOG SET {sets} WHERE ID=?", [*f.values(), lid])
        after = row_dict(c.execute("SELECT * FROM ATT_LOG WHERE ID=?", (lid,)).fetchone())
    log_audit("edit", lid, before, after, d.get("note", ""))
    return jsonify(after)


@app.delete("/api/logs/<int:lid>")
def api_delete(lid):
    need_token()
    with db() as c:
        before = row_dict(c.execute("SELECT * FROM ATT_LOG WHERE ID=?", (lid,)).fetchone())
        if not before:
            abort(404)
        c.execute("DELETE FROM ATT_LOG WHERE ID=?", (lid,))
    log_audit("delete", lid, before, None, (request.get_json(silent=True) or {}).get("note", ""))
    return jsonify({"deleted": lid})


@app.get("/api/audit")
def api_audit():
    with audit_db() as a:
        return jsonify([{**dict(r), "before": json.loads(r["before"]),
                         "after": json.loads(r["after"])}
                        for r in a.execute("SELECT * FROM audit ORDER BY n DESC LIMIT 500")])


@app.post("/api/audit/<int:n>/revert")
def api_revert(n):
    need_token()
    cols = ("ID", "User_PIN", "Verify_Type", "Verify_Time", "Status", "Work_Code_ID",
            "Sensor_NO", "Att_Flag", "CREATE_ID", "MODIFY_TIME", "SEND_FLAG")
    with audit_db() as a:
        e = a.execute("SELECT * FROM audit WHERE n=?", (n,)).fetchone()
        if not e:
            abort(404)
        if e["reverted"]:
            abort(409, "already reverted")
        before, after = json.loads(e["before"]), json.loads(e["after"])
    with db() as c:
        if e["action"] == "add":
            c.execute("DELETE FROM ATT_LOG WHERE ID=?", (e["log_id"],))
        elif e["action"] == "delete":
            if c.execute("SELECT 1 FROM ATT_LOG WHERE ID=?", (e["log_id"],)).fetchone():
                abort(409, "a row with this ID exists again")
            c.execute(f"INSERT INTO ATT_LOG({','.join(cols)}) VALUES({','.join('?'*len(cols))})",
                      [before[k] for k in cols])
        else:
            if not c.execute("SELECT 1 FROM ATT_LOG WHERE ID=?", (e["log_id"],)).fetchone():
                abort(409, "row no longer exists")
            sets = ",".join(f"{k}=?" for k in cols if k != "ID")
            c.execute(f"UPDATE ATT_LOG SET {sets} WHERE ID=?",
                      [before[k] for k in cols if k != "ID"] + [e["log_id"]])
    with audit_db() as a:
        a.execute("UPDATE audit SET reverted=1 WHERE n=?", (n,))
    log_audit("revert", e["log_id"], after, before, f"reverts #{n}")
    return jsonify({"reverted": n})


@app.get("/export.dat")
def export_dat():
    with db() as c:
        res = c.execute("PRAGMA quick_check").fetchone()[0]
    if res != "ok":
        abort(500, f"database failed integrity check: {res}")
    blob, _ = zkt_backup.build_container(CFG["workdir"], keep_timestamp=False)
    return send_file(io.BytesIO(blob), as_attachment=True, download_name="backupdata.dat",
                     mimetype="application/octet-stream")


@app.get("/")
def index():
    return render_template_string(PAGE, token=CFG["token"], statuses=STATUS_NAMES,
                                  now=datetime.now().strftime(TIME_FMT))


# ------------------------------------------------------------------ UI
PAGE = r"""<!doctype html><html><head><meta charset="utf-8">
<title>ZK attendance editor</title><meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#f6f7f9;--fg:#1d2430;--mut:#6b7686;--card:#fff;--bd:#d9dee6;--acc:#2456d6;--bad:#c62828;--warn:#b26a00}
@media(prefers-color-scheme:dark){:root{--bg:#14171c;--fg:#e6e9ee;--mut:#8b95a5;--card:#1d222a;--bd:#2f3743;--acc:#6f9bff;--bad:#ff6b6b;--warn:#ffb347}}
*{box-sizing:border-box}body{margin:0;font:14px system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;gap:16px;align-items:center;padding:12px 20px;background:var(--card);border-bottom:1px solid var(--bd);flex-wrap:wrap}
h1{font-size:16px;margin:0;margin-right:auto}main{padding:16px 20px;max-width:1200px;margin:auto}
nav button{background:none;border:0;padding:6px 10px;color:var(--mut);cursor:pointer;font:inherit;border-bottom:2px solid transparent}
nav button.on{color:var(--fg);border-color:var(--acc)}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px;align-items:end}
label{display:flex;flex-direction:column;font-size:12px;color:var(--mut);gap:3px}
input,select,button,textarea{font:inherit;color:var(--fg);background:var(--card);border:1px solid var(--bd);border-radius:6px;padding:6px 8px}
button{cursor:pointer}button.pri{background:var(--acc);border-color:var(--acc);color:#fff}button.bad{color:var(--bad)}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--bd);border-radius:8px}
th,td{padding:6px 10px;text-align:left;border-bottom:1px solid var(--bd)}th{font-size:12px;color:var(--mut)}
td.act{text-align:right;white-space:nowrap}
.tag{font-size:11px;padding:1px 6px;border-radius:9px;border:1px solid var(--warn);color:var(--warn);margin-right:3px}
.tag.future{border-color:var(--bad);color:var(--bad)}
dialog{border:1px solid var(--bd);border-radius:10px;background:var(--card);color:var(--fg);min-width:320px}
dialog form{display:flex;flex-direction:column;gap:10px}
#msg{position:fixed;bottom:16px;left:50%;transform:translateX(-50%);background:var(--fg);color:var(--bg);padding:8px 14px;border-radius:8px;display:none}
.pg{display:flex;gap:8px;align-items:center;margin-top:10px;color:var(--mut)}
.day{background:var(--card);border:1px solid var(--bd);border-radius:8px;padding:8px 12px;margin-bottom:8px}
.day b{margin-right:12px}.chip{display:inline-block;margin:2px 4px 2px 0;padding:2px 8px;border:1px solid var(--bd);border-radius:12px;cursor:pointer}
.chip.out{background:rgba(36,86,214,.1)}.mut{color:var(--mut)}
</style></head><body>
<header><h1>ZK attendance editor</h1>
<nav><button data-t="logs" class="on">Punches</button><button data-t="daily">Daily view</button><button data-t="hist">History</button></nav>
<a href="/export.dat"><button class="pri">Download repacked .dat</button></a></header>
<main>
<section id="logs">
 <div class="bar">
  <label>Employee <select id="fpin"><option value="">All</option></select></label>
  <label>Search <input id="fq" placeholder="name or PIN"></label>
  <label>From <input type="date" id="ffrom"></label><label>To <input type="date" id="fto"></label>
  <label>Type <select id="fstatus"><option value="">Any</option>
   {% for k,v in statuses.items() %}<option value="{{k}}">{{v}}</option>{% endfor %}</select></label>
  <label>Problems <select id="fissue"><option value="">All punches</option><option value="any">Any problem</option>
   <option value="future">Future-dated</option><option value="dup">Repeat taps (&le;2 min)</option>
   <option value="odd_day">Odd punches in a day</option></select></label>
  <button class="pri" id="go">Search</button><button id="add">+ Add punch</button>
 </div>
 <table><thead><tr><th>ID</th><th>Employee</th><th>Date / time</th><th>Type</th><th>Flags</th><th></th></tr></thead><tbody id="rows"></tbody></table>
 <div class="pg"><button id="prev">&larr;</button><span id="pginfo"></span><button id="next">&rarr;</button></div>
</section>
<section id="daily" hidden>
 <div class="bar"><label>Employee <select id="dpin"></select></label>
  <label>From <input type="date" id="dfrom"></label><label>To <input type="date" id="dto"></label>
  <button class="pri" id="dgo">Show</button></div>
 <div id="days"></div>
</section>
<section id="hist" hidden><table><thead><tr><th>#</th><th>When</th><th>Action</th><th>Punch</th><th>Change</th><th></th></tr></thead><tbody id="aud"></tbody></table></section>
</main>
<dialog id="dlg"><form method="dialog" id="frm">
 <h3 id="dtitle" style="margin:0"></h3>
 <label>Employee PIN <input id="e_pin" required></label>
 <label>Date / time <input type="datetime-local" step="1" id="e_time" required></label>
 <label>Type <select id="e_status">{% for k,v in statuses.items() %}<option value="{{k}}">{{v}}</option>{% endfor %}</select></label>
 <label>Note (kept in history) <input id="e_note" placeholder="why this change?"></label>
 <div style="display:flex;gap:8px;justify-content:flex-end"><button value="cancel" formnovalidate>Cancel</button><button class="pri" id="save" value="ok">Save</button></div>
</form></dialog><div id="msg"></div>
<script>
const TAGN={future:"future",dup:"repeat tap",odd_day:"odd day"};
const TOKEN="{{token}}", ST={{statuses|tojson}};
const $=s=>document.querySelector(s), esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
let page=1,total=0,per=100,editing=null,users=[];
function toast(t){const m=$("#msg");m.textContent=t;m.style.display="block";setTimeout(()=>m.style.display="none",3500)}
async function api(url,opt={}){opt.headers={"Content-Type":"application/json","X-Token":TOKEN,...(opt.headers||{})};
 const r=await fetch(url,opt);if(!r.ok){const t=await r.text();const m=t.match(/<p>(.*?)<\/p>/s);throw new Error(m?m[1]:t)}return r.json()}
document.querySelectorAll("nav button").forEach(b=>b.onclick=()=>{document.querySelectorAll("nav button").forEach(x=>x.classList.toggle("on",x==b));
 ["logs","daily","hist"].forEach(s=>$("#"+s).hidden=s!=b.dataset.t);if(b.dataset.t=="hist")loadAudit()});
const nm=pin=>(users.find(u=>u.pin==pin)||{}).name||"";
function tags(f){return f.map(x=>`<span class="tag ${x}">${TAGN[x]}</span>`).join("")}
async function load(){
 const p=new URLSearchParams({pin:$("#fpin").value,q:$("#fq").value,from:$("#ffrom").value,to:$("#fto").value,
  status:$("#fstatus").value,issue:$("#fissue").value,page,per});
 try{const d=await api("/api/logs?"+p);total=d.total;
 $("#rows").innerHTML=d.rows.map(r=>`<tr><td class="mut">${r.ID}</td><td>${esc(r.Name||"?")} <span class="mut">${esc(r.User_PIN)}</span></td>
  <td>${r.Verify_Time.replace("T"," ")}</td><td>${ST[r.Status]||r.Status}</td><td>${tags(r.flags)}</td>
  <td class="act"><button onclick='edit(${JSON.stringify(r)})'>Edit</button> <button class="bad" onclick="del(${r.ID})">Delete</button></td></tr>`).join("")||`<tr><td colspan=6 class="mut">No punches match.</td></tr>`;
 $("#pginfo").textContent=`${total} punches - page ${page}/${Math.max(1,Math.ceil(total/per))}`}catch(e){toast(e.message)}}
async function init(){users=await api("/api/users");
 for(const s of ["#fpin","#dpin"]){const sel=$(s);users.forEach(u=>sel.add(new Option(`${u.name} (${u.pin}) - ${u.n}`,u.pin)))}
 load()}
$("#go").onclick=()=>{page=1;load()};$("#prev").onclick=()=>{if(page>1){page--;load()}};
$("#next").onclick=()=>{if(page*per<total){page++;load()}};
function dlg(title,r){$("#dtitle").textContent=title;$("#e_pin").value=r.pin;$("#e_pin").readOnly=r.ro;
 $("#e_time").value=r.time;$("#e_status").value=r.status;$("#e_note").value="";$("#dlg").showModal()}
window.edit=r=>{editing=r.ID;dlg(`Edit punch #${r.ID}`,{pin:r.User_PIN,time:r.Verify_Time,status:r.Status,ro:true})};
$("#add").onclick=()=>{editing=null;dlg("Add punch",{pin:$("#fpin").value,time:"{{now}}",status:0,ro:false})};
$("#frm").onsubmit=async e=>{if(e.submitter.value!="ok")return;
 const body={pin:$("#e_pin").value,time:$("#e_time").value.length==16?$("#e_time").value+":00":$("#e_time").value,
  status:$("#e_status").value,note:$("#e_note").value};
 try{await api(editing?`/api/logs/${editing}`:"/api/logs",{method:editing?"PUT":"POST",body:JSON.stringify(body)});
  toast("Saved");load();$("#dpin").value&&$("#days").innerHTML&&dgo()}catch(x){toast(x.message)}};
window.del=async id=>{const note=prompt(`Delete punch #${id}? Optional note:`,"");if(note===null)return;
 try{await api(`/api/logs/${id}`,{method:"DELETE",body:JSON.stringify({note})});toast("Deleted (see History to undo)");load()}catch(x){toast(x.message)}};
async function dgo(){try{const d=await api("/api/daily?"+new URLSearchParams({pin:$("#dpin").value,from:$("#dfrom").value,to:$("#dto").value}));
 $("#days").innerHTML=d.map(x=>`<div class="day"><b>${x.date}</b><span class="mut">${x.count} punches &middot; first ${x.first} &middot; last ${x.last} &middot; span ${x.hours} h</span><br>
  ${x.punches.map(p=>`<span class="chip ${p.s==1||p.s==5?"out":""}" onclick='openId(${p.ID})' title="${ST[p.s]||p.s}">${p.t} ${ST[p.s]||p.s} ${tags(p.flags)}</span>`).join("")}</div>`).join("")||"<p class=mut>No punches.</p>"}catch(e){toast(e.message)}}
$("#dgo").onclick=dgo;
window.openId=async id=>{const d=await api(`/api/logs?pin=${$("#dpin").value}&per=500&from=${$("#dfrom").value}&to=${$("#dto").value}`);const r=d.rows.find(x=>x.ID==id);if(r)edit(r)};
async function loadAudit(){const d=await api("/api/audit");
 $("#aud").innerHTML=d.map(a=>{const b=a.before,f=a.after,x=b||f;
  const ch=a.action=="edit"||a.action=="revert"?`${b.Verify_Time.replace("T"," ")} / ${ST[b.Status]} &rarr; ${f.Verify_Time.replace("T"," ")} / ${ST[f.Status]}`:`${x.Verify_Time.replace("T"," ")} / ${ST[x.Status]}`;
  return `<tr><td>${a.n}</td><td>${a.ts.replace("T"," ")}</td><td>${a.action}${a.reverted?" (reverted)":""}</td><td>#${a.log_id} ${esc(nm(x.User_PIN))} ${esc(x.User_PIN)}</td><td>${ch}<div class=mut>${esc(a.note)}</div></td>
  <td>${a.reverted||a.action=="revert"?"":`<button onclick="rev(${a.n})">Undo</button>`}</td></tr>`}).join("")||`<tr><td colspan=6 class=mut>No changes yet.</td></tr>`}
window.rev=async n=>{try{await api(`/api/audit/${n}/revert`,{method:"POST"});toast("Reverted");loadAudit();load()}catch(e){toast(e.message)}};
init();
</script></body></html>"""


# ------------------------------------------------------------------ main
def prepare_workdir(path):
    if os.path.isfile(path):
        work = os.path.splitext(path)[0] + "_work"
        if not os.path.isdir(work):
            zkt_backup.cmd_unpack(argparse.Namespace(backup=path, outdir=work, force=True))
        path = work
    if not os.path.isfile(os.path.join(path, DB_REL)):
        raise SystemExit(f"no database at {os.path.join(path, DB_REL)} - give a .dat or an unpacked folder")
    return os.path.abspath(path)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", help="backupdata.dat or a folder created by zkt_backup.py unpack")
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    work = prepare_workdir(a.source)
    CFG.update(workdir=work, db=os.path.join(work, DB_REL), audit=os.path.join(work, "audit.db"),
               token=secrets.token_hex(16))
    orig = os.path.join(work, "ZKDB.db.orig")
    if not os.path.exists(orig):
        shutil.copy2(CFG["db"], orig)
        print(f"saved pristine copy: {orig}")
    print(f"editing {CFG['db']}\nopen http://{a.host}:{a.port}")
    app.run(host=a.host, port=a.port, debug=False)


if __name__ == "__main__":
    main()
