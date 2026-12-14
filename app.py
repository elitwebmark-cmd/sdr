"""SDR contact base — web UI (FastAPI + Jinja2 + SQLite)."""
import io, os
from fastapi import FastAPI, Request, Query
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
import db

app = FastAPI(title="Elit-Web · SDR база")
templates = Jinja2Templates(directory="templates")
if os.path.isdir("static"):
    app.mount("/static", StaticFiles(directory="static"), name="static")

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

    sql_where = (" WHERE " + " AND ".join(where)) if where else ""
    return sql_where, args


# ============== ROUTES ==============
@app.get("/", response_class=HTMLResponse)
async def index(request: Request,
                q: str = "", source_system: str = "", pipeline: str = "",
                stage: str = "", icp: str = "", owner: str = "", quality: str = "",
                date_from: str = "", date_to: str = "",
                has_phone: str = "", has_email: str = "", has_domain: str = "",
                page: int = 1, per_page: int = 50):
    params = {
        "q": q, "source_system": source_system, "pipeline": pipeline, "stage": stage,
        "icp": icp, "owner": owner, "quality": quality,
        "date_from": date_from, "date_to": date_to,
        "has_phone": has_phone, "has_email": has_email, "has_domain": has_domain,
    }
    sql_where, args = build_query(params)

    total = db.one(f"SELECT COUNT(*) as n FROM leads {sql_where}", args)['n']
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, pages))
    offset = (page - 1) * per_page

    rows = db.query(f"""
        SELECT * FROM leads {sql_where}
        ORDER BY created_date DESC, id DESC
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
    })


@app.get("/lead/{lead_id}", response_class=HTMLResponse)
async def lead_detail(request: Request, lead_id: int):
    row = db.one("SELECT * FROM leads WHERE id = ?", (lead_id,))
    if not row:
        return HTMLResponse("Лід не знайдено", status_code=404)
    return templates.TemplateResponse("lead.html", {"request": request, "row": row})


@app.get("/export.xlsx")
async def export_xlsx(q: str = "", source_system: str = "", pipeline: str = "",
                      stage: str = "", icp: str = "", owner: str = "", quality: str = "",
                      date_from: str = "", date_to: str = "",
                      has_phone: str = "", has_email: str = "", has_domain: str = ""):
    params = {
        "q": q, "source_system": source_system, "pipeline": pipeline, "stage": stage,
        "icp": icp, "owner": owner, "quality": quality,
        "date_from": date_from, "date_to": date_to,
        "has_phone": has_phone, "has_email": has_email, "has_domain": has_domain,
    }
    sql_where, args = build_query(params)
    rows = db.query(f"SELECT * FROM leads {sql_where} ORDER BY created_date DESC", args)

    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = Workbook()
    ws = wb.active
    ws.title = "SDR база"
    cols = ['source_system','pipeline','stage','domain','deal_name','company',
            'contact_name','phone','email','owner','icp','service','source','quality',
            'budget','status','created_date','closed_date','notes','external_id']
    labels = ['Source','Воронка','Стадія','Домен','Назва угоди','Компанія','Контакт',
              'Телефон','Email','Власник','ICP','Послуга','Канал','Якість','Бюджет',
              'Статус','Створено','Закрито','Нотатки','ID']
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
