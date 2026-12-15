"""SDR contact base — web UI (FastAPI + Jinja2 + SQLite)."""
import io, os, secrets, shutil
from fastapi import FastAPI, Request, Query, UploadFile, File, Depends, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPBasic, HTTPBasicCredentials
import db

app = FastAPI(title="Elit-Web · SDR база")
templates = Jinja2Templates(directory="templates")
if os.path.isdir("static"):
    app.mount("/static", StaticFiles(directory="static"), name="static")

# ============== AUTH ==============
security = HTTPBasic()
AUTH_USER = os.environ.get("SDR_USER", "admin")
AUTH_PASS = os.environ.get("SDR_PASS", "")

# HubSpot portal ID (visible in HubSpot URL when logged in). Set SDR_HUBSPOT_PORTAL env.
HUBSPOT_PORTAL = os.environ.get("SDR_HUBSPOT_PORTAL", "")
# Kommo subdomain (base: https://{KOMMO_SUBDOMAIN}.kommo.com/leads/detail/{id})
KOMMO_SUBDOMAIN = os.environ.get("SDR_KOMMO_SUBDOMAIN", "elitweb")

def auth(creds: HTTPBasicCredentials = Depends(security)):
    """HTTP Basic auth. Set SDR_USER + SDR_PASS env vars to enable.
    If SDR_PASS empty, auth is disabled (local dev)."""
    if not AUTH_PASS:
        return creds.username
    ok_user = secrets.compare_digest(creds.username, AUTH_USER)
    ok_pass = secrets.compare_digest(creds.password, AUTH_PASS)
    if not (ok_user and ok_pass):
        raise HTTPException(status_code=401, detail="Unauthorized",
                            headers={"WWW-Authenticate": "Basic"})
    return creds.username

# ============== SEARCH ==============
def build_query(params):
    """Build WHERE + params from filter dict."""
    where = []
    args = []
    q = (params.get("q") or "").strip()
    if q:
        # use FTS for text search when non-empty
        where.append("leads.id IN (SELECT rowid FROM leads_fts WHERE leads_fts MATCH ?)")
        # sanitize query for FTS5 — escape double quotes, wrap as phrase for safety
        sq = q.replace('"', '""')
        # For multi-word, do prefix search
        tokens = [f'"{t}"*' for t in sq.split() if t]
        args.append(' '.join(tokens) if tokens else sq)

    for field in ("source_system", "pipeline", "stage", "icp", "owner", "quality"):
        v = params.get(field)
        if v:
            where.append(f"{field} = ?")
            args.append(v)

    date_from = params.get("date_from")
    if date_from:
        where.append("created_date >= ?")
        args.append(date_from)
    date_to = params.get("date_to")
    if date_to:
        where.append("created_date <= ?")
        args.append(date_to + 'T23:59:59')

    has_phone = params.get("has_phone")
    if has_phone == "1":
        where.append("phone IS NOT NULL AND phone != ''")
    has_email = params.get("has_email")
    if has_email == "1":
        where.append("email IS NOT NULL AND email != ''")
    has_domain = params.get("has_domain")
    if has_domain == "1":
        where.append("domain IS NOT NULL AND domain != ''")

    only_merged = params.get("only_merged")
    if only_merged == "1":
        where.append("merged_from > 1")

    traffic_min = params.get("traffic_min")
    if traffic_min and str(traffic_min).isdigit():
        where.append("organic_traffic >= ?")
        args.append(int(traffic_min))

    sql_where = (" WHERE " + " AND ".join(where)) if where else ""
    return sql_where, args


# ============== ROUTES ==============
@app.get("/", response_class=HTMLResponse)
async def index(request: Request, _user: str = Depends(auth),
                q: str = "", source_system: str = "", pipeline: str = "",
                stage: str = "", icp: str = "", owner: str = "", quality: str = "",
                date_from: str = "", date_to: str = "",
                has_phone: str = "", has_email: str = "", has_domain: str = "", only_merged: str = "",
                traffic_min: str = "", sort: str = "created",
                page: int = 1, per_page: int = 50):
    params = {
        "q": q, "source_system": source_system, "pipeline": pipeline, "stage": stage,
        "icp": icp, "owner": owner, "quality": quality,
        "date_from": date_from, "date_to": date_to,
        "has_phone": has_phone, "has_email": has_email, "has_domain": has_domain,
        "only_merged": only_merged, "traffic_min": traffic_min, "sort": sort,
    }
    sql_where, args = build_query(params)

    total = db.one(f"SELECT COUNT(*) as n FROM leads {sql_where}", args)['n']
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, pages))
    offset = (page - 1) * per_page

    ORDER = {
        "created": "created_date DESC, id DESC",
        "traffic": "(organic_traffic IS NULL), organic_traffic DESC, id DESC",
        "rank": "(semrush_rank IS NULL OR semrush_rank = 0), semrush_rank ASC, id DESC",
        "domain": "domain ASC",
    }
    order_by = ORDER.get(sort, ORDER["created"])

    rows = db.query(f"""
        SELECT * FROM leads {sql_where}
        ORDER BY {order_by}
        LIMIT ? OFFSET ?
    """, args + [per_page, offset])

    # Facet lists
    source_systems = [r['source_system'] for r in db.query("SELECT DISTINCT source_system FROM leads WHERE source_system IS NOT NULL AND source_system != '' ORDER BY source_system")]
    pipelines = [r['pipeline'] for r in db.query("SELECT DISTINCT pipeline FROM leads WHERE pipeline IS NOT NULL AND pipeline != '' ORDER BY pipeline")]
    icps = [r['icp'] for r in db.query("SELECT DISTINCT icp FROM leads WHERE icp IS NOT NULL AND icp != '' ORDER BY icp")]
    owners = [r['owner'] for r in db.query("SELECT DISTINCT owner FROM leads WHERE owner IS NOT NULL AND owner != '' ORDER BY owner")]

    return templates.TemplateResponse("index.html", {
        "request": request, "rows": rows, "total": total, "page": page, "pages": pages,
        "per_page": per_page, "params": params,
        "source_systems": source_systems, "pipelines": pipelines, "icps": icps, "owners": owners,
        "hubspot_portal": HUBSPOT_PORTAL, "kommo_subdomain": KOMMO_SUBDOMAIN,
    })


@app.get("/lead/{lead_id}", response_class=HTMLResponse)
async def lead_detail(request: Request, lead_id: int, _user: str = Depends(auth)):
    row = db.one("SELECT * FROM leads WHERE id = ?", (lead_id,))
    if not row:
        return HTMLResponse("Лід не знайдено", status_code=404)
    return templates.TemplateResponse("lead.html", {"request": request, "row": row,
        "hubspot_portal": HUBSPOT_PORTAL, "kommo_subdomain": KOMMO_SUBDOMAIN})


@app.get("/export.xlsx")
async def export_xlsx(_user: str = Depends(auth),
                      q: str = "", source_system: str = "", pipeline: str = "",
                      stage: str = "", icp: str = "", owner: str = "", quality: str = "",
                      date_from: str = "", date_to: str = "",
                      has_phone: str = "", has_email: str = "", has_domain: str = "", only_merged: str = ""):
    params = {
        "q": q, "source_system": source_system, "pipeline": pipeline, "stage": stage,
        "icp": icp, "owner": owner, "quality": quality,
        "date_from": date_from, "date_to": date_to,
        "has_phone": has_phone, "has_email": has_email, "has_domain": has_domain,
        "only_merged": only_merged,
    }
    sql_where, args = build_query(params)
    rows = db.query(f"SELECT * FROM leads {sql_where} ORDER BY created_date DESC", args)

    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = Workbook()
    ws = wb.active
    ws.title = "SDR база"
    cols = ['sources','pipeline','stage','domain','organic_traffic','organic_keywords','semrush_rank',
            'deal_name','company','contact_name','phone','email','owner','icp','service','source','quality',
            'budget','status','created_date','closed_date','merged_from','notes','original_ids']
    labels = ['Системи','Воронка','Стадія','Домен','Organic Traffic','Organic KW','Semrush Rank',
              'Назва угоди','Компанія','Контакт','Телефон','Email','Власник','ICP','Послуга','Канал','Якість','Бюджет',
              'Статус','Створено','Закрито','Злито','Нотатки','ID']
    hf = Font(bold=True, color='FFFFFF')
    hfill = PatternFill('solid', fgColor='5A3F8C')
    for ci, lab in enumerate(labels, 1):
        c = ws.cell(row=1, column=ci, value=lab)
        c.font = hf; c.fill = hfill; c.alignment = Alignment(horizontal='center')
    for ri, r in enumerate(rows, 2):
        for ci, col in enumerate(cols, 1):
            ws.cell(row=ri, column=ci, value=r.get(col, ''))
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions
    widths = {'domain':24,'deal_name':34,'company':22,'contact_name':22,'phone':20,
              'email':26,'owner':18,'icp':20,'service':16,'source':16,'quality':28,
              'notes':40,'pipeline':22}
    for ci, col in enumerate(cols, 1):
        from openpyxl.utils import get_column_letter
        ws.column_dimensions[get_column_letter(ci)].width = widths.get(col, 14)

    buf = io.BytesIO()
    wb.save(buf); buf.seek(0)
    from datetime import datetime
    fname = f"sdr_export_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    return StreamingResponse(buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'})


# ============== ADMIN ==============
RAW_DIR = os.environ.get("SDR_RAW", "data/raw")

@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request, _user: str = Depends(auth), msg: str = ""):
    os.makedirs(RAW_DIR, exist_ok=True)
    files = []
    for f in sorted(os.listdir(RAW_DIR)):
        p = os.path.join(RAW_DIR, f)
        if os.path.isfile(p):
            files.append({"name": f, "size_mb": round(os.path.getsize(p)/1024/1024, 2)})
    total = db.one("SELECT COUNT(*) as n FROM leads")['n']
    by_src = db.query("SELECT source_system, COUNT(*) as n FROM leads GROUP BY source_system ORDER BY n DESC")
    return templates.TemplateResponse("admin.html", {
        "request": request, "files": files, "total": total, "by_src": by_src, "msg": msg
    })

@app.post("/admin/upload")
async def admin_upload(file: UploadFile = File(...), _user: str = Depends(auth)):
    os.makedirs(RAW_DIR, exist_ok=True)
    dest = os.path.join(RAW_DIR, file.filename)
    with open(dest, "wb") as f:
        shutil.copyfileobj(file.file, f)
    size_mb = round(os.path.getsize(dest)/1024/1024, 2)
    return RedirectResponse(f"/admin?msg=Uploaded+{file.filename}+({size_mb}+MB)", status_code=303)

@app.post("/admin/delete/{filename}")
async def admin_delete(filename: str, _user: str = Depends(auth)):
    p = os.path.join(RAW_DIR, filename)
    if os.path.isfile(p):
        os.remove(p)
    return RedirectResponse(f"/admin?msg=Deleted+{filename}", status_code=303)

@app.post("/admin/ingest")
async def admin_ingest(_user: str = Depends(auth)):
    """Trigger ingest+dedupe. Runs synchronously — may take minutes."""
    import ingest
    ingest.run()
    total = db.one("SELECT COUNT(*) as n FROM leads")['n']
    return RedirectResponse(f"/admin?msg=Ingest+complete:+{total}+leads", status_code=303)

@app.post("/admin/clear")
async def admin_clear(_user: str = Depends(auth)):
    """Clear all leads (use before re-importing)."""
    db.execute("DELETE FROM leads")
    db.execute("DELETE FROM leads_fts")
    return RedirectResponse("/admin?msg=Database+cleared", status_code=303)

@app.post("/admin/cleanup")
async def admin_cleanup(_user: str = Depends(auth)):
    """Remove social/aggregator/junk records. Keep only real website domains."""
    import cleanup
    before = db.one("SELECT COUNT(*) as n FROM leads")['n']
    cleanup.run()
    after = db.one("SELECT COUNT(*) as n FROM leads")['n']
    return RedirectResponse(f"/admin?msg=Cleanup+done:+{before}+-%3E+{after}+({before-after}+removed)", status_code=303)

@app.post("/admin/normalize-phones")
async def admin_normalize_phones(_user: str = Depends(auth)):
    """Standardize phone numbers (strip .0, #ERROR, normalize to +380...)."""
    import normalize_phones
    normalize_phones.run()
    return RedirectResponse("/admin?msg=Phones+normalized", status_code=303)

@app.post("/admin/migrate-ids")
async def admin_migrate_ids(_user: str = Depends(auth)):
    """One-off migration: populate hubspot_id/kommo_id from existing data."""
    import migrate_ids
    migrate_ids.run()
    return RedirectResponse("/admin?msg=IDs+migrated", status_code=303)

# ============== SEMRUSH ENRICHMENT ==============
import threading
_enrich_thread = None

@app.post("/admin/enrich")
async def admin_enrich(_user: str = Depends(auth), limit: str = "", refresh: str = ""):
    """Fire-and-forget Semrush enrichment. Runs in background thread.
    Query params: ?limit=100 (pilot), ?refresh=1 (re-fetch everything)."""
    global _enrich_thread
    if _enrich_thread and _enrich_thread.is_alive():
        return RedirectResponse("/admin?msg=Enrichment+already+running", status_code=303)
    import enrich_semrush
    lim = int(limit) if limit.isdigit() else None
    ref = refresh == "1"
    def _runner():
        try:
            enrich_semrush.run(limit=lim, refresh=ref)
        except Exception as e:
            print(f"Enrichment error: {e}")
    _enrich_thread = threading.Thread(target=_runner, daemon=True)
    _enrich_thread.start()
    msg = f"Enrichment+started" + (f"+(limit+{lim})" if lim else "") + ("+refresh" if ref else "")
    return RedirectResponse(f"/admin?msg={msg}", status_code=303)

@app.get("/admin/enrich/status")
async def admin_enrich_status(_user: str = Depends(auth)):
    """JSON: current enrichment progress."""
    rows = db.query("SELECT key, value FROM enrichment_state")
    state = {r['key']: r['value'] for r in rows}
    with_tr = db.one("SELECT COUNT(*) as n FROM leads WHERE organic_traffic IS NOT NULL")['n']
    enriched_total = db.one("SELECT COUNT(*) as n FROM leads WHERE enriched_at IS NOT NULL")['n']
    distinct_domains = db.one("SELECT COUNT(DISTINCT domain) as n FROM leads WHERE domain != ''")['n']
    return {
        "state": state,
        "with_traffic": with_tr,
        "enriched_total": enriched_total,
        "distinct_domains": distinct_domains,
        "thread_alive": bool(_enrich_thread and _enrich_thread.is_alive()),
    }

@app.get("/api/stats")
async def api_stats():
    return {
        "total": db.one("SELECT COUNT(*) as n FROM leads")['n'],
        "by_source_system": db.query("SELECT source_system, COUNT(*) as n FROM leads GROUP BY source_system ORDER BY n DESC"),
        "by_pipeline": db.query("SELECT pipeline, COUNT(*) as n FROM leads GROUP BY pipeline ORDER BY n DESC"),
        "with_phone": db.one("SELECT COUNT(*) as n FROM leads WHERE phone != '' AND phone IS NOT NULL")['n'],
        "with_email": db.one("SELECT COUNT(*) as n FROM leads WHERE email != '' AND email IS NOT NULL")['n'],
        "with_domain": db.one("SELECT COUNT(*) as n FROM leads WHERE domain != '' AND domain IS NOT NULL")['n'],
    }
