#!/usr/bin/env python

"""
This script interacts with the Intersight API to collect and download System Event Logs (SEL)
from servers managed by Intersight or operating in standalone mode.
It is an evolution of get_intersight_server_sel.py: same logic, with a CLI, an archive of
every collection (JSON db) and a small web GUI to browse servers and read their SEL.

Key functionalities:
- Retrieve a list of servers.
- Fetch server settings.
- Trigger SEL collection for the servers.
- Download the generated SEL files (archived with a timestamp).
- View, compare and download the SEL from a web GUI.

Credentials can be given on the command line (-i, -a, -k) or through a `.env` file:
- INTERSIGHT_URL: The base URL for the Intersight API (e.g. eu-central-1.intersight.com).
- KEY_ID: The API key ID.
- PRIVATE_KEY: The path to the private key file.
- HTTPS_PROXY (optional): The proxy to reach Intersight, same as --proxy.

CLI examples:
  python get_intersight_server_sel.py list -i eu-central-1.intersight.com -a "<keyid>" -k ./SecretKey.txt
  python get_intersight_server_sel.py sel fetch -i eu-central-1.intersight.com -a "<keyid>" -k ./SecretKey.txt -n SERVER1 -v -o ./sel.txt
  python get_intersight_server_sel.py sel fetch -m <server MOID>        (credentials from .env)
  python get_intersight_server_sel.py sel fetch --all -d ./SEL_logs
  python get_intersight_server_sel.py gui -p 5000
  python get_intersight_server_sel.py gui --host 0.0.0.0 -p 5000    (reachable from the network)
"""

import argparse
import io
import json
import os
import re
import sys
import time
import zipfile

import requests
import urllib3
import intersight

from dotenv import load_dotenv
from intersight_auth import IntersightAuth
from intersight import signing
from intersight.configuration import JSON_SCHEMA_VALIDATION_KEYWORDS
from intersight.api import equipment_api
from intersight.api import compute_api
from intersight.api import server_api
from intersight.model.compute_server_setting import ComputeServerSetting

DB_FILE = "sel_db.json"
OUT_DIR = "SEL_logs"
POLL_TIMEOUT = 180
POLL_INTERVAL = 5
REQUEST_TIMEOUT = 60

# Intersight credentials, filled from the .env file or from the command line
load_dotenv()
INTERSIGHT_URL = os.getenv("INTERSIGHT_URL")
KEY_ID = os.getenv("KEY_ID")
PRIVATE_KEY = os.getenv("PRIVATE_KEY")
VERBOSE = False
apiClient = None

urllib3.disable_warnings()


def log(msg):
    if VERBOSE:
        print(msg, file=sys.stderr)


def setup_client():
    # Setup intersight metadata
    global apiClient
    if not (INTERSIGHT_URL and KEY_ID and PRIVATE_KEY):
        raise SystemExit("Missing credentials: use -i/-a/-k or set INTERSIGHT_URL, KEY_ID and PRIVATE_KEY in .env")
    with open(PRIVATE_KEY) as f:
        is_rsa = "BEGIN RSA PRIVATE KEY" in f.read()
    conf = intersight.Configuration(
        host=f"https://{INTERSIGHT_URL}",
        signing_info=intersight.signing.HttpSigningConfiguration(
            key_id=KEY_ID,
            private_key_path=PRIVATE_KEY,
            signing_scheme=signing.SCHEME_HS2019,
            signing_algorithm=signing.ALGORITHM_RSASSA_PKCS1v15 if is_rsa
            else signing.ALGORITHM_ECDSA_MODE_FIPS_186_3,
            signed_headers=[
                signing.HEADER_REQUEST_TARGET,
                signing.HEADER_DATE,
                signing.HEADER_HOST,
                signing.HEADER_DIGEST,
            ],
        ),
    )
    conf.disabled_client_side_validations = ",".join(JSON_SCHEMA_VALIDATION_KEYWORDS)
    conf.verify_ssl = False
    # The SDK does not read the proxy environment variables by itself
    conf.proxy = os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")
    if conf.proxy:
        log(f"Using proxy {conf.proxy}")
    conf.access_token = None
    apiClient = intersight.ApiClient(conf)


# ---------------------------------------------------------------- Intersight API
def get_server_list():
    # Get all servers (UCSM managed servers do not support SEL collection through this API)
    api_instance = compute_api.ComputeApi(apiClient)
    profiles = get_profile_names()
    servers_list_from_api = api_instance.get_compute_physical_summary_list(
        select="Name,Moid,Serial,Model,ManagementMode,UserLabel", top=1000,
        _request_timeout=REQUEST_TIMEOUT,
    ).results
    servers = []
    for server in servers_list_from_api:
        if server.management_mode in ["UCSM"]:
            continue
        servers.append({
            "moid": server.moid,
            "name": getattr(server, "name", None),
            "serial": getattr(server, "serial", None),
            "model": getattr(server, "model", None),
            "label": getattr(server, "user_label", None) or "",
            "profile": profiles.get(server.moid, ""),
        })
    return servers


def get_profile_names():
    # Map server MOID -> name of the server profile associated with it (empty if not allowed)
    api_instance = server_api.ServerApi(apiClient)
    try:
        results = api_instance.get_server_profile_list(select="Name,AssociatedServer", top=1000,
                                                    _request_timeout=REQUEST_TIMEOUT).results
        return {p.associated_server.moid: p.name for p in results
                if getattr(p, "associated_server", None) and p.associated_server.moid}
    except Exception as e:
        log(f"Impossible to get server profiles: {e}")
        return {}


def find_server(name=None, moid=None):
    for server in get_server_list():
        if (moid and server["moid"] == moid) or (name and server["name"] == name):
            return server
    raise SystemExit(f"Server not found ({name or moid})")


def get_server_settings(server):
    # Get server setting
    api_instance = compute_api.ComputeApi(apiClient)
    server_moid = server["moid"]
    filter = f"Parent.Moid eq '{server_moid}'"
    setting_results = api_instance.get_compute_server_setting_list(filter=filter, _request_timeout=REQUEST_TIMEOUT).results
    if not setting_results:
        raise RuntimeError(f"No server settings for {server_moid}")
    server["setting_moid"] = setting_results[0].moid


def set_collect_sel(server):
    # Set SEL collection
    api_instance = compute_api.ComputeApi(apiClient)
    setting_moid = server["setting_moid"]
    server_setting = ComputeServerSetting(moid=setting_moid)
    server_setting.collect_sel = "Collect"
    api_instance.update_compute_server_setting(moid=setting_moid, compute_server_setting=server_setting,
                                           _request_timeout=REQUEST_TIMEOUT)


def get_endpoint_logs(server):
    # Get endpoint logs, return True when the SEL is ready to be downloaded
    api_instance = equipment_api.EquipmentApi(apiClient)
    filter = f"Server.Moid eq '{server['moid']}'"
    endpoint_results = api_instance.get_equipment_end_point_log_list(filter=filter, _request_timeout=REQUEST_TIMEOUT).results
    if not endpoint_results:
        return False
    endpoint = endpoint_results[0]
    log(f"EndPointLog {endpoint.file_name} status={getattr(endpoint, 'status', None)}")
    server["endpoint_moid"] = endpoint.moid
    server["endpoint_filename"] = endpoint.file_name
    return getattr(endpoint, "status", None) in ("Ready", "Success", "Completed")


def download_sel(server):
    # We can't use the SDK here as the answer is not what the SDK expects, so use the REST API library
    auth = IntersightAuth(secret_key_filename=PRIVATE_KEY, api_key_id=KEY_ID)
    request_url = f"https://download.{INTERSIGHT_URL}/api/v1/equipment/LogDownloads/{server['endpoint_moid']}"
    response = requests.get(url=request_url, auth=auth, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return response.content


def collect_sel(server):
    # Trigger the collection, wait for the SEL to be generated and download it
    get_server_settings(server)
    set_collect_sel(server)
    start = time.time()
    while time.time() - start < POLL_TIMEOUT:
        time.sleep(POLL_INTERVAL)
        if get_endpoint_logs(server):
            return server["endpoint_filename"], download_sel(server)
    raise TimeoutError(f"SEL not ready after {POLL_TIMEOUT}s for {server['moid']}")


# ---------------------------------------------------------------- Storage (JSON db)
def to_text(content):
    """Return SEL as text (unzip if the log is delivered as an archive)."""
    if content[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            return "\n".join(z.read(n).decode("utf-8", "replace") for n in z.namelist())
    return content.decode("utf-8", "replace")


def safe(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", name or "unknown")


def load_db():
    if os.path.exists(DB_FILE):
        with open(DB_FILE) as f:
            return json.load(f)
    return {}


def sel_count(path):
    """Read the count from the first line of a SEL file ('Number of SELs:1172')."""
    try:
        with open(path) as f:
            m = re.search(r"(\d+)", f.readline())
        return int(m.group(1)) if m else None
    except (OSError, TypeError):
        return None


def save_db(db):
    with open(DB_FILE, "w") as f:
        json.dump(db, f, indent=2)


def history_of(entry):
    """All archived SELs of a server, newest first (handles entries saved before archiving existed)."""
    hist = entry.get("history")
    if hist is None and entry.get("file"):
        hist = [{"file": entry["file"], "collected": entry.get("collected")}]
    return sorted(hist or [], key=lambda h: h["collected"] or "", reverse=True)


def fetch_and_store(server, out_dir=OUT_DIR, out_file=None):
    """Collect SEL for one server dict, archive it with a timestamp and record it in the JSON db."""
    filename, content = collect_sel(server)
    text = to_text(content)
    os.makedirs(out_dir, exist_ok=True)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    stamp = now.replace("-", "").replace(":", "").replace(" ", "_")
    path = out_file or os.path.join(out_dir, f"SEL_{safe(server.get('name'))}_{server['moid']}_{stamp}.txt")
    with open(path, "w") as f:
        f.write(text)
    db = load_db()
    hist = history_of(db.get(server["moid"], {}))
    hist.append({"file": os.path.abspath(path), "collected": now})
    db[server["moid"]] = {"name": server.get("name"), "serial": server.get("serial"),
                          "file": os.path.abspath(path), "source": filename,
                          "collected": now, "history": hist}
    save_db(db)
    return path, text


# ---------------------------------------------------------------- CLI
def cmd_list(args):
    for s in get_server_list():
        print(f"{s['moid']}  {(s['name'] or ''):30} {(s['serial'] or ''):12} {s['model'] or ''}")


def cmd_sel_fetch(args):
    print("Warning: This script will only fetch SEL files for servers managed by Intersight or in standalone mode.")
    if args.all:
        servers = get_server_list()
    elif args.name or args.moid:
        servers = [find_server(args.name, args.moid)]
    else:
        raise SystemExit("Specify --name, --moid or --all")
    for s in servers:
        try:
            path, text = fetch_and_store(s, args.dir, args.output if len(servers) == 1 else None)
            print(f"[OK] {s['name']} ({s['moid']}) -> {path}")
            if args.verbose and len(servers) == 1:
                print(text)
        except Exception as e:
            print(f"[ERROR] {s['name']} ({s['moid']}): {e}", file=sys.stderr)


# ---------------------------------------------------------------- GUI
PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Servers - SEL</title>
<style>
:root{--bg:#0d1117;--panel:#222831;--line:#3a414b;--txt:#f1f3f5;--mut:#9aa4b0;--blue:#5b9cf6}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font-family:Inter,Helvetica,Arial,sans-serif}
h1{margin:0;padding:14px 20px 14px;font-size:26px}
.panel{background:var(--panel);margin:0 20px;border-radius:14px 14px 0 0;padding:14px 24px 20px;height:calc(100vh - 62px);display:flex;flex-direction:column}
.tbl{flex:1;min-height:150px;overflow:auto}
.modal{display:none;position:fixed;inset:0;background:rgba(0,0,0,.65);z-index:10;align-items:center;justify-content:center}
.modal.open{display:flex}
.box{background:var(--panel);border:1px solid var(--line);border-radius:12px;width:90vw;height:85vh;padding:16px 20px;display:flex;flex-direction:column}
.box .hd{display:flex;align-items:center;gap:16px}
th{position:sticky;top:0;background:var(--panel)}
.tab{display:inline-block;padding:8px 14px;border-bottom:3px solid var(--blue);font-size:17px;margin-bottom:14px}
.bar{display:flex;align-items:center;gap:20px;margin-bottom:14px}
input.search{background:transparent;border:2px solid var(--line);border-radius:8px;color:var(--txt);padding:10px 14px;width:300px;font-size:15px}
.filters{color:var(--blue);font-weight:600}.mut{color:var(--mut)}
button{background:var(--blue);color:#0d1117;border:0;border-radius:6px;padding:7px 14px;font-weight:600;cursor:pointer}
button.sec{background:transparent;color:var(--blue);border:1px solid var(--blue)}
button:disabled{opacity:.4;cursor:default}
table{width:100%;border-collapse:collapse}
th{text-align:left;padding:12px 10px;border-bottom:2px solid var(--line);cursor:pointer;white-space:nowrap;user-select:none}
td{padding:7px 10px;border-bottom:1px solid var(--line)}
a{color:var(--blue);text-decoration:none}.cut{max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.name{font-weight:700}
input[type=checkbox]{width:18px;height:18px;accent-color:var(--blue)}
.pill{display:inline-block;border-radius:14px;padding:3px 12px;font-weight:600;font-size:14px}
.Critical{background:#6b2a2f;color:#ff6b78}.Warning{background:#5e4a1a;color:#f5c542}.Healthy{background:#2c4a24;color:#8be07a}
.chips{display:flex;gap:22px;flex-wrap:wrap;margin:10px 0}details{margin-bottom:6px;font-size:14px}summary{cursor:pointer;color:var(--blue)}details div{padding:2px 0 2px 14px}
.c-i{color:#6b7480}.c-t{color:#6cb6ff}.c-s{color:#c297ff}.c-e{color:#f0a35e}.c-m{color:#e6edf3}.c-st{color:#8b949e}
.sev-crit{color:#ff6b78;font-weight:600}.sev-warn{color:#f5c542}.sev-ok{color:#8be07a}.hdr{color:#8b949e;font-style:italic}
.on{color:#6cc04a}.off{color:#ff6b78}.pw{font-size:18px;margin-right:12px}
pre{background:#161b22;border:1px solid var(--line);border-radius:8px;padding:12px;flex:1;overflow:auto;margin:6px 0 0}h3{margin:0;font-size:16px}select{background:var(--bg);color:var(--txt);border:1px solid var(--line);border-radius:6px;padding:6px}
</style></head><body>
<h1>Intersight SEL Bridge</h1>
<div class="panel">
 <div class="tab">All Servers</div>
 <div class="bar">
  <input class="search" id="q" placeholder="Search" oninput="render()">
  <span class="mut" id="count"></span>
  <span style="flex:1"></span><span class="mut" id="status"></span>
  <button id="bulk" onclick="bulk()" disabled>Collect SEL (<span id="n">0</span>)</button>
 </div>
 <div class="tbl"><table><thead><tr>
  <th><input type="checkbox" id="all" onclick="toggleAll(this.checked)"></th>
  <th onclick="sortBy('name')">Name &#8597;</th><th onclick="sortBy('profile')">Server Profile &#8597;</th><th onclick="sortBy('label')">User Label &#8597;</th>
  <th onclick="sortBy('model')">Model &#8597;</th>
  <th onclick="sortBy('serial')">Serial &#8597;</th><th onclick="sortBy('moid')">MOID &#8597;</th><th onclick="sortBy('sel_count')">SELs &#8597;</th><th onclick="sortBy('collected')">Last SEL &#8597;</th><th>Actions</th>
 </tr></thead><tbody id="rows"></tbody></table></div>
 <div class="modal" id="modal" onclick="if(event.target==this)closeView()"><div class="box">
  <div class="hd"><h3 id="title"></h3><select id="ver"></select><span style="flex:1"></span><a id="dl">Download</a><button class="sec" onclick="closeView()">Close</button></div>
  <div id="sum"></div>
  <pre id="log"></pre></div></div>
</div>
<script>
let servers=[],sel=new Set(),key='name',dir=1;
const $=id=>document.getElementById(id);
async function load(){const r=await fetch('/api/servers');const j=await r.json();
 if(!r.ok){$('status').textContent='Error: '+j.error;return}servers=j;render()}
function sortBy(k){dir=(k==key)?-dir:1;key=k;render()}
function render(){const q=$('q').value.toLowerCase();
 let l=servers.filter(s=>JSON.stringify(s).toLowerCase().includes(q));
 l.sort((a,b)=>String(a[key]||'').localeCompare(String(b[key]??''),undefined,{numeric:true})*dir);
 $('count').textContent=l.length+' results';
 $('rows').innerHTML=l.map(s=>`<tr><td><input type="checkbox" ${sel.has(s.moid)?'checked':''} onclick="pick('${s.moid}',this.checked)"></td>
 <td><a class="name">${s.name||''}</a></td>
 <td class="cut" title="${s.profile||''}">${s.profile||'-'}</td><td class="cut" title="${s.label||''}">${s.label||'-'}</td><td>${s.model||''}</td>
 <td>${s.serial||''}</td><td class="mut">${s.moid}</td><td>${s.sel_count??'-'}</td><td class="mut">${s.collected||'-'}</td>
 <td><button class="sec" onclick="collect('${s.moid}')">Collect</button>
 ${s.collected?` <button class="sec" onclick="view('${s.moid}')">View</button> <a href="/api/sel/${s.moid}?download=1">Download</a>`:''}</td></tr>`).join('');
 $('n').textContent=sel.size;$('bulk').disabled=!sel.size}
function pick(m,c){c?sel.add(m):sel.delete(m);$('n').textContent=sel.size;$('bulk').disabled=!sel.size}
function toggleAll(c){servers.forEach(s=>c?sel.add(s.moid):sel.delete(s.moid));render()}
async function collect(m){$('status').textContent='Collecting...';
 const r=await fetch('/api/sel/'+m,{method:'POST'});const j=await r.json();
 $('status').textContent=r.ok?'Done':'Error: '+j.error;await load();if(r.ok)view(m)}
async function bulk(){const ids=[...sel];
 for(let i=0;i<ids.length;i++){$('status').textContent=`Collecting ${i+1}/${ids.length}...`;
  await fetch('/api/sel/'+ids[i],{method:'POST'})}
 $('status').textContent='Bulk done';await load()}
async function view(m,v){const q=v?'version='+encodeURIComponent(v):'';
 const r=await fetch('/api/sel/'+m+'?'+q);const s=servers.find(x=>x.moid==m);
 $('title').textContent='SEL - '+(s?s.name:m);$('dl').href='/api/sel/'+m+'?download=1&'+q;
 const h=await (await fetch('/api/sel/'+m+'/history')).json();
 $('ver').innerHTML=h.map(x=>`<option value="${x.collected}" ${x.collected==v||(!v&&x==h[0])?'selected':''}>${x.collected} (${x.count??'?'} SELs)</option>`).join('');
 $('ver').onchange=()=>view(m,$('ver').value);
 const txt=await r.text();$('sum').innerHTML=summarize(txt);$('log').innerHTML=colorize(txt);$('log').scrollTop=0;$('modal').classList.add('open')}
function esc(x){return x.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}
function severity(s){const l=s.toLowerCase();
 if(/critical|non-recoverable|failure|fail|error|fault|absent|color is red|uncorrectable/.test(l)&&!l.includes('non-critical')&&!l.includes('deasserted')&&!l.includes('predictive failure deasserted'))return 'sev-crit';
 if(/non-critical|warning|amber|predictive failure|correctable/.test(l)&&!l.includes('deasserted'))return 'sev-warn';
 if(l.includes('deasserted')||/present|online|green/.test(l))return 'sev-ok';return 'c-m'}
function colorize(text){return text.split(String.fromCharCode(10)).map(line=>{
 const p=line.split(' | ');if(p.length<5)return '<span class="hdr">'+esc(line)+'</span>';
 const state=p[p.length-1],msg=p.slice(4,-1).join(' | ');
 return '<span class="c-i">'+esc(p[0])+'</span> | <span class="c-t">'+esc(p[1])+'</span> | <span class="c-s">'+esc(p[2])+'</span> | <span class="c-e">'+esc(p[3])+'</span> | <span class="'+severity(p[3]+' '+msg+' '+state)+'">'+esc(msg)+'</span> | <span class="c-st">'+esc(state)+'</span>'}).join(String.fromCharCode(10))}
function summarize(text){let first=null,last=null,n=0,sev={'sev-crit':0,'sev-warn':0,'sev-ok':0,'c-m':0},src={};
 text.split(String.fromCharCode(10)).forEach(line=>{const p=line.split(' | ');if(p.length<5)return;n++;
  const msg=p.slice(4,-1).join(' | '),sv=severity(p[3]+' '+msg+' '+p[p.length-1]);sev[sv]++;
  src[p[2]]=(src[p[2]]||0)+1;
  const d=p[1].split(' '),md=d[0].split('/');if(md.length<3||md[2]<'2000')return;
  const k=md[2]+md[0]+md[1]+d[1];if(!first||k<first.k)first={k:k,t:p[1]};if(!last||k>last.k)last={k:k,t:p[1]}});
 const top=Object.entries(src).sort((a,b)=>b[1]-a[1]).map(e=>'<span><span class="c-s">'+esc(e[0])+'</span>: <b>'+e[1]+'</b></span>').join('');
 return '<div class="chips"><span>First: <b class="c-t">'+(first?esc(first.t):'-')+'</b></span><span>Last: <b class="c-t">'+(last?esc(last.t):'-')+'</b></span>'
  +'<span>Total: <b>'+n+'</b></span><span class="sev-crit">Critical: '+sev['sev-crit']+'</span><span class="sev-warn">Warning: '+sev['sev-warn']+'</span>'
  +'<span class="sev-ok">OK: '+sev['sev-ok']+'</span><span class="mut">Other: '+sev['c-m']+'</span></div>'
  +'<div class="chips">'+top+'</div>'}
function closeView(){$('modal').classList.remove('open')}
document.addEventListener('keydown',e=>{if(e.key=='Escape')closeView()});
load();
</script></body></html>"""


def run_gui(port, host="127.0.0.1"):
    from flask import Flask, jsonify, send_file, Response, request

    app = Flask(__name__)

    @app.route("/")
    def index():
        return PAGE

    @app.route("/api/servers")
    def servers():
        db = load_db()
        try:
            out = get_server_list()
        except Exception as e:
            return jsonify({"error": str(e)}), 500
        for s in out:
            entry = db.get(s["moid"], {})
            s["collected"] = entry.get("collected")
            s["sel_count"] = sel_count(entry.get("file"))
        return jsonify(out)

    @app.route("/api/sel/<moid>", methods=["POST"])
    def collect(moid):
        try:
            server = next((s for s in get_server_list() if s["moid"] == moid), {"moid": moid})
            path, _ = fetch_and_store(server)
            return jsonify({"file": path})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/sel/<moid>/history")
    def history(moid):
        out = []
        for h in history_of(load_db().get(moid, {})):
            if os.path.exists(h["file"]):
                out.append({"collected": h["collected"], "count": sel_count(h["file"])})
        return jsonify(out)

    @app.route("/api/sel/<moid>")
    def get_sel(moid):
        hist = history_of(load_db().get(moid, {}))
        version = request.args.get("version")
        match = [h for h in hist if h["collected"] == version] if version else hist[:1]
        if not match or not os.path.exists(match[0]["file"]):
            return Response("No SEL collected yet", status=404)
        if request.args.get("download"):
            return send_file(match[0]["file"], as_attachment=True)
        return Response(open(match[0]["file"]).read(), mimetype="text/plain")

    print(f"GUI available on http://{host}:{port}")
    if host != "127.0.0.1":
        print("Warning: the GUI has no authentication, restrict access to trusted networks.")
    app.run(host=host, port=port)


def main():
    global INTERSIGHT_URL, KEY_ID, PRIVATE_KEY, VERBOSE
    p = argparse.ArgumentParser(description="Intersight SEL collection")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp):
        sp.add_argument("-i", "--ip", help="Intersight FQDN, e.g. eu-central-1.intersight.com (default: .env)")
        sp.add_argument("-a", "--api-key-id", help="API key ID (default: .env)")
        sp.add_argument("-k", "--key", help="Path to API secret key file (default: .env)")
        sp.add_argument("--proxy", help="HTTPS proxy, e.g. proxy.example.com:8080 (default: HTTPS_PROXY from env/.env)")
        sp.add_argument("-v", "--verbose", action="store_true")

    common(sub.add_parser("list", help="List servers"))

    sel = sub.add_parser("sel", help="SEL operations").add_subparsers(dest="action", required=True)
    f = sel.add_parser("fetch", help="Collect and fetch SEL")
    common(f)
    f.add_argument("-n", "--name", help="Server name")
    f.add_argument("-m", "--moid", help="Server MOID")
    f.add_argument("--all", action="store_true", help="All servers")
    f.add_argument("-o", "--output", help="Output file (single server)")
    f.add_argument("-d", "--dir", default=OUT_DIR, help="Output directory")

    g = sub.add_parser("gui", help="Start web GUI")
    common(g)
    g.add_argument("-p", "--port", type=int, default=5000)
    g.add_argument("--host", default="127.0.0.1", help="Listening address (default 127.0.0.1, use 0.0.0.0 for all interfaces)")

    args = p.parse_args()
    INTERSIGHT_URL = args.ip or INTERSIGHT_URL
    KEY_ID = args.api_key_id or KEY_ID
    PRIVATE_KEY = args.key or PRIVATE_KEY
    VERBOSE = args.verbose
    if args.proxy:
        proxy = args.proxy if "://" in args.proxy else f"http://{args.proxy}"
        # Used by the SDK (setup_client) and by requests (download)
        os.environ["HTTPS_PROXY"] = os.environ["HTTP_PROXY"] = proxy
    setup_client()
    if args.command == "list":
        cmd_list(args)
    elif args.command == "sel":
        cmd_sel_fetch(args)
    elif args.command == "gui":
        run_gui(args.port, args.host)


if __name__ == "__main__":
    main()
