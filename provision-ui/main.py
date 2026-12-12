from fastapi import FastAPI, Body, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, List, Union

import requests

app = FastAPI()

EDGE_DIR = Path(os.environ.get("IVELY_EDGE_DIR", "/opt/ively/edge"))
if str(EDGE_DIR) not in sys.path:
    sys.path.insert(0, str(EDGE_DIR))

import agent.camera.onvif_scan as onvif_scan
from agent.cloud_url import CloudURLError, check_cloud_url_reachable, parse_and_validate_cloud_url
from agent.preflight import run_preflight

AGENT_DIR = Path(os.environ.get("IVELY_AGENT_DIR", "/opt/ively/agent"))
PROVISIONED_MARKER = Path(os.environ.get("IVELY_PROVISIONED_MARKER", "/opt/ively/.provisioned"))
MEDIAMTX_CONFIG = Path(os.environ.get("IVELY_MEDIAMTX_CONFIG", "/opt/ively/mediamtx/mediamtx.yml"))
AGENT_HTTP_PORT = int(os.environ.get("IVELY_AGENT_HTTP_PORT", "8080"))
CLOUD_URL_REACHABILITY_TIMEOUT = float(os.environ.get("IVELY_CLOUD_URL_TIMEOUT", "5"))


def _validate_cloud_url_input(raw: str, *, check_reachability: bool = True) -> tuple[str, str | None]:
    """
    Validate cloud URL for the setup form.

    Returns (normalized_raw_or_host_header, error_message).
    On success error_message is None and the first value is suitable to pass
    through to provision_device.py (scheme-preserving raw when provided).
    """
    try:
        parsed = parse_and_validate_cloud_url(raw)
    except CloudURLError as exc:
        return "", str(exc)

    if check_reachability:
        reach = check_cloud_url_reachable(parsed, timeout=CLOUD_URL_REACHABILITY_TIMEOUT)
        if not reach.ok:
            return "", (
                f"Cloud URL looks valid but is unreachable ({reach.error}). "
                f"Probed {reach.url}. Check network, DNS, and the URL, then try again."
            )
    return parsed.raw if "://" in (raw or "").strip() else parsed.host_header, None


def _error_html(title: str, message: str) -> HTMLResponse:
    body = f"""
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{title} — Ively SmartEye</title>
  <style>{_styles()}</style>
</head>
<body>
  <main class="page">
    <div class="logo">
      <h1>Ively SmartEye™</h1>
      <p>Edge device setup</p>
    </div>
    <div class="card">
      <h2>{title}</h2>
      <p>{message}</p>
      <p style="margin-top:1.25rem"><a class="btn" href="/setup">Back to setup</a></p>
    </div>
  </main>
</body>
</html>
"""
    return HTMLResponse(body, status_code=400)


def _unified_config_path() -> Path:
    return AGENT_DIR / "sources.json"


def _unified_config_or_empty() -> dict:
    """Read editable source data; credentials stay in the separate vault."""
    path = _unified_config_path()
    if not path.is_file():
        return {"version": 1, "sources": []}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=500, detail=f"Cannot read source configuration: {exc}") from exc


def _write_unified_config(raw: dict) -> dict:
    try:
        from agent.unified.config import save_config

        return save_config(raw, _unified_config_path())
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _safe_unified_sources(config: dict) -> list[dict]:
    """Return setup-visible source fields and deliberately omit credential ids/passwords."""
    sources = []
    for source in config.get("sources", []):
        item = dict(source)
        if isinstance(item.get("dvr"), dict):
            item["dvr"] = {key: value for key, value in item["dvr"].items() if key != "credential_id"}
            item["has_credentials"] = True
        item.pop("url", None) if item.get("type") == "rtsp" else None
        sources.append(item)
    return sources


def _saved_nvr_paths() -> list[str]:
    from agent.config import stream_path_name

    try:
        cameras = json.loads((AGENT_DIR / "cams.json").read_text(encoding="utf-8"))
        count = sum(
            len(camera.get("selected_channels") or range(int(camera.get("channels", 1))))
            for camera in cameras
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return []
    return [stream_path_name(index) for index in range(1, count + 1)]


def _unified_sources_html() -> str:
    return f"""
<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ively Edge - Sources</title><style>{_styles()}
.page {{ max-width: 760px; }} .source {{ padding: 1rem; border: 1px solid var(--border); border-radius: 8px; margin: .75rem 0; }}
.row {{ display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:.75rem; }} .small {{ font-size:.8rem; color:var(--text-muted); }}
.danger {{ background:transparent; color:#fca5a5; border:1px solid #7f1d1d; }} @media(max-width:600px){{.row{{grid-template-columns:1fr}}}}
</style></head><body><main class="page"><div class="logo"><h1>Ively SmartEye</h1><p>Camera source configuration</p></div>
<div class="card"><h2>Configured Sources</h2><div id="sources">Loading...</div></div>
<div class="card" style="margin-top:1rem"><h2>Add or Edit Source</h2>
<form id="sourceForm"><input type="hidden" id="original_id"><div class="row">
<div class="field"><label>Source type</label><select id="type"><option value="dvr">DVR channel</option><option value="rtsp">Direct RTSP camera</option><option value="nvr">NVR discovered cameras</option></select></div>
<div class="field" id="sourceIdField"><label>Source ID</label><input id="id" required placeholder="front-dvr-ch1"></div></div>
<div class="row" id="pathRow"><div class="field"><label>Published path</label><input id="path" required placeholder="customer_dvr_ch1_low"></div><div class="field" id="channelField"><label>DVR channel number</label><input id="channel" type="number" min="1" value="1"></div></div>
<div id="dvrFields"><div class="row"><div class="field"><label>DVR IP / host</label><input id="host" placeholder="192.168.1.6"></div><div class="field"><label>RTSP port</label><input id="port" type="number" min="1" value="554"></div></div><div class="row"><div class="field"><label>DVR username</label><input id="username" autocomplete="username"></div><div class="field"><label>DVR password <span class="optional">(leave blank when editing)</span></label><input id="password" type="password" autocomplete="new-password"></div></div></div>
<div id="rtspFields" style="display:none"><div class="field"><label>RTSP URL</label><input id="url" placeholder="rtsp://user:password@camera:554/path"></div></div>
<div id="nvrFields" style="display:none"><p class="small" id="nvrCameraPaths"></p><p class="small">To change the selection, use Rediscover Cameras on the <a href="/">device page</a>.</p></div>
<div class="row"><div class="field"><label>Width</label><input id="width" type="number" value="640"></div><div class="field"><label>Height</label><input id="height" type="number" value="360"></div><div class="field"><label>FPS</label><input id="fps" type="number" value="15"></div><div class="field"><label>Bitrate</label><input id="bitrate" value="768k"></div></div>
<button class="btn" type="submit">Save Source</button></form><p id="message" class="field-hint"></p></div>
<div class="card" style="margin-top:1rem"><h2>Apply</h2><p class="small">Apply starts or reloads only camera publishers. MediaMTX is restarted once only when the camera path list changed; normal network recovery never restarts it.</p><button id="apply" class="btn">Apply Saved Sources</button><p id="applyMessage" class="field-hint"></p></div>
</main><script>
const $=id=>document.getElementById(id); let current=[];
function typeFields(){{let t=$('type').value;let nvr=t==='nvr';$('id').required=!nvr;$('path').required=!nvr;$('dvrFields').style.display=t==='dvr'?'block':'none';$('rtspFields').style.display=t==='rtsp'?'block':'none';$('nvrFields').style.display=nvr?'block':'none';$('sourceIdField').style.display=nvr?'none':'block';$('pathRow').style.display=nvr?'none':'grid';$('channelField').style.display=t==='dvr'?'block':'none';}}
function esc(v){{const d=document.createElement('div');d.textContent=v??'';return d.innerHTML;}}
function reset(){{$('sourceForm').reset();$('original_id').value='';$('type').value='dvr';$('channel').value=1;$('port').value=554;$('width').value=640;$('height').value=360;$('fps').value=15;$('bitrate').value='768k';typeFields();}}
function edit(id){{const s=current.find(x=>x.id===id);if(!s)return;reset();$('original_id').value=id;$('id').value=s.id;$('path').value=s.path;$('type').value=s.type;$('width').value=s.media?.width||640;$('height').value=s.media?.height||360;$('fps').value=s.media?.fps||15;$('bitrate').value=s.media?.bitrate||'768k'; if(s.type==='dvr'){{$('channel').value=s.channel||1;$('host').value=s.dvr?.host||'';$('port').value=s.dvr?.port||554;}} if(s.type==='rtsp')$('url').value=s.url||'';typeFields();window.scrollTo({{top:document.body.scrollHeight,behavior:'smooth'}});}}
async function load(){{let r=await fetch('/api/unified/sources');let j=await r.json();if(!r.ok)throw Error(j.detail||'Unable to load sources');current=j.sources||[];const nvrPaths=j.nvr_paths||[];$('nvrCameraPaths').textContent=nvrPaths.length?nvrPaths.join(', '):'No NVR cameras selected yet.';$('sources').innerHTML=current.length?current.map(s=>`<div class="source"><b>${{esc(s.id)}}</b><br><span class="small">${{esc(s.type)}} | ${{esc(s.path)}} | ${{esc(s.dvr?.host||s.url||'NVR selected cameras')}}</span><br><button class="link-toggle" onclick="edit('${{esc(s.id)}}')">Edit</button> <button class="link-toggle" onclick="testSource('${{esc(s.id)}}')">Test</button> <button class="link-toggle" onclick="removeSource('${{esc(s.id)}}')">Delete</button></div>`).join(''):'No saved source yet.';}}
async function removeSource(id){{if(!confirm('Delete '+id+'?'))return;let r=await fetch('/api/unified/sources/'+encodeURIComponent(id),{{method:'DELETE'}});let j=await r.json();if(!r.ok)alert(j.detail||'Delete failed');await load();}}
async function testSource(id){{let r=await fetch('/api/unified/sources/'+encodeURIComponent(id)+'/test',{{method:'POST'}});let j=await r.json();alert(r.ok?`Test OK: ${{j.codec||'video stream found'}} (${{j.width||'?'}}x${{j.height||'?'}})`:(j.detail||'Test failed'));}}
$('type').onchange=typeFields;$('sourceForm').onsubmit=async e=>{{e.preventDefault();let type=$('type').value;let source=type==='nvr'?{{id:'nvr-cameras',type:'nvr',path:'nvr-cameras',legacy_cameras:true}}:{{id:$('id').value.trim(),type,path:$('path').value.trim(),media:{{width:+$('width').value,height:+$('height').value,fps:+$('fps').value,bitrate:$('bitrate').value}}}};if(type==='dvr'){{source.channel=+$('channel').value;source.dvr={{host:$('host').value.trim(),port:+$('port').value,username:$('username').value,password:$('password').value}};}}if(type==='rtsp')source.url=$('url').value.trim();let r=await fetch('/api/unified/sources',{{method:'PUT',headers:{{'content-type':'application/json'}},body:JSON.stringify({{source,original_id:$('original_id').value}})}});let j=await r.json();$('message').textContent=r.ok?'Saved. Click Apply Saved Sources.':(j.detail||'Save failed');if(r.ok){{reset();await load();}}}};
$('apply').onclick=async()=>{{let r=await fetch('/api/unified/apply',{{method:'POST'}});let j=await r.json();$('applyMessage').textContent=r.ok?`Applied ${{j.started}}/${{j.total}} publishers. ${{j.mediamtx_restarted?'MediaMTX restarted because paths changed.':'MediaMTX was not restarted.'}}`:(j.detail||j.error||'Apply failed');}};
load().catch(e=>$('sources').textContent=e.message);reset();
</script></body></html>"""


@app.get("/sources", response_class=HTMLResponse)
def unified_sources_page():
    return _unified_sources_html()


@app.get("/api/unified/sources")
def unified_sources_api():
    return {"sources": _safe_unified_sources(_unified_config_or_empty()), "nvr_paths": _saved_nvr_paths()}


@app.put("/api/unified/sources")
def unified_source_upsert(payload: dict = Body(default={})):
    source = payload.get("source")
    if not isinstance(source, dict):
        raise HTTPException(status_code=400, detail="source must be an object")
    source = dict(source)
    original_id = str(payload.get("original_id") or "").strip()
    source_type = str(source.get("type") or "").strip().lower()
    if source_type == "dvr":
        dvr = dict(source.get("dvr") or {})
        username, password = str(dvr.pop("username", "")).strip(), str(dvr.pop("password", ""))
        credential_id = f"dvr-{str(source.get('id') or '').strip()}"
        if username or password:
            if not username or not password:
                raise HTTPException(status_code=400, detail="DVR username and password must both be supplied")
            from agent.unified.credentials import save_credential
            save_credential(credential_id, username, password)
        elif original_id:
            credential_id = f"dvr-{original_id}"
        else:
            raise HTTPException(status_code=400, detail="DVR username and password are required for a new source")
        dvr["credential_id"] = credential_id
        source["dvr"] = dvr
    config = _unified_config_or_empty()
    sources = [item for item in config.get("sources", []) if item.get("id") not in {original_id, source.get("id")}]
    sources.append(source)
    config["sources"] = sources
    saved = _write_unified_config(config)
    return {"ok": True, "sources": _safe_unified_sources(saved)}


@app.delete("/api/unified/sources/{source_id}")
def unified_source_delete(source_id: str):
    config = _unified_config_or_empty()
    sources = [item for item in config.get("sources", []) if item.get("id") != source_id]
    if len(sources) == len(config.get("sources", [])):
        raise HTTPException(status_code=404, detail="Source not found")
    if sources:
        config["sources"] = sources
        _write_unified_config(config)
    else:
        _unified_config_path().unlink(missing_ok=True)
    return {"ok": True}


@app.post("/api/unified/sources/{source_id}/test")
def unified_source_test(source_id: str):
    """Probe one saved source without publishing it or restarting any service."""
    try:
        from agent.unified.config import validate_config
        from agent.unified.dvr import build_dvr_urls

        config = validate_config(_unified_config_or_empty())
        source = next((item for item in config["sources"] if item["id"] == source_id), None)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        if source["type"] == "nvr":
            return {"ok": True, "message": "NVR sources are tested by Rediscover Cameras"}
        url = build_dvr_urls(source["dvr"])[0] if source["type"] == "dvr" else source["url"]
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-timeout", "10000000",
                "-i", url, "-select_streams", "v:0",
                "-show_entries", "stream=codec_name,width,height,r_frame_rate", "-of", "json",
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if result.returncode != 0:
            raise HTTPException(status_code=400, detail="RTSP test failed. Check device IP, channel, and credentials.")
        data = json.loads(result.stdout)
        stream = (data.get("streams") or [{}])[0]
        return {
            "ok": True,
            "codec": stream.get("codec_name"),
            "width": stream.get("width"),
            "height": stream.get("height"),
            "frame_rate": stream.get("r_frame_rate"),
        }
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=408, detail="RTSP test timed out") from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/unified/apply")
def unified_source_apply():
    """Apply a deliberate configuration edit; regular recovery never uses this endpoint."""
    try:
        config = _write_unified_config(_unified_config_or_empty())
        # The provision UI owns no workers, so request the running agent to
        # reload publishers. A path declaration change is a deliberate
        # maintenance action, so it gets exactly one MediaMTX restart here.
        # The normal recovery loop never invokes this endpoint.
        response = requests.post(f"http://127.0.0.1:{AGENT_HTTP_PORT}/workers/reload", timeout=60)
        result = response.json()
        if not response.ok:
            raise HTTPException(status_code=response.status_code, detail=result.get("error", "Agent reload failed"))
        result["mediamtx_restarted"] = False
        if result.get("maintenance_restart_required"):
            restart = subprocess.run(
                ["systemctl", "restart", "mediamtx"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if restart.returncode != 0:
                raise HTTPException(status_code=500, detail=restart.stderr.strip() or "MediaMTX restart failed")
            # MediaMTX was intentionally restarted, so start the publishers
            # once more after it is listening again.
            response = requests.post(f"http://127.0.0.1:{AGENT_HTTP_PORT}/workers/reload", timeout=60)
            result = response.json()
            if not response.ok:
                raise HTTPException(status_code=response.status_code, detail=result.get("error", "Publisher reload failed"))
            result["mediamtx_restarted"] = True
        result["configuration_sources"] = len(config["sources"])
        return result
    except requests.RequestException as exc:
        raise HTTPException(status_code=503, detail=f"Edge agent is unavailable: {exc}") from exc

# Cloud REST API (customer / site lists for provisioning UI). Override base if needed.
IVELY_API_BASE = (os.environ.get("IVELY_API_BASE") or "https://api.ivelytech.com").rstrip("/")
CUSTOMER_USERS_LIMIT = int(os.environ.get("IVELY_CUSTOMER_USERS_LIMIT", "500"))
IVELY_API_TIMEOUT = float(os.environ.get("IVELY_API_TIMEOUT", "15"))


def _ively_api_headers() -> dict:
    h = {"accept": "application/json"}
    token = (os.environ.get("IVELY_API_TOKEN") or os.environ.get("IVELY_CLOUD_API_KEY") or "").strip()
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _get_json(url: str) -> Any:
    r = requests.get(url, headers=_ively_api_headers(), timeout=IVELY_API_TIMEOUT)
    r.raise_for_status()
    return r.json()


def _get_json_or_empty_on_404(url: str) -> Any:
    r = requests.get(url, headers=_ively_api_headers(), timeout=IVELY_API_TIMEOUT)
    if r.status_code == 404:
        return []
    r.raise_for_status()
    return r.json()


_CUSTOMER_NAME_KEYS = (
    "customer_name",
    "company_name",
    "org_name",
    "organization_name",
    "organisation_name",
    "display_name",
    "full_name",
    "name",
)


def _extract_customer_name(row: dict) -> str:
    """
    Pull a human-readable customer name out of a getCustomerUsers row, trying
    a variety of common field shapes so we don't fall back to "Customer <id>"
    just because the cloud API uses a slightly different key.
    """
    for k in _CUSTOMER_NAME_KEYS:
        v = row.get(k)
        if v:
            s = str(v).strip()
            if s:
                return s

    # Nested: {"customer": {"name": "..."}}
    cust = row.get("customer")
    if isinstance(cust, dict):
        for k in _CUSTOMER_NAME_KEYS:
            v = cust.get(k)
            if v:
                s = str(v).strip()
                if s:
                    return s

    # Fallback: first_name + last_name (the per-user row identity)
    fn = str(row.get("first_name") or "").strip()
    ln = str(row.get("last_name") or "").strip()
    combo = (fn + " " + ln).strip()
    return combo


def _dedupe_customers(rows: List[dict]) -> List[dict]:
    """Build unique customers from getCustomerUsers rows (same customer_id may repeat per user)."""
    by_id: dict = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        cid = row.get("customer_id")
        if cid is None:
            continue
        name = _extract_customer_name(row)
        if cid not in by_id:
            by_id[cid] = {"customer_id": cid, "name": name or f"Customer {cid}"}
        elif name and (
            by_id[cid]["name"].startswith("Customer ")
            or not (by_id[cid]["name"] or "").strip()
        ):
            by_id[cid]["name"] = name
    return sorted(by_id.values(), key=lambda x: int(x["customer_id"]))


def _normalize_sites_payload(data: Union[dict, list, None]) -> List[dict]:
    if data is None:
        return []
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        if "sites" in data and isinstance(data["sites"], list):
            return [x for x in data["sites"] if isinstance(x, dict)]
        if "data" in data and isinstance(data["data"], list):
            return [x for x in data["data"] if isinstance(x, dict)]
        return [data]
    return []


MANUFACTURERS = [
    ("auto", "Auto-detect from camera"),
    ("hikvision", "Hikvision"),
    ("dahua", "Dahua"),
    ("cp plus", "CP Plus"),
    ("godrej", "Godrej"),
    ("prama", "Prama"),
    ("axis", "Axis"),
    ("bosch", "Bosch"),
    ("hanwha", "Hanwha (Samsung Techwin)"),
    ("zicom", "Zicom"),
    ("tp-link", "TP-Link"),
    ("ezviz", "Ezviz"),
    ("imou", "Imou"),
    ("reolink", "Reolink"),
    ("panasonic", "Panasonic"),
    ("sony", "Sony"),
    ("samsung", "Samsung"),
    ("pelco", "Pelco"),
    ("avigilon", "Avigilon"),
    ("mobotix", "Mobotix"),
    ("secureye", "Secureye"),
    ("uniview", "Uniview"),
    ("tiandy", "Tiandy"),
    ("onvif", "ONVIF (generic)"),
]


def _styles() -> str:
    return """
    :root {
      --bg: #0f172a;
      --surface: #1e293b;
      --border: #334155;
      --text: #f1f5f9;
      --text-muted: #94a3b8;
      --accent: #38bdf8;
      --accent-hover: #7dd3fc;
      --success: #34d399;
      --radius: 12px;
      --shadow: 0 25px 50px -12px rgba(0,0,0,0.4);
      --font: 'Segoe UI', system-ui, -apple-system, sans-serif;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: var(--font);
      background: var(--bg);
      color: var(--text);
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      padding: 1.5rem;
      line-height: 1.5;
    }
    .page {
      width: 100%;
      max-width: 420px;
    }
    .logo {
      text-align: center;
      margin-bottom: 1.75rem;
    }
    .logo h1 {
      font-size: clamp(1.25rem, 4vw, 3.5rem);
      font-weight: 700;
      letter-spacing: -0.02em;
      color: var(--text);
    }
    .logo p {
      font-size: 0.875rem;
      color: var(--text-muted);
      margin-top: 0.25rem;
    }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 1.75rem;
      box-shadow: var(--shadow);
    }
    .card h2 {
      font-size: 0.8125rem;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--text-muted);
      margin-bottom: 1.25rem;
    }
    .field {
      margin-bottom: 1.25rem;
    }
    .field:last-of-type { margin-bottom: 0; }
    .field label {
      display: block;
      font-size: 0.875rem;
      font-weight: 500;
      color: var(--text);
      margin-bottom: 0.375rem;
    }
    .field label .optional { font-weight: 400; color: var(--text-muted); }
    .field input,
    .field select {
      width: 100%;
      padding: 0.75rem 1rem;
      font-family: inherit;
      font-size: 1rem;
      color: var(--text);
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 8px;
      transition: border-color 0.2s, box-shadow 0.2s;
    }
    .field input::placeholder { color: var(--text-muted); opacity: 0.8; }
    .field input:focus,
    .field select:focus {
      outline: none;
      border-color: var(--accent);
      box-shadow: 0 0 0 3px rgba(56, 189, 248, 0.2);
    }
    .field select {
      cursor: pointer;
      appearance: none;
      background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' fill='%2394a3b8' viewBox='0 0 16 16'%3E%3Cpath d='M8 11L3 6h10l-5 5z'/%3E%3C/svg%3E");
      background-repeat: no-repeat;
      background-position: right 1rem center;
      padding-right: 2.5rem;
    }
    .btn {
      width: 100%;
      margin-top: 1.5rem;
      padding: 0.875rem 1.25rem;
      font-family: inherit;
      font-size: 1rem;
      font-weight: 600;
      color: var(--bg);
      background: var(--accent);
      border: none;
      border-radius: 8px;
      cursor: pointer;
      transition: background 0.2s, transform 0.05s;
    }
    .btn:hover { background: var(--accent-hover); }
    .btn:active { transform: scale(0.99); }
    .btn:focus {
      outline: none;
      box-shadow: 0 0 0 3px rgba(56, 189, 248, 0.35);
    }
    .footer {
      text-align: center;
      margin-top: 1.5rem;
      font-size: 0.8125rem;
      color: var(--text-muted);
    }
    .field-hint {
      font-size: 0.8125rem;
      color: var(--text-muted);
      margin-top: 0.35rem;
    }
    .field-hint.error { color: #fca5a5; }
    .link-toggle {
      background: none;
      border: none;
      color: var(--accent);
      cursor: pointer;
      font-size: 0.8125rem;
      text-decoration: underline;
      padding: 0;
      margin-top: 0.5rem;
    }
    /* Success page */
    .success-card {
      text-align: center;
      padding: 2rem 1.75rem;
    }
    .success-icon {
      width: 56px;
      height: 56px;
      margin: 0 auto 1.25rem;
      background: rgba(52, 211, 153, 0.15);
      border-radius: 50%;
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 1.75rem;
    }
    .success-card h2 { text-transform: none; font-size: 1.125rem; color: var(--text); margin-bottom: 0.5rem; }
    .success-card p { color: var(--text-muted); font-size: 0.9375rem; }
    .table-wrap { overflow-x: auto; margin-top: 0.5rem; }
    .table-wrap table { width: 100%; border-collapse: collapse; }
    .table-wrap th, .table-wrap td { border: 1px solid var(--border); padding: 0.5rem 0.75rem; text-align: left; }
    .table-wrap th { color: var(--text-muted); font-weight: 600; }
    .table-wrap tr:not(:first-child) th { width: 40%; }
    """


def _provisioned_info():
    """Return dict with device_id, cloud_url, customer, site, cameras; or None if not provisioned."""
    if not PROVISIONED_MARKER.exists() and not (AGENT_DIR / ".env").exists():
        return None
    info: dict = {
        "device_id": "—",
        "cloud_url": "—",
        "customer": "—",
        "customer_id": None,
        "site": "—",
        "site_id": None,
        "cameras": [],
    }
    try:
        env_path = AGENT_DIR / ".env"
        if env_path.exists():
            for line in env_path.read_text(encoding="utf-8").strip().splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    k, v = k.strip(), v.strip()
                    if k == "DEVICE_ID":
                        info["device_id"] = v
                    elif k == "CLOUD_URL":
                        info["cloud_url"] = v
    except Exception:
        pass
    try:
        site_path = AGENT_DIR / "site.json"
        if site_path.exists():
            data = json.loads(site_path.read_text(encoding="utf-8"))
            info["customer"] = data.get("customer") or "—"
            info["site"] = data.get("site") or "—"
            # Optional ID fields — only present on deployments provisioned
            # after we started persisting them; old site.json files are fine.
            if data.get("customer_id") not in (None, ""):
                info["customer_id"] = data.get("customer_id")
            if data.get("site_id") not in (None, ""):
                info["site_id"] = data.get("site_id")
    except Exception:
        pass
    if MEDIAMTX_CONFIG.exists():
        try:
            import yaml
            data = yaml.safe_load(MEDIAMTX_CONFIG.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                paths_section = data.get("paths")
                if isinstance(paths_section, dict):
                    _NON_STREAM = {"paths", "rtsp", "hls", "webrtc", "api", "record", "metrics"}
                    info["cameras"] = [
                        k for k in paths_section if k.lower() not in _NON_STREAM
                    ]
        except Exception:
            pass
    return info


def _provisioned_table_html(info: dict) -> str:
    """Provisioned device table view (dark theme) with Rediscover button."""
    camera_rows = "".join(f"<tr><td>{p}</td></tr>" for p in info["cameras"])
    if not camera_rows:
        camera_rows = "<tr><td>No cameras in config yet. Run Rediscover to scan.</td></tr>"

    # Show "Name (ID: 123)" when an ID was persisted; otherwise just the name.
    customer_cell = info["customer"]
    if info.get("customer_id") not in (None, ""):
        customer_cell = f"{info['customer']} <span style='color:var(--text-muted)'>(ID: {info['customer_id']})</span>"
    site_cell = info["site"]
    if info.get("site_id") not in (None, ""):
        site_cell = f"{info['site']} <span style='color:var(--text-muted)'>(ID: {info['site_id']})</span>"

    return f"""
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Ively SmartEye — Provisioned device</title>
  <style>{_styles()}</style>
</head>
<body>
  <main class="page" style="max-width: 520px;">
    <div class="logo">
      <h1>Ively SmartEye™</h1>
      <p>Provisioned device</p>
    </div>
    <div class="card">
      <h2>Device</h2>
      <div class="table-wrap">
        <table>
          <tr><th>Device ID</th><td>{info['device_id']}</td></tr>
          <tr><th>Cloud URL</th><td>{info['cloud_url']}</td></tr>
          <tr><th>Customer</th><td>{customer_cell}</td></tr>
          <tr><th>Site</th><td>{site_cell}</td></tr>
        </table>
      </div>
    </div>
    <div class="card" style="margin-top: 1rem;">
      <h2>Cameras (MediaMTX)</h2>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Stream path</th></tr></thead>
          <tbody>{camera_rows}</tbody>
        </table>
      </div>
      <form method="post" action="/rediscover" style="margin-top: 1rem;">
        <button type="submit" class="btn" style="margin-top: 0;">Rediscover cameras</button>
      </form>
      <a class="btn" href="/sources" style="display:block; text-align:center; text-decoration:none; margin-top:.75rem;">Edit DVR / RTSP Sources</a>
      <form method="post" action="/reset" style="margin-top: 0.75rem;" onsubmit="return confirm('This will securely wipe all device configurations, camera targets, and credentials, requiring a completely fresh setup. Continue?');">
        <button type="submit" class="btn" style="background: transparent; border: 1px solid #7f1d1d; margin-top: 0; color: #fca5a5;">Wipe && Re-setup</button>
      </form>
      <p class="footer" style="margin-top: 1rem;">Use Rediscover for NVR cameras. Use Edit DVR / RTSP Sources to add, edit, test, or remove DVR and direct RTSP streams. Streams: port <strong>8080</strong>, path <strong>/view</strong>.</p>
    </div>
  </main>
</body>
</html>
"""


def _setup_form_html() -> str:
    options = "".join(
        f'<option value="{v}">{label}</option>' for v, label in MANUFACTURERS
    )
    return f"""
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Ively SmartEye — Setup</title>
  <style>{_styles()}</style>
</head>
<body>
  <main class="page">
    <div class="logo">
      <h1>Ively SmartEye™</h1>
      <p>Edge device setup</p>
    </div>
    <div class="card">
      <h2>Provision & Discover</h2>
      <form id="setup_form" method="post" action="/setup">
        <input type="hidden" name="customer" id="f_customer" value="">
        <input type="hidden" name="customer_id" id="f_customer_id" value="">
        <input type="hidden" name="site" id="f_site" value="">
        <input type="hidden" name="site_id" id="f_site_id" value="">
        <div class="field">
          <label for="cloud_url">Cloud URL</label>
          <input id="cloud_url" name="cloud_url" type="text" placeholder="https://cloud.example.com or 209.74.93.16" value="209.74.93.16" required autocomplete="off">
          <p class="hint" style="margin-top:0.35rem;color:var(--text-muted);font-size:0.85rem">http(s) URL or host/IP. Scheme must be http/https when provided; reachability is checked before provisioning.</p>
        </div>
        <div class="field">
          <label for="provision_key">Edge provision key <span class="optional">(required when cloud enforces SEC-03)</span></label>
          <input id="provision_key" name="provision_key" type="password" placeholder="Matches EDGE_PROVISIONING_SECRET on cloud" autocomplete="off">
        </div>
        <div class="field">
          <label for="ndvr_ip">NDVR / Camera IP <span class="optional">(optional for full sweep)</span></label>
          <input id="ndvr_ip" name="ndvr_ip" type="text" placeholder="e.g. 192.168.0.104">
        </div>
        <div id="cs_api_mode">
          <div class="field">
            <label for="customer_select">Customer</label>
            <select id="customer_select" aria-describedby="customer_site_err">
              <option value="">Loading customers…</option>
            </select>
            <p id="customer_site_err" class="field-hint error" style="display:none;"></p>
          </div>
          <div class="field">
            <label for="site_select">Site</label>
            <select id="site_select" disabled>
              <option value="">Select customer first</option>
            </select>
            <p class="field-hint">Lists load from the cloud API (via this device).</p>
          </div>
          <button type="button" class="link-toggle" id="btn_manual_cs">Enter customer / site manually instead</button>
        </div>
        <div id="cs_manual_mode" style="display:none;">
          <div class="field">
            <label for="customer_manual">Customer name</label>
            <input id="customer_manual" type="text" placeholder="e.g. Acme Corp" autocomplete="organization">
          </div>
          <div class="field">
            <label for="customer_id_manual">Customer ID <span class="optional">(optional)</span></label>
            <input id="customer_id_manual" type="number" placeholder="e.g. 10000000001" inputmode="numeric">
          </div>
          <div class="field">
            <label for="site_manual">Site name</label>
            <input id="site_manual" type="text" placeholder="e.g. Warehouse A" autocomplete="off">
          </div>
          <div class="field">
            <label for="site_id_manual">Site ID <span class="optional">(optional)</span></label>
            <input id="site_id_manual" type="number" placeholder="e.g. 10000000002" inputmode="numeric">
          </div>
          <button type="button" class="link-toggle" id="btn_api_cs">Use customer &amp; site lists from API</button>
        </div>
        <div class="field">
          <label for="manufacturer">Camera manufacturer</label>
          <select id="manufacturer" name="manufacturer">{options}</select>
        </div>
        <div class="field">
          <label for="user">NDVR username <span class="optional">(optional)</span></label>
          <input id="user" name="user" type="text" placeholder="Admin or device user">
        </div>
        <div class="field">
          <label for="pwd">NDVR password <span class="optional">(optional)</span></label>
          <input id="pwd" name="pwd" type="password" placeholder="••••••••">
        </div>
        <button type="submit" class="btn">Discover Cameras</button>
      </form>
    </div>
    <p class="footer">Next, you'll select which cameras to process for AI.</p>
  </main>
  <script>
(function() {{
  const form = document.getElementById('setup_form');
  const custSel = document.getElementById('customer_select');
  const siteSel = document.getElementById('site_select');
  const apiMode = document.getElementById('cs_api_mode');
  const manualMode = document.getElementById('cs_manual_mode');
  const errEl = document.getElementById('customer_site_err');
  const fCust = document.getElementById('f_customer');
  const fCustId = document.getElementById('f_customer_id');
  const fSite = document.getElementById('f_site');
  const fSiteId = document.getElementById('f_site_id');
  const mCust = document.getElementById('customer_manual');
  const mCustId = document.getElementById('customer_id_manual');
  const mSite = document.getElementById('site_manual');
  const mSiteId = document.getElementById('site_id_manual');

  function setErr(msg) {{
    if (!errEl) return;
    errEl.textContent = msg || '';
    errEl.style.display = msg ? 'block' : 'none';
  }}

  function syncFromApi() {{
    const co = custSel.options[custSel.selectedIndex];
    fCustId.value = custSel.value || '';
    // Prefer clean name stored on data-name; fall back to label (which may include "(ID: ...)").
    fCust.value = (co && custSel.value)
      ? ((co.dataset && co.dataset.name) ? co.dataset.name : co.textContent.trim())
      : '';
    const so = siteSel.options[siteSel.selectedIndex];
    fSiteId.value = siteSel.value || '';
    fSite.value = (so && siteSel.value)
      ? ((so.dataset && so.dataset.name) ? so.dataset.name : so.textContent.trim())
      : '';
  }}

  function syncFromManual() {{
    fCust.value = (mCust.value || '').trim();
    fCustId.value = (mCustId.value || '').trim();
    fSite.value = (mSite.value || '').trim();
    fSiteId.value = (mSiteId.value || '').trim();
  }}

  async function loadCustomers() {{
    custSel.innerHTML = '<option value="">Loading…</option>';
    custSel.disabled = true;
    try {{
      const r = await fetch('/api/provision/customers');
      const body = await r.json().catch(function() {{ return {{}}; }});
      if (!r.ok) throw new Error(body.detail || r.statusText || 'Request failed');
      const list = body.customers || [];
      custSel.innerHTML = '<option value="">Select customer…</option>';
      list.forEach(function(c) {{
        const o = document.createElement('option');
        o.value = String(c.customer_id);
        const cleanName = c.name || ('Customer ' + c.customer_id);
        // Keep the pure name for the hidden form field (preserves site.json shape),
        // but show "Name (ID: 123)" in the dropdown so both are visible to the operator.
        o.dataset.name = cleanName;
        o.textContent = c.name
          ? (cleanName + '  (ID: ' + c.customer_id + ')')
          : cleanName;
        custSel.appendChild(o);
      }});
      custSel.disabled = false;
      setErr('');
      siteSel.innerHTML = '<option value="">Select customer first</option>';
      siteSel.disabled = true;
    }} catch (e) {{
      custSel.innerHTML = '<option value="">Could not load</option>';
      custSel.disabled = true;
      setErr((e && e.message) ? e.message : 'Could not load customers.');
    }}
  }}

  async function loadSites(customerId) {{
    if (!customerId) {{
      siteSel.innerHTML = '<option value="">Select customer first</option>';
      siteSel.disabled = true;
      syncFromApi();
      return;
    }}
    siteSel.innerHTML = '<option value="">Loading sites…</option>';
    siteSel.disabled = true;
    try {{
      const r = await fetch('/api/provision/customers/' + encodeURIComponent(customerId) + '/sites');
      const body = await r.json().catch(function() {{ return {{}}; }});
      if (!r.ok) throw new Error(body.detail || r.statusText || 'Request failed');
      const list = body.sites || [];
      siteSel.innerHTML = '<option value="">Select site…</option>';
      list.forEach(function(s) {{
        const o = document.createElement('option');
        o.value = String(s.site_id);
        const cleanName = s.name || ('Site ' + s.site_id);
        o.dataset.name = cleanName;
        o.textContent = s.name
          ? (cleanName + '  (ID: ' + s.site_id + ')')
          : cleanName;
        siteSel.appendChild(o);
      }});
      siteSel.disabled = list.length === 0;
      if (list.length === 0) {{
        siteSel.innerHTML = '<option value="">No sites for this customer</option>';
      }}
    }} catch (e) {{
      siteSel.innerHTML = '<option value="">Failed to load sites</option>';
      siteSel.disabled = true;
    }}
    syncFromApi();
  }}

  custSel.addEventListener('change', function() {{
    syncFromApi();
    loadSites(custSel.value);
  }});
  siteSel.addEventListener('change', syncFromApi);

  [mCust, mCustId, mSite, mSiteId].forEach(function(el) {{
    el.addEventListener('input', syncFromManual);
  }});

  document.getElementById('btn_manual_cs').addEventListener('click', function() {{
    apiMode.style.display = 'none';
    manualMode.style.display = 'block';
    syncFromManual();
  }});
  document.getElementById('btn_api_cs').addEventListener('click', function() {{
    manualMode.style.display = 'none';
    apiMode.style.display = 'block';
    syncFromApi();
  }});

  form.addEventListener('submit', function(e) {{
    if (manualMode.style.display !== 'none') {{
      syncFromManual();
      if (!(fCust.value || '').trim() || !(fSite.value || '').trim()) {{
        e.preventDefault();
        alert('Please enter customer name and site name.');
        return;
      }}
    }} else {{
      syncFromApi();
      if (!custSel.value || !siteSel.value) {{
        e.preventDefault();
        alert('Please select a customer and a site.');
        return;
      }}
    }}
  }});

  loadCustomers();
}})();
  </script>
</body>
</html>
"""


def _success_html() -> str:
    return """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Setup started — Ively SmartEye</title>
  <style>""" + _styles() + """</style>
</head>
<body>
  <main class="page">
    <div class="logo">
      <h1>Ively SmartEye™</h1>
      <p>Edge device setup</p>
    </div>
    <div class="card success-card">
      <div class="success-icon" aria-hidden="true">✓</div>
      <h2>Provisioning started</h2>
      <p>This device is registering and discovering cameras. Check the stream viewer in a minute.</p>
    </div>
    <p class="footer">Stream viewer: same address, path <strong>/view</strong> (after agent is running)</p>
  </main>
</body>
</html>
"""


def _camera_selection_html(cams, user, pwd, manufacturer, customer, site, cloud_url, customer_id, site_id) -> str:
    cams_json = json.dumps(cams).replace('"', '&quot;')
    checkboxes = ""
    for c in cams:
        ip = c["ip"]
        channels_count = c.get("channels", 1)
        for ch in range(1, channels_count + 1):
            cam_val = f"{ip}:{ch}"
            checkboxes += f"""
            <label style="display: block; margin-bottom: 0.5rem; background: var(--bg); padding: 0.5rem; border-radius: 6px; border: 1px solid var(--border);">
                <input type="checkbox" name="selected_cams" value="{cam_val}" checked style="width: auto; margin-right: 0.5rem; display: inline-block; cursor: pointer;">
                {ip} — Channel {ch}
            </label>
            """
            
    if not checkboxes:
        checkboxes = "<p style='color: #fca5a5;'>No ONVIF streams discovered automatically. Use the manual override below.</p>"
        
    return f"""
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Ively SmartEye — Camera Selection</title>
  <style>{_styles()}</style>
</head>
<body>
  <main class="page">
    <div class="logo">
      <h1>Ively SmartEye™</h1>
      <p>Select AI Targets</p>
    </div>
    <div class="card">
        <h2>Cameras & Streams</h2>
        <form method="post" action="/finalize_setup">
            <input type="hidden" name="user" value="{user}">
            <input type="hidden" name="pwd" value="{pwd}">
            <input type="hidden" name="manufacturer" value="{manufacturer}">
            <input type="hidden" name="customer" value="{customer}">
            <input type="hidden" name="site" value="{site}">
            <input type="hidden" name="cloud_url" value="{cloud_url}">
            <input type="hidden" name="customer_id" value="{customer_id}">
            <input type="hidden" name="site_id" value="{site_id}">
            <input type="hidden" name="cams_json" value="{cams_json}">
            
            <div class="field">
              <label>Auto-Discovered</label>
              {checkboxes}
            </div>
            
            <div class="field" style="margin-top: 1.5rem; padding-top: 1.5rem; border-top: 1px dotted var(--border);">
              <label for="manual_cams">Manual Override <span class="optional">(One per line)</span></label>
              <textarea id="manual_cams" name="manual_cams" rows="3" placeholder="IP Address or IP:Channel&#10;e.g., 192.168.0.195:1&#10;e.g., 192.168.0.195:2" style="width: 100%; padding: 0.75rem; background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 8px; font-family: monospace;"></textarea>
            </div>
            
            <button type="submit" class="btn">Confirm & Provision Device</button>
        </form>
    </div>
  </main>
</body>
</html>
"""


@app.get("/api/provision/customers")
def api_provision_customers():
    """Proxy: unique customers from cloud getCustomerUsers (deduped by customer_id)."""
    try:
        url = (
            f"{IVELY_API_BASE}/api/v1/customer_users/getCustomerUsers"
            f"?skip=0&limit={CUSTOMER_USERS_LIMIT}"
        )
        data = _get_json(url)
        if not isinstance(data, list):
            raise ValueError("customer_users response is not a JSON array")
        customers = _dedupe_customers(data)
        return JSONResponse({"customers": customers})
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 401:
            raise HTTPException(status_code=502, detail="Cloud rejected the provisioning credentials. Check the provisioning token or use manual customer and site entry.") from exc
        raise HTTPException(status_code=502, detail="Could not load customers from the cloud.") from exc
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=str(e) or "upstream request failed")
    except (ValueError, TypeError, KeyError) as e:
        raise HTTPException(status_code=502, detail=str(e))


_SITE_ID_KEYS = ("id", "site_id", "siteId")
_SITE_NAME_KEYS = ("name", "site_name", "display_name", "title", "label")


def _extract_site_id(row: dict):
    for k in _SITE_ID_KEYS:
        v = row.get(k)
        if v is not None:
            return v
    site = row.get("site")
    if isinstance(site, dict):
        for k in _SITE_ID_KEYS:
            v = site.get(k)
            if v is not None:
                return v
    return None


def _extract_site_name(row: dict) -> str:
    for k in _SITE_NAME_KEYS:
        v = row.get(k)
        if v:
            s = str(v).strip()
            if s:
                return s
    site = row.get("site")
    if isinstance(site, dict):
        for k in _SITE_NAME_KEYS:
            v = site.get(k)
            if v:
                s = str(v).strip()
                if s:
                    return s
    return ""


@app.get("/api/provision/customers/{customer_id}/sites")
def api_provision_customer_sites(customer_id: int):
    """Proxy: sites for a customer from getCustomerSites/{customer_id}."""
    try:
        url = f"{IVELY_API_BASE}/api/v1/customer_sites/getSitesByCustomerId/{customer_id}"
        data = _get_json_or_empty_on_404(url)
        raw = _normalize_sites_payload(data)
        sites = []
        for s in raw:
            sid = _extract_site_id(s)
            if sid is None:
                continue
            nm = _extract_site_name(s) or f"Site {sid}"
            sites.append({"site_id": sid, "name": nm})
        sites.sort(key=lambda x: int(x["site_id"]))
        return JSONResponse({"sites": sites})
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=str(e) or "upstream request failed")


@app.get("/", response_class=HTMLResponse)
def page():
    info = _provisioned_info()
    if info is not None:
        return _provisioned_table_html(info)
    return _setup_form_html()


@app.get("/setup", response_class=HTMLResponse)
def show_setup():
    """Use the device page for an already provisioned installation."""
    if _provisioned_info() is not None:
        return RedirectResponse(url="/", status_code=303)
    return _setup_form_html()


@app.get("/api/preflight")
def api_preflight(cloud_url: str = "", require_reachable: bool = True):
    """Structured edge readiness report for installers (pass/warn/fail)."""
    report = run_preflight(
        cloud_url=cloud_url or None,
        require_cloud_reachable=require_reachable,
        require_wireguard=False,
        require_mediamtx=True,
    )
    status = 200 if report.get("ok") else 503
    return JSONResponse(report, status_code=status)


@app.post("/api/validate-cloud-url")
def api_validate_cloud_url(payload: dict = Body(...)):
    """Validate scheme/host and optionally probe cloud reachability."""
    raw = str((payload or {}).get("cloud_url") or "")
    check_reach = bool((payload or {}).get("check_reachability", True))
    normalized, err = _validate_cloud_url_input(raw, check_reachability=check_reach)
    if err:
        raise HTTPException(status_code=400, detail=err)
    parsed = parse_and_validate_cloud_url(raw)
    return {
        "ok": True,
        "cloud_url": normalized,
        "scheme": parsed.scheme,
        "host": parsed.host_header,
    }


@app.post("/setup", response_class=HTMLResponse)
def setup_step1_discover(
    ndvr_ip: str = Form(""),
    user: str = Form(""),
    pwd: str = Form(""),
    manufacturer: str = Form("auto"),
    customer: str = Form(""),
    site: str = Form(""),
    cloud_url: str = Form("cloud.ively.ai"),
    customer_id: str = Form(""),
    site_id: str = Form(""),
):
    normalized, err = _validate_cloud_url_input(cloud_url, check_reachability=True)
    if err:
        return _error_html("Invalid cloud URL", err)

    # Run the fast parallel discovery
    cams = onvif_scan.scan(target_ip=ndvr_ip.strip() or None, user=user.strip(), passwd=pwd.strip())
    
    return _camera_selection_html(
        cams, user, pwd, manufacturer, customer, site, normalized, customer_id, site_id
    )

@app.post("/finalize_setup", response_class=HTMLResponse)
async def finalize_setup(request: Request):
    form = await request.form()
    
    user = form.get("user", "")
    pwd = form.get("pwd", "")
    manufacturer = form.get("manufacturer", "auto")
    customer = form.get("customer", "")
    site = form.get("site", "")
    cloud_url = form.get("cloud_url", "cloud.ively.ai")
    provision_key = form.get("provision_key", "").strip()
    customer_id = form.get("customer_id", "")
    site_id = form.get("site_id", "")
    cams_json_str = form.get("cams_json", "[]")
    manual_cams_raw = form.get("manual_cams", "")

    normalized_cloud, cloud_err = _validate_cloud_url_input(
        str(cloud_url or ""), check_reachability=True
    )
    if cloud_err:
        return _error_html("Invalid cloud URL", cloud_err)
    
    selected_cams = form.getlist("selected_cams")
    
    try:
        # 1. Parse Auto-Discovered Cameras
        cams = json.loads(cams_json_str)
        final_cams_dict = {}
        for c in cams:
            ip = c["ip"]
            selected_chs = []
            for sel in selected_cams:
                parts = sel.split(":")
                if len(parts) == 2 and parts[0] == ip:
                    selected_chs.append(int(parts[1]))
            if selected_chs:
                c["selected_channels"] = sorted(list(set(selected_chs)))
                final_cams_dict[ip] = c
                
        # 2. Parse Manual Overrides
        for line in manual_cams_raw.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split(":")
            ip = parts[0].strip()
            ch = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1
            
            if ip not in final_cams_dict:
                final_cams_dict[ip] = {"ip": ip, "model": "manual", "selected_channels": []}
            
            if ch not in final_cams_dict[ip]["selected_channels"]:
                final_cams_dict[ip]["selected_channels"].append(ch)
                final_cams_dict[ip]["selected_channels"].sort()
                
        final_cams = list(final_cams_dict.values())
                
        os.makedirs(str(AGENT_DIR), exist_ok=True)
        with open(AGENT_DIR / "cams.json", "w", encoding="utf-8") as f:
            json.dump(final_cams, f)
    except Exception as e:
        print(f"Error parsing channels: {e}")

    edge_dir = "/opt/ively/edge"
    env = {**os.environ, "PYTHONPATH": edge_dir}
    if provision_key:
        env["IVELY_EDGE_PROVISION_KEY"] = provision_key
    subprocess.Popen(
        [
            sys.executable,
            os.path.join(edge_dir, "installer", "provision_device.py"),
            user,
            pwd,
            manufacturer,
            customer.strip() or "customer",
            site.strip() or "site",
            normalized_cloud or "cloud.ively.ai",
            str(customer_id).strip(),
            str(site_id).strip(),
        ],
        cwd=edge_dir,
        env=env,
    )
    return _success_html()


@app.post("/rediscover", response_class=HTMLResponse)
def rediscover():
    """Run camera discovery, regenerate mediamtx config, reload workers; redirect."""
    edge_dir = "/opt/ively/edge"
    try:
        from agent.camera.pipeline import edge_agent_env
    except ImportError:
        edge_agent_env = lambda extra=None: {  # noqa: E731
            **os.environ,
            "PYTHONPATH": edge_dir,
            "IVELY_RTSP_STREAM_PROFILE": os.environ.get("IVELY_RTSP_STREAM_PROFILE", "sub"),
            "IVELY_SUBSTREAM_ONLY": os.environ.get("IVELY_SUBSTREAM_ONLY", "1"),
            "IVELY_RTSP_PROBE_URLS": "1",
            **(extra or {}),
        }
    py = sys.executable
    venv_py = os.path.join("/opt/ively/venv/bin/python3")
    if os.path.isfile(venv_py):
        py = venv_py
    subprocess.Popen(
        [py, "-m", "agent.camera.discover"],
        cwd=edge_dir,
        env=edge_agent_env(),
    )
    return RedirectResponse(url="/", status_code=303)


@app.post("/reset", response_class=HTMLResponse)
def reset_device():
    """Fully wipe the edge device configuration files and restart states."""
    # Stop background tasks to release any active file locks
    subprocess.run(["systemctl", "stop", "ively-agent"], check=False)
    subprocess.run(["systemctl", "stop", "mediamtx"], check=False)

    wipe_targets = [
        PROVISIONED_MARKER,
        AGENT_DIR / ".env",
        AGENT_DIR / "site.json",
        AGENT_DIR / "camera.vault",
        AGENT_DIR / "camera.manufacturer",
        MEDIAMTX_CONFIG  # Critical: Deleting this clears "old" camera discoveries
    ]

    for p in wipe_targets:
        try:
            if p.exists():
                p.unlink()
        except Exception as e:
            print(f"Cleanup error for {p}: {e}")

    # Optionally re-enable provision GUI as active
    subprocess.run(["systemctl", "enable", "ively-provision"], check=False)

    resp = RedirectResponse(url="/", status_code=303)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp




