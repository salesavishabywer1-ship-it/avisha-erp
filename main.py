import hashlib
import hmac
import os
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

app = FastAPI(title="WER1 Group — Material Stock & Spend")

ERP_PASSWORD = os.getenv("ERP_PASSWORD", "").strip()
ERP_SESSION_SECRET = os.getenv("ERP_SESSION_SECRET", "").strip() or secrets.token_hex(32)
ERP_SHEET_WEBHOOK_URL = os.getenv("ERP_SHEET_WEBHOOK_URL", "").strip()

BASE_DIR = Path(__file__).resolve().parent
CUSTOM_ICON_PATH = BASE_DIR / "erp-icon.png"

ERP_CACHE: dict[str, Any] = {
    "data": {
        "Material_In": [["Date", "Material", "Qty", "Unit", "Rate", "Base_Amount", "GST_Pct", "GST_Amount", "Total_Amount", "Supplier_Or_Party", "Bill_No", "GST_Type", "Description"]],
        "Material_Out": [["Date", "Material", "Qty", "Work_Area", "Supervisor", "Description"]],
        "Vendor_Payments": [["Date", "Supplier_Or_Party", "Amount", "Mode", "Ref_No", "GST_Type", "Description"]],
        "Other_Expenses": [["Date", "Category", "Description", "Base_Amount", "GST_Amount", "Total_Amount", "Supplier_Or_Party", "Status", "GST_Type", "Notes"]],
        "Contractor_Ledger": [["Date", "Contractor", "Work_Area", "Bill_Or_Advance", "Amount", "Mode", "Ref_No", "Notes"]],
    },
    "summary": {
        "material_in_total": 0,
        "other_expenses_total": 0,
        "total_logged": 0,
        "paid": 0,
        "pending": 0,
        "gst_bills_total": 0,
        "non_gst_bills_total": 0,
    },
}


def _sign_token(pwd_hash: str) -> str:
    sig = hmac.new(ERP_SESSION_SECRET.encode(), pwd_hash.encode(), hashlib.sha256).hexdigest()
    return f"{pwd_hash}.{sig}"


def _is_authed(request: Request) -> bool:
    if not ERP_PASSWORD:
        return False
    token = request.cookies.get("avisha_erp_auth", "")
    expected_hash = hashlib.sha256(ERP_PASSWORD.encode()).hexdigest()
    return hmac.compare_digest(token, _sign_token(expected_hash))


async def _fetch_sheet() -> dict[str, Any] | None:
    if not ERP_SHEET_WEBHOOK_URL:
        return None
    try:
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as client:
            resp = await client.get(ERP_SHEET_WEBHOOK_URL, params={"action": "dashboard"})
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("status") == "ok":
                return payload
    except Exception:
        return None
    return None


async def _post_sheet(payload: dict[str, Any]) -> dict[str, Any]:
    if not ERP_SHEET_WEBHOOK_URL:
        return {"status": "skipped", "reason": "ERP_SHEET_WEBHOOK_URL not set"}
    try:
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as client:
            resp = await client.post(ERP_SHEET_WEBHOOK_URL, json=payload)
            return resp.json()
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def _append_cache(parsed: dict[str, Any], raw: str) -> None:
    now = datetime.utcnow().isoformat()
    etype = str(parsed.get("type", "")).upper().strip()
    data = ERP_CACHE["data"]

    if etype == "IN":
        qty = float(parsed.get("qty") or 0)
        rate = float(parsed.get("rate") or 0)
        gst_pct = float(parsed.get("gst_pct") or 0)
        base = float(parsed.get("amount") or (qty * rate))
        gst_amt = round(base * (gst_pct / 100.0), 2)
        total = round(base + gst_amt, 2)
        gst_type = parsed.get("gst_type") or ("GST" if gst_pct > 0 else "Non-GST")
        data["Material_In"].append([
            now, parsed.get("material") or "Material", qty, parsed.get("unit") or "Nos",
            rate, base, gst_pct / 100.0, gst_amt, total,
            parsed.get("supplier_or_party") or "", parsed.get("bill_no") or "",
            gst_type, parsed.get("description") or raw,
        ])
    elif etype == "OUT":
        data["Material_Out"].append([
            now, parsed.get("material") or "Material", float(parsed.get("qty") or 0),
            parsed.get("work_area") or "Site", parsed.get("supervisor") or "",
            parsed.get("description") or raw,
        ])
    elif etype == "PAY":
        data["Vendor_Payments"].append([
            now, parsed.get("supplier_or_party") or "Vendor", float(parsed.get("amount") or 0),
            parsed.get("mode") or "UPI", parsed.get("ref_no") or "",
            parsed.get("gst_type") or "Non-GST", parsed.get("description") or raw,
        ])
    elif etype == "CONT":
        data["Contractor_Ledger"].append([
            now, parsed.get("supplier_or_party") or "Contractor", parsed.get("work_area") or "Site",
            parsed.get("entry_type") or "Advance", float(parsed.get("amount") or 0),
            parsed.get("mode") or "UPI", parsed.get("ref_no") or "", parsed.get("description") or raw,
        ])
    elif etype == "EXP":
        total = float(parsed.get("amount") or 0)
        gst_pct = float(parsed.get("gst_pct") or 0)
        base = round(total / (1.0 + gst_pct / 100.0), 2) if gst_pct > 0 else total
        gst_amt = round(total - base, 2)
        cat = parsed.get("category") or "Miscellaneous"
        gst_type = parsed.get("gst_type") or ("GST" if gst_pct > 0 else "Non-GST")
        data["Other_Expenses"].append([
            now, cat, parsed.get("description") or raw, base, gst_amt, total,
            parsed.get("supplier_or_party") or "", parsed.get("status") or "Paid",
            gst_type, raw,
        ])


@app.get("/")
def root():
    return {"status": "ok", "app": "WER1 Stock", "auth_required": True}


@app.get("/manifest.json")
def manifest():
    if CUSTOM_ICON_PATH.exists():
        icons = [
            {"src": "/icon.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/icon.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ]
    else:
        icons = [
            {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"},
        ]
    return JSONResponse({
        "name": "WER1 Stock",
        "short_name": "WER1 Stock",
        "start_url": "/app",
        "scope": "/",
        "display": "standalone",
        "background_color": "#f5f2ec",
        "theme_color": "#2d090b",
        "icons": icons,
    })


@app.get("/icon.png")
def app_icon_png():
    if CUSTOM_ICON_PATH.exists():
        return FileResponse(CUSTOM_ICON_PATH, media_type="image/png")
    return app_icon_svg()


@app.get("/icon.svg")
def app_icon_svg():
    svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
      <rect width="512" height="512" rx="112" fill="#2d090b"/>
      <circle cx="256" cy="256" r="168" fill="none" stroke="#d4a038" stroke-width="18"/>
      <text x="256" y="305" text-anchor="middle" font-size="168" font-family="Arial, sans-serif" font-weight="700" fill="#f3d28a">W</text>
    </svg>"""
    return HTMLResponse(content=svg, media_type="image/svg+xml")


@app.get("/sw.js")
def service_worker():
    js = """
    self.addEventListener('install', () => self.skipWaiting());
    self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));
    """
    return HTMLResponse(content=js, media_type="application/javascript")


@app.post("/api/erp/login")
async def erp_login(request: Request):
    body = await request.json()
    password = str(body.get("password") or "").strip()
    if not ERP_PASSWORD:
        return JSONResponse({"status": "error", "message": "ERP_PASSWORD not configured"}, status_code=500)
    if not hmac.compare_digest(password, ERP_PASSWORD):
        return JSONResponse({"status": "error", "message": "Invalid ERP password"}, status_code=401)
    expected_hash = hashlib.sha256(ERP_PASSWORD.encode()).hexdigest()
    resp = JSONResponse({"status": "ok"})
    resp.set_cookie(
        key="avisha_erp_auth",
        value=_sign_token(expected_hash),
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24 * 7,
    )
    return resp


@app.post("/api/erp/logout")
def erp_logout():
    resp = JSONResponse({"status": "ok"})
    resp.delete_cookie("avisha_erp_auth")
    return resp


@app.get("/api/erp/data")
async def erp_data(request: Request):
    if not _is_authed(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    remote = await _fetch_sheet()
    if remote:
        ERP_CACHE["data"] = remote.get("data", ERP_CACHE["data"])
        if remote.get("summary"):
            ERP_CACHE["summary"] = remote["summary"]
    return {"status": "ok", "data": ERP_CACHE["data"], "summary": ERP_CACHE["summary"]}


@app.post("/api/erp/entry")
async def erp_entry(request: Request):
    if not _is_authed(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    body = await request.json()
    raw = str(body.get("raw") or "").strip()
    parsed = body.get("parsed") or {}
    _append_cache(parsed, raw)
    sheet_res = await _post_sheet({"raw": raw, "parsed": parsed})
    return {"status": "ok", "sheet": sheet_res}


@app.post("/api/erp/webhook")
async def erp_webhook(request: Request):
    secret = request.headers.get("x-erp-secret", "")
    expected = os.getenv("ERP_WEBHOOK_SECRET", "").strip()
    if expected and not hmac.compare_digest(secret, expected):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    body = await request.json()
    raw = str(body.get("raw") or "").strip()
    parsed = body.get("parsed") or {}
    _append_cache(parsed, raw)
    sheet_res = await _post_sheet({"raw": raw, "parsed": parsed})
    return {"status": "ok", "sheet": sheet_res}


@app.get("/app", response_class=HTMLResponse)
def erp_app():
    return """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<meta name="theme-color" content="#2d090b"/>
<link rel="manifest" href="/manifest.json"/>
<link rel="icon" href="/icon.png"/>
<link rel="apple-touch-icon" href="/icon.png"/>
<title>WER1 Group — Material Stock & Spend</title>
<style>
  :root{--maroon:#2d090b;--gold:#d4a038;--bg:#f5f2ec;--card:#f8f5ef;--ink:#1b1817;--green:#0b7a4b;--red:#c81e4b;--border:#dfd6c7;}
  *{box-sizing:border-box;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
  body{margin:0;background:var(--bg);color:var(--ink)}
  .wrap{max-width:1180px;margin:0 auto;padding:16px}
  .login-box{max-width:400px;margin:80px auto;background:#fff;padding:24px;border-radius:18px;border:1px solid var(--border);box-shadow:0 12px 30px rgba(0,0,0,.08)}
  .hero{background:linear-gradient(135deg,#240608,#3b0d10);color:#fff;border-radius:18px;padding:18px;border:1px solid rgba(212,160,56,.35)}
  .hero-top{display:flex;flex-wrap:wrap;gap:14px;align-items:center;justify-content:space-between;border-bottom:1px solid rgba(255,255,255,.15);padding-bottom:14px}
  .brand{display:flex;align-items:center;gap:12px}
  .brand-logo{width:46px;height:46px;border-radius:12px;object-fit:cover;border:1px solid rgba(212,160,56,.5)}
  .brand h1{margin:0;font-size:20px}.brand p{margin:3px 0 0;color:#f3d28a;font-size:13px}
  .tabs{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}
  .tab{border:0;border-radius:10px;padding:9px 13px;font-weight:700;font-size:13px;cursor:pointer;color:#fff;background:#3a3f4a}
  .tab.active{background:#fff;color:var(--maroon)}
  .t-mat{background:#e59a1c;color:#1b1817}.t-ven{background:#2563eb}.t-con{background:#0284c7}
  .t-gst{background:#047857}.t-sal{background:#6d28d9}.t-leg{background:#7e22ce}.t-add{background:#d4a038;color:#1b1817}
  .panel{background:var(--card);border-radius:16px;padding:16px;margin-top:14px;border:1px solid var(--border)}
  .grid3{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px;margin-top:12px}
  .kpi{border-radius:14px;padding:18px;color:#fff}
  .kpi.total{background:#182436}.kpi.paid{background:#167a58}.kpi.pend{background:#a62639}
  .kpi small{opacity:.9;display:block;font-size:12px}.kpi strong{font-size:28px;display:block;margin-top:6px}
  .donut-wide{background:#f3efe7;border:1px solid var(--border);border-radius:16px;padding:18px;margin-top:14px;display:flex;flex-direction:column;align-items:center}
  .donut-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:14px;margin-top:14px}
  .dcard{background:#f3efe7;border:1px solid var(--border);border-radius:16px;padding:16px;display:flex;flex-direction:column;align-items:center}
  .dcard h4{margin:0 0 12px;font-size:14px;color:#2c2520}
  .ring{width:136px;height:136px;border-radius:50%;display:flex;align-items:center;justify-content:center;position:relative}
  .ring-in{width:92px;height:92px;border-radius:50%;background:#f8f5ef;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center}
  .ring-in b{font-size:20px;line-height:1.1;color:#1b1817}
  .ring-in span{font-size:10px;font-weight:700;color:#6b625b;letter-spacing:.6px;margin-top:2px}
  .dlegend{width:100%;max-width:250px;margin-top:14px;font-size:12px}
  .drow{display:flex;justify-content:space-between;align-items:center;padding:3px 0}
  .dot{width:8px;height:8px;border-radius:50%;display:inline-block;margin-right:6px}
  table{width:100%;border-collapse:collapse;margin-top:12px;font-size:13px;background:#fff;border-radius:10px;overflow:hidden}
  th,td{padding:9px 10px;border-bottom:1px solid #ece6dc;text-align:left}
  th{background:#faf6ef;color:#4a3f35;position:sticky;top:0}
  .btn{border:0;border-radius:10px;padding:9px 14px;font-weight:700;cursor:pointer}
  .btn-gold{background:var(--gold);color:#1b1817}.btn-dark{background:var(--maroon);color:#fff}
  .badge{display:inline-block;padding:4px 10px;border-radius:999px;background:#2d090b;color:#f3d28a;font-size:12px;font-weight:700}
  .modal-bg{position:fixed;inset:0;background:rgba(0,0,0,.55);display:none;align-items:center;justify-content:center;padding:16px;z-index:20}
  .modal{background:#fff;border-radius:16px;padding:18px;width:100%;max-width:440px}
  .modal input,.modal select,.modal textarea,.login-box input{width:100%;padding:10px;margin:8px 0 12px;border:1px solid #d6cec0;border-radius:8px}
</style>
</head>
<body>
<div id="loginView" class="login-box" style="display:none">
  <div style="display:flex;align-items:center;gap:10px;margin-bottom:10px">
    <img src="/icon.png" alt="WER1 Stock" class="brand-logo"/>
    <div>
      <h2 style="margin:0;color:var(--maroon);font-size:18px">WER1 Group ERP Login</h2>
      <p style="margin:2px 0 0;color:#6b625b;font-size:12px">Separate password required (independent of CRM)</p>
    </div>
  </div>
  <input id="erpPwd" type="password" placeholder="Enter ERP Password"/>
  <button class="btn btn-dark" style="width:100%" onclick="loginErp()">Sign In</button>
  <div id="loginErr" style="color:var(--red);font-size:13px;margin-top:10px"></div>
</div>

<div id="appView" class="wrap" style="display:none">
  <div class="hero">
    <div class="hero-top">
      <div class="brand">
        <img src="/icon.png" alt="WER1 Stock" class="brand-logo"/>
        <div>
          <h1>WER1 Group — Material Stock & Spend</h1>
          <p>SHREENATH BHAVANA DEVELOPERS · Avisha · Bhoir Colony, Chinchwad</p>
        </div>
      </div>
      <div style="display:flex;gap:8px;align-items:center">
        <button class="btn btn-gold" onclick="loadErp()">Refresh</button>
        <button class="btn btn-dark" style="border:1px solid rgba(255,255,255,.25)" onclick="logoutErp()">Logout</button>
      </div>
    </div>
    <div class="tabs">
      <button class="tab active" data-tab="summary">1. Summary</button>
      <button class="tab t-mat" data-tab="materials">2. Materials</button>
      <button class="tab t-ven" data-tab="vendors">3. Vendors</button>
      <button class="tab t-con" data-tab="contractors">4. Contractors</button>
      <button class="tab t-gst" data-tab="gst">5. GST Bills</button>
      <button class="tab t-sal" data-tab="sales">6. Sales</button>
      <button class="tab t-leg" data-tab="legal">7. Legal</button>
      <button class="tab" data-tab="misc">8. Miscellaneous</button>
      <button class="tab t-add" onclick="openModal()">+ Entry</button>
    </div>
  </div>
  <div class="panel">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:10px">
      <div>
        <h2 id="viewTitle" style="margin:0;font-size:18px">Executive Summary</h2>
        <div id="viewSub" style="color:#6b625b;font-size:13px">Overall expense, paid vs pending, and category donuts</div>
      </div>
      <span class="badge" id="statusBadge">Live ✓</span>
    </div>
    <div id="content"></div>
  </div>
</div>

<div class="modal-bg" id="modalBg">
  <div class="modal">
    <h3 style="margin-top:0">New ERP Entry</h3>
    <select id="eType">
      <option value="IN">IN — Material Stock In</option>
      <option value="OUT">OUT — Material Stock Out</option>
      <option value="PAY">PAY — Vendor Payment</option>
      <option value="EXP">EXP — Expense (Legal / Misc / Sales)</option>
      <option value="CONT">CONT — Contractor Ledger</option>
    </select>
    <input id="eParty" placeholder="Material / Vendor / Contractor / Category"/>
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
      <input id="eQtyOrAmt" type="number" step="any" placeholder="Qty or Amount"/>
      <input id="eRateOrMode" placeholder="Rate (IN) or Mode (UPI/NEFT)"/>
    </div>
    <select id="eGst">
      <option value="Non-GST">Non-GST</option>
      <option value="GST">GST</option>
    </select>
    <textarea id="eNotes" rows="2" placeholder="Description / Notes"></textarea>
    <div style="display:flex;gap:8px;justify-content:flex-end">
      <button class="btn" onclick="closeModal()">Cancel</button>
      <button class="btn btn-dark" onclick="submitEntry()">Save</button>
    </div>
  </div>
</div>

<script>
let STATE = { data:{}, summary:{}, tab:'summary' };
const fmt = n => '₹' + Number(n || 0).toLocaleString('en-IN', {maximumFractionDigits:0});
const rows = name => (STATE.data[name] || []).slice(1).filter(r => r.some(c => c !== '' && c !== null && c !== undefined));
const num = v => { const n = Number(v); return isNaN(n) ? 0 : n; };

document.querySelectorAll('.tab[data-tab]').forEach(btn => {
  btn.onclick = () => {
    document.querySelectorAll('.tab[data-tab]').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    STATE.tab = btn.dataset.tab;
    render();
  };
});

async function loginErp(){
  const password = document.getElementById('erpPwd').value;
  const res = await fetch('/api/erp/login', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({password})});
  const data = await res.json();
  if(!res.ok){ document.getElementById('loginErr').textContent = data.message || 'Login failed'; return; }
  document.getElementById('loginErr').textContent = '';
  showApp();
  loadErp();
}

async function logoutErp(){
  await fetch('/api/erp/logout', {method:'POST'});
  document.getElementById('appView').style.display='none';
  document.getElementById('loginView').style.display='block';
}

function showApp(){
  document.getElementById('loginView').style.display='none';
  document.getElementById('appView').style.display='block';
}

function openModal(){ document.getElementById('modalBg').style.display='flex'; }
function closeModal(){ document.getElementById('modalBg').style.display='none'; }

async function submitEntry(){
  const type = document.getElementById('eType').value;
  const party = document.getElementById('eParty').value.trim();
  const val = num(document.getElementById('eQtyOrAmt').value);
  const extra = document.getElementById('eRateOrMode').value.trim();
  const gst_type = document.getElementById('eGst').value;
  const description = document.getElementById('eNotes').value.trim();
  const parsed = { type, gst_type, gst_pct: gst_type==='GST'?18:0, description };
  if(type==='IN'){ parsed.material=party; parsed.qty=val; parsed.rate=num(extra); parsed.unit='Nos'; }
  else if(type==='OUT'){ parsed.material=party; parsed.qty=val; parsed.work_area=extra||'Site'; }
  else if(type==='PAY'){ parsed.supplier_or_party=party; parsed.amount=val; parsed.mode=extra||'UPI'; }
  else if(type==='CONT'){ parsed.supplier_or_party=party; parsed.amount=val; parsed.mode=extra||'UPI'; }
  else { parsed.category=party||'Miscellaneous'; parsed.amount=val; parsed.mode=extra||'UPI'; }
  await fetch('/api/erp/entry', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({raw:`${type} ${party} ${val}`, parsed})});
  closeModal();
  loadErp();
}

function donutCard(title, centerTag, aLabel, aVal, aColor, bLabel, bVal, bColor, wide=false){
  const total = aVal + bVal;
  const pct = total > 0 ? Math.round((aVal / total) * 100) : 0;
  const deg = Math.round((pct / 100) * 360);
  const ringBg = total > 0
    ? `conic-gradient(${aColor} 0deg ${deg}deg, ${bColor} ${deg}deg 360deg)`
    : `conic-gradient(${bColor} 0deg 360deg)`;
  const head = title ? `<h4>${title}</h4>` : '';
  return `<div class="${wide ? 'donut-wide' : 'dcard'}">
    ${head}
    <div class="ring" style="background:${ringBg}">
      <div class="ring-in"><b>${pct}%</b><span>${centerTag}</span></div>
    </div>
    <div class="dlegend">
      <div class="drow"><span><i class="dot" style="background:${aColor}"></i>${aLabel}</span><strong>${fmt(aVal)}</strong></div>
      <div class="drow"><span><i class="dot" style="background:${bColor}"></i>${bLabel}</span><strong>${fmt(bVal)}</strong></div>
    </div>
  </div>`;
}

function makeTable(headers, list){
  if(!list.length) return '<p style="color:#6b625b">No records found.</p>';
  return `<table><thead><tr>${headers.map(h=>`<th>${h}</th>`).join('')}</tr></thead><tbody>` +
    list.map(r=>`<tr>${r.map(c=>`<td>${c ?? ''}</td>`).join('')}</tr>`).join('') + '</tbody></table>';
}

function render(){
  const el = document.getElementById('content');
  const title = document.getElementById('viewTitle');
  const sub = document.getElementById('viewSub');
  const matIn = rows('Material_In'), matOut = rows('Material_Out');
  const pay = rows('Vendor_Payments'), exp = rows('Other_Expenses'), cont = rows('Contractor_Ledger');

  const matTotal = matIn.reduce((s,r)=>s+num(r[8]),0);
  const matPaid = pay.reduce((s,r)=>s+num(r[2]),0);
  const matPend = Math.max(0, matTotal - matPaid);

  const contBills = cont.filter(r=>/bill/i.test(String(r[3]))).reduce((s,r)=>s+num(r[4]),0);
  const contPaid = cont.filter(r=>!/bill/i.test(String(r[3]))).reduce((s,r)=>s+num(r[4]),0);
  const contPend = Math.max(0, contBills - contPaid);

  const isSales = r => /sale|broker|cp|marketing/i.test(String(r[1])+String(r[2]));
  const isLegal = r => /legal|rera|advocate|stamp/i.test(String(r[1]));
  const splitExp = list => {
    const paid = list.filter(r=>String(r[7]||'Paid').toLowerCase()==='paid').reduce((s,r)=>s+num(r[5]),0);
    const pend = list.filter(r=>String(r[7]||'Paid').toLowerCase()!=='paid').reduce((s,r)=>s+num(r[5]),0);
    return [paid, pend];
  };

  const [salesPaid, salesPend] = splitExp(exp.filter(isSales));
  const [legalPaid, legalPend] = splitExp(exp.filter(isLegal));
  const [miscPaid, miscPend] = splitExp(exp.filter(r=>!isSales(r)&&!isLegal(r)));

  const expTotal = exp.reduce((s,r)=>s+num(r[5]),0);
  const paidTotal = matPaid + contPaid + salesPaid + legalPaid + miscPaid;
  const totalLogged = STATE.summary.total_logged ?? (matTotal + contBills + expTotal);
  const pendingTotal = Math.max(0, totalLogged - paidTotal);

  if(STATE.tab==='summary'){
    title.textContent='Executive Summary';
    sub.textContent='Overall expense, paid vs pending, and category donuts';
    const gstSum = matIn.filter(r=>String(r[11]).toLowerCase()==='gst'||num(r[7])>0).reduce((s,r)=>s+num(r[8]),0)
      + exp.filter(r=>String(r[8]).toLowerCase()==='gst'||num(r[4])>0).reduce((s,r)=>s+num(r[5]),0);
    const nonGstSum = Math.max(0, totalLogged - gstSum);

    el.innerHTML = `
      <div class="grid3">
        <div class="kpi total"><small>Overall Total Expense</small><strong>${fmt(totalLogged)}</strong></div>
        <div class="kpi paid"><small>Overall Paid</small><strong>${fmt(paidTotal)}</strong></div>
        <div class="kpi pend"><small>Overall Pending</small><strong>${fmt(pendingTotal)}</strong></div>
      </div>
      ${donutCard('', 'OVERALL', 'Paid', paidTotal, '#167a58', 'Pending', pendingTotal, '#c43b4b', true)}
      <div class="donut-grid">
        ${donutCard('Material Payment', 'MAT', 'Paid', matPaid, '#167a58', 'Pending', matPend, '#c43b4b')}
        ${donutCard('Vendors', 'VEND', 'Paid', matPaid, '#2563eb', 'Pending', matPend, '#e07a35')}
        ${donutCard('Contractors', 'CONT', 'Paid', contPaid, '#2563eb', 'Pending', contPend, '#e04f35')}
        ${donutCard('GST Bills', 'GST', 'GST Bill', gstSum, '#0f8a8a', 'Without GST', nonGstSum, '#94a3b8')}
        ${donutCard('Sales', 'SALES', 'Paid', salesPaid, '#2563eb', 'Pending', salesPend, '#e07a35')}
        ${donutCard('Legal', 'LEGAL', 'Paid', legalPaid, '#7c3aed', 'Pending', legalPend, '#e13b67')}
        ${donutCard('Miscellaneous', 'MISC', 'Paid', miscPaid, '#167a58', 'Pending', miscPend, '#d97706')}
      </div>`;
    return;
  }
  if(STATE.tab==='materials'){
    title.textContent='Materials (IN / OUT)'; sub.textContent='Stock inward, outward consumption, and supplier bills';
    el.innerHTML = '<h3>Stock In</h3>' + makeTable(['Date','Material','Qty','Unit','Rate','Total','Vendor','GST','Notes'], matIn.map(r=>[r[0],r[1],r[2],r[3],r[4],fmt(r[8]),r[9],r[11]||'Non-GST',r[12]]))
      + '<h3>Stock Out</h3>' + makeTable(['Date','Material','Qty','Work Area','Supervisor','Notes'], matOut);
    return;
  }
  if(STATE.tab==='vendors'){ title.textContent='Vendors'; sub.textContent='Vendor payments & references'; el.innerHTML = makeTable(['Date','Vendor','Amount','Mode','Ref','GST','Notes'], pay); return; }
  if(STATE.tab==='contractors'){ title.textContent='Contractors'; sub.textContent='Contractor ledger entries'; el.innerHTML = makeTable(['Date','Contractor','Work Area','Type','Amount','Mode','Ref','Notes'], cont); return; }
  if(STATE.tab==='gst'){
    title.textContent='GST vs Non-GST Bills'; sub.textContent='Segregated tax visibility across materials & expenses';
    const list = [
      ...matIn.map(r=>[r[0],'Material_In',r[1],r[9],r[11]||(num(r[7])>0?'GST':'Non-GST'),fmt(r[7]),fmt(r[8])]),
      ...exp.map(r=>[r[0],'Expense',r[1],r[6],r[8]||(num(r[4])>0?'GST':'Non-GST'),fmt(r[4]),fmt(r[5])])
    ];
    el.innerHTML = makeTable(['Date','Source','Item/Category','Party','GST Type','GST Amt','Total'], list); return;
  }
  if(STATE.tab==='sales'){
    title.textContent='Sales'; sub.textContent='Sales & brokerage related expenses';
    el.innerHTML = makeTable(['Date','Category','Description','Total','Party','Status','Notes'], exp.filter(isSales)); return;
  }
  if(STATE.tab==='legal'){
    title.textContent='Legal'; sub.textContent='Legal fees, RERA, agreements, and notes';
    el.innerHTML = makeTable(['Date','Category','Description','Total','Party','Status','Notes'], exp.filter(isLegal)); return;
  }
  title.textContent='Miscellaneous'; sub.textContent='Other site & office expenses';
  el.innerHTML = makeTable(['Date','Category','Description','Total','Party','Status','Notes'], exp.filter(r=>!isSales(r)&&!isLegal(r)));
}

async function loadErp(){
  const res = await fetch('/api/erp/data');
  if(res.status === 401){ document.getElementById('loginView').style.display='block'; return; }
  showApp();
  const badge = document.getElementById('statusBadge');
  badge.textContent = 'Syncing...';
  const json = await res.json();
  STATE.data = json.data || {};
  STATE.summary = json.summary || {};
  badge.textContent = 'Live ✓';
  render();
}
if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('/sw.js').catch(() => {});
}
loadErp();
</script>
</body>
</html>"""
