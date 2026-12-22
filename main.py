import hashlib
import hmac
import os
import re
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
        "Material_In": [["Date", "Material", "Qty", "Unit", "Rate", "Base_Amount", "GST_Pct", "GST_Amount", "Total_Amount", "Supplier_Or_Party", "Bill_No", "Photo_Link", "GST_Type", "Description"]],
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
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
            resp = await client.post(ERP_SHEET_WEBHOOK_URL, json=payload)
            return resp.json()
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def _append_cache(parsed: dict[str, Any], raw: str) -> None:
    now = datetime.utcnow().isoformat() + "Z"
    etype = str(parsed.get("type", "")).upper().strip()
    data = ERP_CACHE["data"]

    if etype == "IN":
        qty = float(parsed.get("qty") or 0)
        rate = float(parsed.get("rate") or 0)
        gst_pct = float(parsed.get("gst_pct") or 0)
        base = float(parsed.get("base_amount") or parsed.get("amount") or (qty * rate))
        gst_amt = float(parsed.get("gst_amount") if parsed.get("gst_amount") is not None else round(base * (gst_pct / 100.0), 2))
        total = float(parsed.get("total_amount") if parsed.get("total_amount") is not None else round(base + gst_amt, 2))
        gst_type = parsed.get("gst_type") or ("GST" if gst_pct > 0 else "Non-GST")
        desc = parsed.get("description") or raw
        photo_url = str(parsed.get("photo_url") or parsed.get("bill_no") or "").strip()
        data["Material_In"].append([
            now, parsed.get("material") or "Material", qty, parsed.get("unit") or "Nos",
            rate, base, gst_pct / 100.0, gst_amt, total,
            parsed.get("supplier_or_party") or "", parsed.get("bill_no") or "",
            photo_url, gst_type, desc,
        ])
        if parsed.get("auto_out") and qty > 0:
            data["Material_Out"].append([
                now, parsed.get("material") or "Material", qty,
                parsed.get("work_area") or "Site", "Auto",
                f"Direct Use / Consumed ({desc})",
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
        desc = str(parsed.get("description") or raw)
        is_final = bool(re.search(r"\b(final|complete|completed|full|settle|settled|done|closed)\b", desc.lower()))
        entry_type = parsed.get("entry_type") or ("Final Payment" if is_final else "Advance")
        data["Contractor_Ledger"].append([
            now, parsed.get("supplier_or_party") or "Contractor", parsed.get("work_area") or "Site",
            entry_type, float(parsed.get("amount") or 0),
            parsed.get("mode") or "UPI", parsed.get("ref_no") or "", desc,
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


def _delete_cache_row(sheet: str, row_index_1based: int) -> bool:
    rows = ERP_CACHE.get("data", {}).get(sheet)
    if not isinstance(rows, list) or len(rows) <= 1:
        return False
    idx = row_index_1based - 1
    if 1 <= idx < len(rows):
        rows.pop(idx)
        return True
    return False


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


@app.post("/api/erp/upload-bill")
async def erp_upload_bill(request: Request):
    if not _is_authed(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    body = await request.json()
    res = await _post_sheet({
        "action": "upload_bill",
        "file_name": body.get("file_name") or "bill.jpg",
        "mime_type": body.get("mime_type") or "image/jpeg",
        "base64": body.get("base64") or "",
    })
    return JSONResponse(res)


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


@app.post("/api/erp/delete")
async def erp_delete(request: Request):
    if not _is_authed(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    body = await request.json()
    sheet = str(body.get("sheet") or "").strip()
    row_index = int(body.get("row_index") or 0)
    row_data = body.get("row_data")
    allowed_sheets = {"Material_In", "Material_Out", "Vendor_Payments", "Other_Expenses", "Contractor_Ledger"}
    if sheet not in allowed_sheets or row_index < 2:
        return JSONResponse({"status": "error", "message": "Invalid sheet or row_index"}, status_code=400)
    removed = _delete_cache_row(sheet, row_index)
    sheet_res = await _post_sheet({"action": "delete_row", "sheet": sheet, "row_index": row_index, "row_data": row_data})
    return {"status": "ok", "cache_removed": removed, "sheet": sheet_res}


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
  .grid3{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin-top:12px}
  .grid4{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin-top:12px}
  .kpi{border-radius:14px;padding:16px;color:#fff}
  .kpi.total{background:#182436}.kpi.paid{background:#167a58}.kpi.pend{background:#a62639}.kpi.adv{background:#2563eb}
  .kpi small{opacity:.9;display:block;font-size:12px}.kpi strong{font-size:25px;display:block;margin-top:6px}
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
  .tbl-wrap{overflow-x:auto;margin-top:10px}
  table{width:100%;border-collapse:collapse;font-size:13px;background:#fff;border-radius:10px;overflow:hidden}
  th,td{padding:9px 10px;border-bottom:1px solid #ece6dc;text-align:left;white-space:nowrap}
  th{background:#faf6ef;color:#4a3f35;position:sticky;top:0}
  .btn{border:0;border-radius:10px;padding:9px 14px;font-weight:700;cursor:pointer}
  .btn-gold{background:var(--gold);color:#1b1817}.btn-dark{background:var(--maroon);color:#fff}
  .btn-del{background:#fee2e2;color:#991b1b;padding:5px 10px;border-radius:8px;font-size:12px;font-weight:700;cursor:pointer;border:1px solid #fca5a5}
  .btn-mini{background:#2d090b;color:#f3d28a;border:0;border-radius:7px;padding:4px 8px;font-size:11px;font-weight:700;cursor:pointer;margin-right:4px}
  .btn-mini.alt{background:#e0f2fe;color:#0369a1;border:1px solid #7dd3fc}
  .party-btn{background:none;border:0;padding:0;color:#1b1817;font-weight:700;cursor:pointer;text-decoration:underline;text-underline-offset:2px}
  .hist-row td{background:#faf6ef;padding:10px 12px;white-space:normal}
  .hist-box{border:1px solid #dfd6c7;border-radius:10px;background:#fff;padding:8px 10px}
  .badge{display:inline-block;padding:4px 10px;border-radius:999px;background:#2d090b;color:#f3d28a;font-size:12px;font-weight:700}
  .pill-ok{display:inline-block;padding:3px 9px;border-radius:999px;background:#dcfce7;color:#166534;font-size:11px;font-weight:700}
  .pill-low{display:inline-block;padding:3px 9px;border-radius:999px;background:#fee2e2;color:#991b1b;font-size:11px;font-weight:700}
  .modal-bg{position:fixed;inset:0;background:rgba(0,0,0,.55);display:none;align-items:center;justify-content:center;padding:16px;z-index:20}
  .modal{background:#fff;border-radius:16px;padding:18px;width:100%;max-width:440px;max-height:92vh;overflow-y:auto}
  .modal input,.modal select,.modal textarea,.login-box input{width:100%;padding:10px;margin:6px 0 10px;border:1px solid #d6cec0;border-radius:8px}
  a.bill-link{color:#1d4ed8;font-weight:700;text-decoration:none}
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
    <h3 id="modalTitle" style="margin-top:0">New ERP Entry</h3>
    <select id="eType" onchange="toggleInMode()">
      <option value="IN">IN — Material Stock In</option>
      <option value="OUT">OUT — Material Stock Out</option>
      <option value="PAY">PAY — Vendor Payment</option>
      <option value="CONT">CONT — Contractor Ledger</option>
      <option value="EXP">EXP — Expense (Sales / Legal / Misc)</option>
    </select>
    <select id="eInMode">
      <option value="stock">Stock (Keep in Inventory)</option>
      <option value="use">Direct Use (Consumed — Balance 0)</option>
    </select>
    <input id="eParty" placeholder="Material / Work Area / Category"/>
    <input id="eVendor" placeholder="Vendor / Contractor / Party Name"/>
    <input id="eIssuedTo" placeholder="Issued To / Contractor (कोणाला दिलंय)" style="display:none"/>
    <label style="font-size:12px;color:#4a3f35;font-weight:700">Bill / Receipt / Cheque Photo (optional)</label>
    <input id="eBillPhoto" type="file" accept="image/*,application/pdf"/>

    <div id="ePayFields" style="display:none;background:#faf6ef;border:1px solid #dfd6c7;border-radius:10px;padding:10px;margin:6px 0 10px">
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
        <select id="ePayStage">
          <option value="Advance">Advance</option>
          <option value="Final Payment">Final Payment</option>
          <option value="Bill">Bill / Payable</option>
        </select>
        <select id="ePayMode" onchange="togglePayRef()">
          <option value="UPI">UPI</option>
          <option value="Cheque">Cheque</option>
          <option value="Cash">Cash</option>
          <option value="NEFT/RTGS">NEFT / RTGS</option>
        </select>
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:6px">
        <input id="eTotalPayable" type="number" step="any" placeholder="Total Payable / Deal ₹"/>
        <input id="eRefOrUpi" placeholder="UPI ID / Cheque No. / Ref"/>
      </div>
    </div>

    <div id="eExpFields" style="display:none;background:#faf6ef;border:1px solid #dfd6c7;border-radius:10px;padding:10px;margin:6px 0 10px">
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
        <select id="eExpBucket">
          <option value="Miscellaneous">Miscellaneous</option>
          <option value="Sales">Sales / Brokerage</option>
          <option value="Legal">Legal / RERA</option>
        </select>
        <select id="eExpStatus">
          <option value="Paid">Paid</option>
          <option value="Pending">Pending</option>
        </select>
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:6px">
        <select id="eExpMode">
          <option value="UPI">UPI</option>
          <option value="Cheque">Cheque</option>
          <option value="Cash">Cash</option>
          <option value="NEFT/RTGS">NEFT / RTGS</option>
        </select>
        <input id="eExpRef" placeholder="UTR / Cheque / Receipt Ref"/>
      </div>
    </div>

    <div id="eMatRow" style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px">
      <input id="eQtyOrAmt" type="number" step="any" placeholder="Qty or Amount"/>
      <select id="eUnit">
        <option value="Nos">Nos</option>
        <option value="Bags">Bags</option>
        <option value="Kg">Kg</option>
        <option value="MT">MT</option>
        <option value="Brass">Brass</option>
        <option value="m³">m³</option>
        <option value="Cum">Cum</option>
        <option value="RMT">RMT</option>
        <option value="Sq.Ft">Sq.Ft</option>
        <option value="Sq.M">Sq.M</option>
        <option value="Litre">Litre</option>
        <option value="Box">Box</option>
        <option value="Bundle">Bundle</option>
        <option value="Trip">Trip</option>
      </select>
      <input id="eRateOrMode" placeholder="Rate (IN) or Area"/>
    </div>
    <div id="eGstRow" style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
      <select id="eGst" onchange="document.getElementById('eGstPct').value = this.value==='GST' ? 18 : 0">
        <option value="Non-GST">Non-GST</option>
        <option value="GST">GST</option>
      </select>
      <input id="eGstPct" type="number" step="any" value="0" placeholder="GST % (e.g. 12, 18)"/>
    </div>
    <textarea id="eNotes" rows="2" placeholder="Description / Notes"></textarea>
    <div style="display:flex;gap:8px;justify-content:flex-end">
      <button class="btn" onclick="closeModal()">Cancel</button>
      <button class="btn btn-dark" id="saveBtn" onclick="submitEntry()">Save</button>
    </div>
  </div>
</div>

<script>
let STATE = { data:{}, summary:{}, tab:'summary', openHistKey:'' };
const fmt = n => '₹' + Number(n || 0).toLocaleString('en-IN', {maximumFractionDigits:0});
const num = v => { const n = Number(v); return isNaN(n) ? 0 : n; };
const esc = s => String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));

function fmtDateIST(val){
  const s = String(val || '').trim();
  if (!s) return '';
  const d = new Date(s);
  if (isNaN(d.getTime())) return s;
  return d.toLocaleString('en-IN', {
    timeZone: 'Asia/Kolkata',
    day: '2-digit',
    month: 'short',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    hour12: true
  });
}

function extractUrl(text){
  const m = String(text || '').match(/https?:\/\/\S+/i);
  return m ? m[0] : '';
}

function pickMatBillUrl(r){
  if(!Array.isArray(r)) return '';
  for(const v of [r[11], r[10]]){
    const s = String(v || '').trim();
    if(/^https?:\/\//i.test(s)) return s;
  }
  return '';
}

function pickMatGstType(r){
  if(!Array.isArray(r)) return 'Non-GST';
  const v12 = String(r[12] || '').trim();
  if(/^(gst|non-gst)$/i.test(v12)) return v12;
  const v11 = String(r[11] || '').trim();
  if(/^(gst|non-gst)$/i.test(v11)) return v11;
  return num(r[7]) > 0 ? 'GST' : 'Non-GST';
}

function pickMatNotes(r){
  if(!Array.isArray(r)) return '';
  return String(r[13] || r[12] || '');
}

function billCell(val){
  const s = extractUrl(val) || String(val || '').trim();
  if (/^https?:\/\//i.test(s)) {
    return `<a class="bill-link" href="${esc(s)}" target="_blank" rel="noopener">View Bill</a>`;
  }
  return esc(s);
}

function normalizeMatKey(name){
  const s = String(name || 'material').trim().toLowerCase();
  if (/^do(a|o)rs?$/.test(s)) return 'door';
  return s;
}

function fmtGstPct(val){
  const n = num(val);
  if (n <= 0) return '0%';
  const pct = n <= 1 ? n * 100 : n;
  return (Math.round(pct * 10) / 10) + '%';
}

function togglePayRef(){
  const mode = document.getElementById('ePayMode').value;
  const refInp = document.getElementById('eRefOrUpi');
  if (mode === 'Cheque') refInp.placeholder = 'Cheque No. & Bank';
  else if (mode === 'UPI') refInp.placeholder = 'UPI ID / UTR Ref';
  else if (mode === 'Cash') refInp.placeholder = 'Receiver / Voucher No.';
  else refInp.placeholder = 'NEFT / RTGS UTR No.';
}

function toggleInMode(){
  const t = document.getElementById('eType').value;
  const isMatIn = t === 'IN';
  const isMatOut = t === 'OUT';
  const isPayOrCont = (t === 'PAY' || t === 'CONT');
  const isExp = t === 'EXP';

  document.getElementById('eInMode').style.display = isMatIn ? 'block' : 'none';
  document.getElementById('ePayFields').style.display = isPayOrCont ? 'block' : 'none';
  document.getElementById('eExpFields').style.display = isExp ? 'block' : 'none';

  document.getElementById('eUnit').style.display = (isMatIn || isMatOut) ? 'block' : 'none';
  document.getElementById('eRateOrMode').style.display = (isMatIn || isMatOut) ? 'block' : 'none';
  document.getElementById('eGstRow').style.display = (isMatIn || isExp) ? 'grid' : 'none';

  const partyInp = document.getElementById('eParty');
  const vendorInp = document.getElementById('eVendor');
  const issuedInp = document.getElementById('eIssuedTo');
  const areaInp = document.getElementById('eRateOrMode');
  const qtyInp = document.getElementById('eQtyOrAmt');

  issuedInp.style.display = isMatOut ? 'block' : 'none';
  vendorInp.style.display = isMatOut ? 'none' : 'block';

  if (isMatOut) {
    partyInp.placeholder = 'Material (e.g. Cement, Steel)';
    issuedInp.placeholder = 'Issued To / Contractor (कोणाला दिलंय)';
    areaInp.placeholder = 'Area / Slab / Wing (कुठे वापरलंय)';
    qtyInp.placeholder = 'Qty Out';
  } else if (isPayOrCont) {
    partyInp.placeholder = 'Work / Purpose (optional)';
    vendorInp.placeholder = 'Vendor / Contractor Name';
    qtyInp.placeholder = 'Paying Now ₹';
    togglePayRef();
  } else if (isExp) {
    partyInp.placeholder = 'Expense Head / Item';
    vendorInp.placeholder = 'Party / Broker / Advocate';
    qtyInp.placeholder = 'Expense Amount ₹';
  } else {
    partyInp.placeholder = 'Material (e.g. Cement, RMC)';
    vendorInp.placeholder = 'Vendor / Supplier Name';
    areaInp.placeholder = 'Rate (IN)';
    qtyInp.placeholder = 'Qty In';
  }
}

function rowsWithIdx(name){
  const arr = STATE.data[name] || [];
  const out = [];
  for(let i=1;i<arr.length;i++){
    const r = arr[i];
    if(Array.isArray(r) && r.some(c => c !== '' && c !== null && c !== undefined)){
      out.push({ row_index: i + 1, r });
    }
  }
  return out.reverse();
}

document.querySelectorAll('.tab[data-tab]').forEach(btn => {
  btn.onclick = () => {
    document.querySelectorAll('.tab[data-tab]').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    STATE.tab = btn.dataset.tab;
    STATE.openHistKey = '';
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

function openModal(preset){
  document.getElementById('modalTitle').textContent = (preset && preset.title) || 'New ERP Entry';
  document.getElementById('eType').value = (preset && preset.type) || 'IN';
  toggleInMode();
  document.getElementById('eParty').value = (preset && preset.party) || '';
  document.getElementById('eVendor').value = (preset && preset.vendor) || '';
  document.getElementById('eQtyOrAmt').value = '';
  document.getElementById('eTotalPayable').value = '';
  document.getElementById('eRefOrUpi').value = '';
  document.getElementById('eExpRef').value = '';
  document.getElementById('eNotes').value = '';
  if (preset && preset.stage) document.getElementById('ePayStage').value = preset.stage;
  if (preset && preset.bucket) document.getElementById('eExpBucket').value = preset.bucket;
  if (preset && preset.status) document.getElementById('eExpStatus').value = preset.status;
  document.getElementById('modalBg').style.display='flex';
}
function closeModal(){ document.getElementById('modalBg').style.display='none'; }

function quickPartyEntry(mode, partyName, stageOrBucket){
  if (mode === 'CONT') {
    openModal({
      title: `Contractor Entry — ${partyName}`,
      type: 'CONT',
      vendor: partyName,
      stage: stageOrBucket || 'Bill'
    });
  } else if (mode === 'PAY') {
    openModal({
      title: `Vendor Payment — ${partyName}`,
      type: 'PAY',
      vendor: partyName,
      stage: stageOrBucket || 'Advance'
    });
  } else if (mode === 'EXP') {
    openModal({
      title: `Expense Entry — ${partyName}`,
      type: 'EXP',
      party: partyName,
      bucket: stageOrBucket || 'Miscellaneous',
      status: 'Paid'
    });
  }
}

function toggleHistory(key){
  STATE.openHistKey = STATE.openHistKey === key ? '' : key;
  render();
}

async function uploadBillPhotoIfAny(){
  const inp = document.getElementById('eBillPhoto');
  const file = inp && inp.files && inp.files[0];
  if(!file) return '';
  const base64 = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || '').split(',')[1] || '');
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });
  const res = await fetch('/api/erp/upload-bill', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ file_name: file.name, mime_type: file.type || 'image/jpeg', base64 })
  });
  const data = await res.json();
  return data.url || '';
}

async function submitEntry(){
  const saveBtn = document.getElementById('saveBtn');
  saveBtn.disabled = true;
  saveBtn.textContent = 'Saving...';
  try {
    const type = document.getElementById('eType').value;
    const inMode = document.getElementById('eInMode').value || 'stock';
    const party = document.getElementById('eParty').value.trim();
    const vendor = document.getElementById('eVendor').value.trim();
    const issuedTo = document.getElementById('eIssuedTo').value.trim();
    const val = num(document.getElementById('eQtyOrAmt').value);
    const unit = document.getElementById('eUnit').value || 'Nos';
    const extra = document.getElementById('eRateOrMode').value.trim();
    const gst_type = document.getElementById('eGst').value;
    const gst_pct = gst_type === 'GST' ? num(document.getElementById('eGstPct').value || 18) : 0;
    let description = document.getElementById('eNotes').value.trim();

    const billUrl = await uploadBillPhotoIfAny();
    const baseParsed = { type, unit, gst_type, gst_pct, bill_no: billUrl, photo_url: billUrl };

    if(type==='IN'){
      const parsed = { ...baseParsed };
      parsed.material = party;
      parsed.qty = val;
      parsed.rate = num(extra);
      parsed.base_amount = Math.round(parsed.qty * parsed.rate * 100) / 100;
      parsed.gst_amount = Math.round(parsed.base_amount * (gst_pct / 100) * 100) / 100;
      parsed.total_amount = Math.round((parsed.base_amount + parsed.gst_amount) * 100) / 100;
      parsed.supplier_or_party = vendor;
      parsed.stock_mode = inMode;
      parsed.auto_out = inMode === 'use';
      if (inMode === 'use') {
        description = (description ? description + ' ' : '') + '[DIRECT_USE]';
      }
      parsed.description = description;
      await fetch('/api/erp/entry', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({raw:`${type} ${party} ${val} ${unit} ${vendor}`, parsed})});
    }
    else if(type==='OUT'){
      const parsed = { ...baseParsed };
      const area = extra || 'Site';
      parsed.material = party;
      parsed.qty = val;
      parsed.work_area = area;
      parsed.supervisor = issuedTo;
      const bits = [
        area ? `Area: ${area}` : '',
        issuedTo ? `Issued To: ${issuedTo}` : '',
        description
      ].filter(Boolean);
      parsed.description = bits.join(' | ');
      await fetch('/api/erp/entry', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({raw:`${type} ${party} ${val} ${unit} ${vendor}`, parsed})});
    }
    else if(type==='PAY' || type==='CONT'){
      const stage = document.getElementById('ePayStage').value;
      const mode = document.getElementById('ePayMode').value;
      const totalPayable = num(document.getElementById('eTotalPayable').value);
      const refNo = document.getElementById('eRefOrUpi').value.trim();
      const supplierOrParty = vendor || party;
      const workArea = party || 'Site';
      const noteBits = [
        mode ? `Mode: ${mode}` : '',
        refNo ? `Ref: ${refNo}` : '',
        totalPayable > 0 ? `Total Payable: ₹${totalPayable}` : '',
        billUrl ? `Photo: ${billUrl}` : ''
      ].filter(Boolean);
      const baseDesc = [description, noteBits.join(' | ')].filter(Boolean).join(' — ');

      if (type === 'CONT' && stage === 'Bill') {
        if (totalPayable > 0) {
          const billParsed = {
            ...baseParsed,
            type: 'CONT',
            supplier_or_party: supplierOrParty,
            work_area: workArea,
            amount: totalPayable,
            mode,
            ref_no: refNo,
            entry_type: 'Bill',
            description: [`[Bill]`, baseDesc].filter(Boolean).join(' — ')
          };
          await fetch('/api/erp/entry', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({raw:`CONT BILL ${supplierOrParty} ${totalPayable}`, parsed: billParsed})});
        }
        if (val > 0) {
          const payParsed = {
            ...baseParsed,
            type: 'CONT',
            supplier_or_party: supplierOrParty,
            work_area: workArea,
            amount: val,
            mode,
            ref_no: refNo,
            entry_type: 'Advance',
            description: [`[Advance / Paying Now]`, baseDesc].filter(Boolean).join(' — ')
          };
          await fetch('/api/erp/entry', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({raw:`CONT PAY ${supplierOrParty} ${val}`, parsed: payParsed})});
        }
      } else {
        const parsed = {
          ...baseParsed,
          supplier_or_party: supplierOrParty,
          work_area: workArea,
          amount: val,
          mode,
          ref_no: refNo,
          entry_type: stage,
          description: [`[${stage}]`, baseDesc].filter(Boolean).join(' — ')
        };
        await fetch('/api/erp/entry', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({raw:`${type} ${party} ${val} ${unit} ${vendor}`, parsed})});
      }
    }
    else {
      const parsed = { ...baseParsed };
      const bucket = document.getElementById('eExpBucket').value;
      const status = document.getElementById('eExpStatus').value;
      const mode = document.getElementById('eExpMode').value;
      const refNo = document.getElementById('eExpRef').value.trim();
      parsed.category = party ? `${bucket} — ${party}` : bucket;
      parsed.amount = val;
      parsed.mode = mode;
      parsed.status = status;
      parsed.supplier_or_party = vendor;
      const noteBits = [
        `[${status}]`,
        `Mode: ${mode}`,
        refNo ? `Ref: ${refNo}` : '',
        billUrl ? `Photo: ${billUrl}` : ''
      ].filter(Boolean);
      parsed.description = [description, noteBits.join(' | ')].filter(Boolean).join(' — ');
      await fetch('/api/erp/entry', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({raw:`${type} ${party} ${val} ${unit} ${vendor}`, parsed})});
    }

    document.getElementById('eVendor').value = '';
    document.getElementById('eIssuedTo').value = '';
    document.getElementById('eTotalPayable').value = '';
    document.getElementById('eRefOrUpi').value = '';
    document.getElementById('eExpRef').value = '';
    document.getElementById('eBillPhoto').value = '';
    closeModal();
    await loadErp();
  } finally {
    saveBtn.disabled = false;
    saveBtn.textContent = 'Save';
  }
}

async function deleteRow(sheet, rowIndex){
  if(!confirm('Delete this entry?')) return;
  const badge = document.getElementById('statusBadge');
  badge.textContent = 'Deleting...';
  const rowObj = rowsWithIdx(sheet).find(x => x.row_index === rowIndex);
  await fetch('/api/erp/delete', {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({ sheet, row_index: rowIndex, row_data: rowObj ? rowObj.r : [] })
  });
  await loadErp();
}

function donutCard(title, centerTag, aLabel, aVal, aColor, bLabel, bVal, bColor, wide=false){
  const total = aVal + bVal;
  const rawPct = total > 0 ? (aVal / total) * 100 : 0;
  const pctText = total === 0 ? '0%' : (rawPct > 0 && rawPct < 1 ? rawPct.toFixed(1) + '%' : Math.round(rawPct) + '%');
  let deg = 0;
  if(total > 0 && aVal > 0){
    const exactDeg = (aVal / total) * 360;
    deg = bVal > 0 ? Math.max(8, Math.min(352, exactDeg)) : 360;
  }
  const ringBg = total > 0
    ? `conic-gradient(${aColor} 0deg ${deg}deg, ${bColor} ${deg}deg 360deg)`
    : `conic-gradient(#cbd5e1 0deg 360deg)`;
  const head = title ? `<h4>${esc(title)}</h4>` : '';
  return `<div class="${wide ? 'donut-wide' : 'dcard'}">
    ${head}
    <div class="ring" style="background:${ringBg}">
      <div class="ring-in"><b>${pctText}</b><span>${esc(centerTag)}</span></div>
    </div>
    <div class="dlegend">
      <div class="drow"><span><i class="dot" style="background:${aColor}"></i>${esc(aLabel)}</span><strong>${fmt(aVal)}</strong></div>
      <div class="drow"><span><i class="dot" style="background:${bColor}"></i>${esc(bLabel)}</span><strong>${fmt(bVal)}</strong></div>
    </div>
  </div>`;
}

function makeTable(headers, rowsData){
  if(!rowsData.length) return '<p style="color:#6b625b">No records found.</p>';
  return `<div class="tbl-wrap"><table><thead><tr>${headers.map(h=>`<th>${esc(h)}</th>`).join('')}</tr></thead><tbody>` +
    rowsData.map(item => {
      const cells = item.cells.map(c => `<td>${c ?? ''}</td>`).join('');
      const delBtn = item.deleteMeta
        ? `<td><button class="btn-del" onclick="deleteRow('${item.deleteMeta.sheet}', ${item.deleteMeta.row_index})">Delete</button></td>`
        : '';
      const mainTr = `<tr>${cells}${delBtn}</tr>`;
      const histTr = item.historyHtml
        ? `<tr class="hist-row"><td colspan="${headers.length + (item.deleteMeta ? 1 : 0)}">${item.historyHtml}</td></tr>`
        : '';
      return mainTr + histTr;
    }).join('') + '</tbody></table></div>';
}

function renderHistoryHtml(entries, cols){
  if (!entries || !entries.length) return '<div class="hist-box" style="color:#6b625b">No history entries found.</div>';
  const rowsHtml = entries.map(e => `
    <tr>
      <td>${esc(fmtDateIST(e.date))}</td>
      <td>${esc(e.label || '-')}</td>
      <td>${esc(e.type || '-')}</td>
      <td><strong>${fmt(e.amount)}</strong></td>
      <td>${esc(e.mode || '-')}</td>
      <td>${billCell(e.photo)}</td>
      <td>${esc(e.notes || '-')}</td>
      <td><button class="btn-del" onclick="deleteRow('${e.sheet}', ${e.row_index})">Delete</button></td>
    </tr>`).join('');
  return `<div class="hist-box">
    <div style="font-size:12px;font-weight:700;margin-bottom:6px;color:#2d090b">History (${entries.length} entries)</div>
    <div class="tbl-wrap" style="margin-top:0">
      <table><thead><tr><th>Date</th><th>Area / Item</th><th>Type</th><th>Amount</th><th>Mode</th><th>Photo</th><th>Notes</th><th>Action</th></tr></thead><tbody>${rowsHtml}</tbody></table>
    </div>
  </div>`;
}

function buildStockBalance(matInItems, matOutItems){
  const map = new Map();
  for(const it of matInItems){
    const label = String(it.r[1] || 'Material').trim();
    const k = normalizeMatKey(label);
    const metaText = label + ' ' + pickMatGstType(it.r) + ' ' + pickMatNotes(it.r);
    const isDirectUse = /\b(rmc|ready\s*mix|concrete\s*mix|direct_use|consumed)\b/i.test(metaText);
    const cur = map.get(k) || { name: label, unit: it.r[3] || 'Nos', inQty: 0, outQty: 0, directUseQty: 0 };
    const qty = num(it.r[2]);
    cur.inQty += qty;
    if (isDirectUse) cur.directUseQty += qty;
    if(it.r[3]) cur.unit = it.r[3];
    map.set(k, cur);
  }
  for(const it of matOutItems){
    const label = String(it.r[1] || 'Material').trim();
    const k = normalizeMatKey(label);
    const cur = map.get(k) || { name: label, unit: 'Nos', inQty: 0, outQty: 0, directUseQty: 0 };
    cur.outQty += num(it.r[2]);
    map.set(k, cur);
  }
  return Array.from(map.values()).map(m => {
    const effOut = Math.max(m.outQty, m.directUseQty);
    const bal = Math.max(0, m.inQty - effOut);
    const statusBadge = m.directUseQty >= m.inQty && m.inQty > 0
      ? '<span class="pill-ok">Consumed</span>'
      : (bal <= 0 ? '<span class="pill-low">Low / Out</span>' : '<span class="pill-ok">OK</span>');
    return {
      cells: [esc(m.name), m.inQty, effOut, `<strong>${bal}</strong>`, esc(m.unit), statusBadge]
    };
  });
}

function buildPartyLedger(billMap, payMap, historyMap, finalSet, mode){
  const names = new Set([...billMap.keys(), ...payMap.keys()]);
  const out = [];
  for(const k of names){
    const b = billMap.get(k) || { name: k, amt: 0 };
    const p = payMap.get(k) || { name: k, amt: 0 };
    const label = b.name || p.name || k;
    const billed = b.amt;
    const paid = p.amt;
    const pending = Math.max(0, billed - paid);
    const advance = Math.max(0, paid - billed);
    const isFinal = finalSet && finalSet.has(k);
    const status = isFinal
      ? '<span class="pill-ok">Paid / Completed</span>'
      : (pending > 0 ? '<span class="pill-low">Pending</span>'
        : (advance > 0 ? '<span class="pill-ok">Advance</span>' : '<span class="pill-ok">Paid</span>'));

    const histKey = `${mode}:${k}`;
    const safeName = esc(label).replace(/'/g, "\\'");
    const addStage = mode === 'CONT' ? 'Bill' : 'Advance';
    const actionsHtml = mode === 'EXP'
      ? `<button class="btn-mini" onclick="quickPartyEntry('EXP','${safeName}','${esc(STATE.tab === 'sales' ? 'Sales' : STATE.tab === 'legal' ? 'Legal' : 'Miscellaneous')}')">+ Entry</button>`
      : `<button class="btn-mini" onclick="quickPartyEntry('${mode}','${safeName}','${addStage}')">+ ${mode === 'CONT' ? 'Bill / Pay' : 'Pay'}</button>`
        + `<button class="btn-mini alt" onclick="toggleHistory('${histKey}')">${STATE.openHistKey === histKey ? 'Hide' : 'History'}</button>`;

    const historyHtml = STATE.openHistKey === histKey
      ? renderHistoryHtml(historyMap.get(k) || [])
      : '';

    out.push({
      cells: [
        `<button class="party-btn" onclick="toggleHistory('${histKey}')">${esc(label)}</button>`,
        fmt(billed), fmt(paid), fmt(pending), fmt(advance), status, actionsHtml
      ],
      historyHtml
    });
  }
  return out;
}

function render(){
  const el = document.getElementById('content');
  const title = document.getElementById('viewTitle');
  const sub = document.getElementById('viewSub');

  const matIn = rowsWithIdx('Material_In');
  const matOut = rowsWithIdx('Material_Out');
  const pay = rowsWithIdx('Vendor_Payments');
  const exp = rowsWithIdx('Other_Expenses');
  const cont = rowsWithIdx('Contractor_Ledger');

  const matTotal = matIn.reduce((s,x)=>s+num(x.r[8]),0);
  const matPaid = pay.reduce((s,x)=>s+num(x.r[2]),0);
  const matPend = Math.max(0, matTotal - matPaid);
  const matAdv = Math.max(0, matPaid - matTotal);

  const isContBill = r => /^bill$/i.test(String(r[3] || '').trim());
  const contBills = cont.filter(x=>isContBill(x.r)).reduce((s,x)=>s+num(x.r[4]),0);
  const contPaid = cont.filter(x=>!isContBill(x.r)).reduce((s,x)=>s+num(x.r[4]),0);
  const contPend = Math.max(0, contBills - contPaid);
  const contAdv = Math.max(0, contPaid - contBills);

  const isSales = r => /sale|broker|cp|marketing/i.test(String(r[1])+String(r[2]));
  const isLegal = r => /legal|rera|advocate|stamp/i.test(String(r[1]));
  const splitExp = list => {
    const paid = list.filter(x=>String(x.r[7]||'Paid').toLowerCase()==='paid').reduce((s,x)=>s+num(x.r[5]),0);
    const pend = list.filter(x=>String(x.r[7]||'Paid').toLowerCase()!=='paid').reduce((s,x)=>s+num(x.r[5]),0);
    return [paid, pend];
  };

  const salesItems = exp.filter(x=>isSales(x.r));
  const legalItems = exp.filter(x=>isLegal(x.r));
  const miscItems = exp.filter(x=>!isSales(x.r)&&!isLegal(x.r));

  const [salesPaid, salesPend] = splitExp(salesItems);
  const [legalPaid, legalPend] = splitExp(legalItems);
  const [miscPaid, miscPend] = splitExp(miscItems);

  const expTotal = exp.reduce((s,x)=>s+num(x.r[5]),0);
  const paidTotal = matPaid + contPaid + salesPaid + legalPaid + miscPaid;
  const totalLogged = STATE.summary.total_logged ?? (matTotal + contBills + expTotal);
  const pendingTotal = Math.max(0, totalLogged - paidTotal);

  if(STATE.tab==='summary'){
    title.textContent='Executive Summary';
    sub.textContent='Overall expense, paid vs pending, and category donuts';
    const gstSum = matIn.filter(x=>pickMatGstType(x.r).toLowerCase()==='gst'||num(x.r[7])>0).reduce((s,x)=>s+num(x.r[8]),0)
      + exp.filter(x=>String(x.r[8]).toLowerCase()==='gst'||num(x.r[4])>0).reduce((s,x)=>s+num(x.r[5]),0);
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
    title.textContent='Materials (Stock Balance, IN & OUT)';
    sub.textContent='Latest entries first · IST (UTC+5:30) · Base / GST % / GST Amt / Total breakdown';
    const stockRows = buildStockBalance(matIn, matOut);
    el.innerHTML = '<h3>Stock Balance (IN − OUT)</h3>'
      + makeTable(['Material','Total IN','Total OUT','Balance','Unit','Status'], stockRows)
      + '<h3>Stock In</h3>'
      + makeTable(['Date','Material','Qty','Unit','Rate','Base Amt','GST %','GST Amt','Total','Vendor','Bill','GST','Notes','Action'], matIn.map(x=>({
          cells:[esc(fmtDateIST(x.r[0])),`<strong>${esc(x.r[1])}</strong>`,x.r[2],esc(x.r[3]),x.r[4],fmt(x.r[5]),fmtGstPct(x.r[6]),fmt(x.r[7]),fmt(x.r[8]),esc(x.r[9]),billCell(pickMatBillUrl(x.r)),esc(pickMatGstType(x.r)),esc(pickMatNotes(x.r))],
          deleteMeta:{sheet:'Material_In', row_index:x.row_index}
        })))
      + '<h3>Stock Out</h3>'
      + makeTable(['Date','Material','Qty','Used Area','Issued To','Notes','Action'], matOut.map(x=>{
          const rawNotes = String(x.r[5] || '');
          const issued = String(x.r[4] || '').trim() || (rawNotes.match(/Issued To:\s*([^|]+)/i)?.[1]?.trim() || '-');
          const area = String(x.r[3] || '').trim() || (rawNotes.match(/Area:\s*([^|]+)/i)?.[1]?.trim() || 'Site');
          return {
            cells:[esc(fmtDateIST(x.r[0])),`<strong>${esc(x.r[1])}</strong>`,x.r[2],esc(area),esc(issued),esc(rawNotes)],
            deleteMeta:{sheet:'Material_Out', row_index:x.row_index}
          };
        }));
    return;
  }

  if(STATE.tab==='vendors'){
    title.textContent='Vendors (Billed, Paid, Pending & Advance)';
    sub.textContent='Click vendor name or History to expand entries below · Quick + Pay button per vendor';
    const billMap = new Map(), payMap = new Map(), histMap = new Map();
    const pushHist = (k, rec) => { const arr = histMap.get(k) || []; arr.push(rec); histMap.set(k, arr); };
    for(const x of matIn){
      const name = String(x.r[9] || 'Vendor').trim();
      const k = name.toLowerCase();
      const cur = billMap.get(k) || {name, amt:0};
      cur.amt += num(x.r[8]);
      billMap.set(k, cur);
      pushHist(k, { date:x.r[0], label:x.r[1], type:'Bill (IN)', amount:num(x.r[8]), mode:pickMatGstType(x.r), photo:pickMatBillUrl(x.r), notes:pickMatNotes(x.r), sheet:'Material_In', row_index:x.row_index });
    }
    for(const x of pay){
      const name = String(x.r[1] || 'Vendor').trim();
      const k = name.toLowerCase();
      const cur = payMap.get(k) || {name, amt:0};
      cur.amt += num(x.r[2]);
      payMap.set(k, cur);
      pushHist(k, { date:x.r[0], label:'Payment', type:x.r[3]||'Paid', amount:num(x.r[2]), mode:x.r[3], photo:x.r[6], notes:x.r[6], sheet:'Vendor_Payments', row_index:x.row_index });
    }
    el.innerHTML = `
      <div class="grid4">
        <div class="kpi total"><small>Total Billed</small><strong>${fmt(matTotal)}</strong></div>
        <div class="kpi paid"><small>Total Paid</small><strong>${fmt(matPaid)}</strong></div>
        <div class="kpi pend"><small>Pending</small><strong>${fmt(matPend)}</strong></div>
        <div class="kpi adv"><small>Advance</small><strong>${fmt(matAdv)}</strong></div>
      </div>`
      + '<h3>Vendor Ledger Summary</h3>'
      + makeTable(['Vendor','Billed','Paid','Pending','Advance','Status','Actions'], buildPartyLedger(billMap, payMap, histMap, null, 'PAY'))
      + '<h3>Payment Entries</h3>'
      + makeTable(['Date','Vendor','Amount','Mode','Ref','Photo','GST','Notes','Action'], pay.map(x=>({
          cells:[esc(fmtDateIST(x.r[0])),esc(x.r[1]),fmt(x.r[2]),esc(x.r[3]),esc(x.r[4]),billCell(x.r[6]),esc(x.r[5]),esc(x.r[6])],
          deleteMeta:{sheet:'Vendor_Payments', row_index:x.row_index}
        })));
    return;
  }

  if(STATE.tab==='contractors'){
    title.textContent='Contractors (Bills, Advance, Pending & Paid)';
    sub.textContent='Click contractor name or History to expand entries below · Quick + Bill / Pay per contractor';
    const billMap = new Map(), payMap = new Map(), finalSet = new Set(), histMap = new Map();
    const pushHist = (k, rec) => { const arr = histMap.get(k) || []; arr.push(rec); histMap.set(k, arr); };
    for(const x of cont){
      const name = String(x.r[1] || 'Contractor').trim();
      const k = name.toLowerCase();
      const entryType = String(x.r[3] || '');
      const notes = String(x.r[7] || '');
      const amt = num(x.r[4]);
      if (/\b(final|complete|completed|full|settle|settled|done|closed)\b/i.test(entryType + ' ' + notes)) {
        finalSet.add(k);
      }
      const targetMap = isContBill(x.r) ? billMap : payMap;
      const cur = targetMap.get(k) || {name, amt:0};
      cur.amt += amt;
      targetMap.set(k, cur);
      pushHist(k, { date:x.r[0], label:x.r[2], type:entryType, amount:amt, mode:x.r[5], photo:x.r[7], notes, sheet:'Contractor_Ledger', row_index:x.row_index });
    }
    el.innerHTML = `
      <div class="grid4">
        <div class="kpi total"><small>Total Bills</small><strong>${fmt(contBills)}</strong></div>
        <div class="kpi paid"><small>Paid / Advance</small><strong>${fmt(contPaid)}</strong></div>
        <div class="kpi pend"><small>Pending</small><strong>${fmt(contPend)}</strong></div>
        <div class="kpi adv"><small>Advance Excess</small><strong>${fmt(contAdv)}</strong></div>
      </div>`
      + '<h3>Contractor Ledger Summary</h3>'
      + makeTable(['Contractor','Bills','Paid / Advance','Pending','Advance','Status','Actions'], buildPartyLedger(billMap, payMap, histMap, finalSet, 'CONT'))
      + '<h3>Ledger Entries</h3>'
      + makeTable(['Date','Contractor','Work Area','Type','Amount','Mode','Ref','Photo','Notes','Action'], cont.map(x=>({
          cells:[esc(fmtDateIST(x.r[0])),esc(x.r[1]),esc(x.r[2]),esc(x.r[3]),fmt(x.r[4]),esc(x.r[5]),esc(x.r[6]),billCell(x.r[7]),esc(x.r[7])],
          deleteMeta:{sheet:'Contractor_Ledger', row_index:x.row_index}
        })));
    return;
  }

  if(STATE.tab==='gst'){
    title.textContent='GST vs Non-GST Bills'; sub.textContent='Latest entries first · IST (UTC+5:30) · Base amount, GST %, GST amount, and Total breakdown';
    const list = [
      ...matIn.map(x=>({cells:[esc(fmtDateIST(x.r[0])),'Material_In',esc(x.r[1]),esc(x.r[9]),billCell(pickMatBillUrl(x.r)),esc(pickMatGstType(x.r)),fmt(x.r[5]),fmtGstPct(x.r[6]),fmt(x.r[7]),fmt(x.r[8])], deleteMeta:{sheet:'Material_In', row_index:x.row_index}})),
      ...exp.map(x=>({cells:[esc(fmtDateIST(x.r[0])),'Expense',esc(x.r[1]),esc(x.r[6]),billCell(x.r[9]),esc(x.r[8]||(num(x.r[4])>0?'GST':'Non-GST')),fmt(x.r[3]),'-',fmt(x.r[4]),fmt(x.r[5])], deleteMeta:{sheet:'Other_Expenses', row_index:x.row_index}}))
    ];
    el.innerHTML = makeTable(['Date','Source','Item/Category','Party','Bill','GST Type','Base Amt','GST %','GST Amt','Total','Action'], list);
    return;
  }

  const expTabMap = {
    sales: ['Sales', 'Sales & brokerage related expenses', salesItems, 'Sales'],
    legal: ['Legal', 'Legal fees, RERA, agreements, and notes', legalItems, 'Legal'],
    misc: ['Miscellaneous', 'Other site & office expenses', miscItems, 'Miscellaneous'],
  };
  const [t, s, items, bucketName] = expTabMap[STATE.tab];
  title.textContent = t;
  sub.textContent = s + ' · IST (UTC+5:30)';

  const expTotalTab = items.reduce((sum,x)=>sum+num(x.r[5]),0);
  const expPaidTab = items.filter(x=>String(x.r[7]||'Paid').toLowerCase()==='paid').reduce((sum,x)=>sum+num(x.r[5]),0);
  const expPendTab = Math.max(0, expTotalTab - expPaidTab);

  const billMap = new Map(), payMap = new Map(), histMap = new Map();
  for(const x of items){
    const party = String(x.r[6] || x.r[1] || bucketName).trim();
    const k = party.toLowerCase();
    const amt = num(x.r[5]);
    const isPaid = String(x.r[7]||'Paid').toLowerCase() === 'paid';
    const bCur = billMap.get(k) || {name:party, amt:0};
    bCur.amt += amt;
    billMap.set(k, bCur);
    if (isPaid) {
      const pCur = payMap.get(k) || {name:party, amt:0};
      pCur.amt += amt;
      payMap.set(k, pCur);
    }
    const hArr = histMap.get(k) || [];
    hArr.push({ date:x.r[0], label:x.r[1], type:x.r[7]||'Paid', amount:amt, mode:x.r[8]||'Non-GST', photo:x.r[9], notes:x.r[2], sheet:'Other_Expenses', row_index:x.row_index });
    histMap.set(k, hArr);
  }

  el.innerHTML = `
    <div class="grid4">
      <div class="kpi total"><small>Total ${t}</small><strong>${fmt(expTotalTab)}</strong></div>
      <div class="kpi paid"><small>Paid</small><strong>${fmt(expPaidTab)}</strong></div>
      <div class="kpi pend"><small>Pending</small><strong>${fmt(expPendTab)}</strong></div>
      <div class="kpi adv"><small>Advance Excess</small><strong>₹0</strong></div>
    </div>`
    + `<h3>${t} Ledger Summary</h3>`
    + makeTable(['Party / Head','Total','Paid','Pending','Advance','Status','Actions'], buildPartyLedger(billMap, payMap, histMap, null, 'EXP'))
    + `<h3>${t} Entries</h3>`
    + makeTable(['Date','Category','Description','Base Amt','GST Amt','Total','Party','Status','Photo','Notes','Action'], items.map(x=>({
        cells:[esc(fmtDateIST(x.r[0])),esc(x.r[1]),esc(x.r[2]),fmt(x.r[3]),fmt(x.r[4]),fmt(x.r[5]),esc(x.r[6]),esc(x.r[7]||'Paid'),billCell(x.r[9]),esc(x.r[9])],
        deleteMeta:{sheet:'Other_Expenses', row_index:x.row_index}
      })));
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
