"""SDR contact base — web UI (FastAPI + Jinja2 + SQLite)."""
import io, os, shutil
from fastapi import FastAPI, Request, Query, UploadFile, File, Depends, HTTPException, Form
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
import db
import auth as auth_module
import workflow
from auth import (current_user, require_user, require_admin,
                  make_session, SESSION_COOKIE, ensure_initial_admin,
                  get_user_by_email, verify_password, touch_login)

app = FastAPI(title="Elit-Web · SDR база")
templates = Jinja2Templates(directory="templates")
if os.path.isdir("static"):
    app.mount("/static", StaticFiles(directory="static"), name="static")

# Bootstrap admin from env vars if none exists
ensure_initial_admin()

# Make current_user available in all templates
@app.middleware("http")
async def inject_user(request: Request, call_next):
    request.state.user = current_user(request)
    response = await call_next(request)
    return response

# Convert 303 HTTPException (from require_user) into actual redirect response
from fastapi.exceptions import HTTPException as FastAPIHTTPException
from starlette.exceptions import HTTPException as StarletteHTTPException
@app.exception_handler(StarletteHTTPException)
async def redirect_on_303(request: Request, exc: StarletteHTTPException):
    if exc.status_code == 303 and 'Location' in (exc.headers or {}):
        return RedirectResponse(exc.headers['Location'], status_code=303)
    # Default 403/404/etc handler
    return HTMLResponse(f"<h1>{exc.status_code}</h1><p>{exc.detail}</p>", status_code=exc.status_code)

# Short alias for backward compatibility (replaces old HTTP Basic `auth` dep)
auth = require_user

# HubSpot portal ID (visible in HubSpot URL when logged in). Set SDR_HUBSPOT_PORTAL env.
HUBSPOT_PORTAL = os.environ.get("SDR_HUBSPOT_PORTAL", "")
# Kommo subdomain (base: https://{KOMMO_SUBDOMAIN}.kommo.com/leads/detail/{id})
KOMMO_SUBDOMAIN = os.environ.get("SDR_KOMMO_SUBDOMAIN", "elitweb")

# ============== LOGIN / LOGOUT ==============
@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, error: str = "", next: str = "/"):
    user = current_user(request)
    if user:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse("login.html", {
        "request": request, "error": error, "next": next
    })

@app.post("/login")
async def login_submit(request: Request, email: str = Form(...), password: str = Form(...), next: str = Form("/")):
    user = get_user_by_email(email)
    if not user or not verify_password(password, user['password_hash']):
        return RedirectResponse(f"/login?error=Невірні+дані", status_code=303)
    touch_login(user['id'])
    token = make_session(user['id'])
    # Default landing: SDR → /my, Admin → /
    default_dest = '/my' if user['role'] == 'sdr' else '/'
    dest = next if next and next.startswith('/') and next != '/' else default_dest
    response = RedirectResponse(dest, status_code=303)
    response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite='lax', max_age=60*60*24*30)
    return response

@app.get("/logout")
async def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response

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

    assigned_to = params.get("assigned_to")
    if assigned_to:
        if assigned_to == "me":
            where.append("assigned_to = ?")
            args.append(params.get("_me_id"))
        elif assigned_to == "unassigned":
            where.append("assigned_to IS NULL")
        elif str(assigned_to).isdigit():
            where.append("assigned_to = ?")
            args.append(int(assigned_to))

    workflow_status = params.get("workflow_status")
    if workflow_status:
        where.append("workflow_status = ?")
        args.append(workflow_status)

    remind = params.get("remind")
    if remind == "yes":
        where.append("lower(remind_later) IN ('так','да','yes','true','1')")
    elif remind == "no":
        where.append("lower(remind_later) IN ('ні','нет','no','false','0')")
    elif remind == "empty":
        where.append("(remind_later IS NULL OR remind_later = '')")
    elif remind == "any":
        where.append("remind_later IS NOT NULL AND remind_later != ''")

    # SDR-only visibility enforcement (hardened in index handler too)
    sdr_only_id = params.get("_sdr_only_id")
    if sdr_only_id:
        where.append("assigned_to = ?")
        args.append(int(sdr_only_id))

    sql_where = (" WHERE " + " AND ".join(where)) if where else ""
    return sql_where, args


# ============== ROUTES ==============
@app.get("/", response_class=HTMLResponse)
async def index(request: Request, _user: dict = Depends(require_user),
                q: str = "", source_system: str = "", pipeline: str = "",
                stage: str = "", icp: str = "", owner: str = "", quality: str = "",
                date_from: str = "", date_to: str = "",
                has_phone: str = "", has_email: str = "", has_domain: str = "", only_merged: str = "",
                traffic_min: str = "", sort: str = "created",
                assigned_to: str = "", workflow_status: str = "", remind: str = "",
                page: int = 1, per_page: int = 50):
    params = {
        "q": q, "source_system": source_system, "pipeline": pipeline, "stage": stage,
        "icp": icp, "owner": owner, "quality": quality,
        "date_from": date_from, "date_to": date_to,
        "has_phone": has_phone, "has_email": has_email, "has_domain": has_domain,
        "only_merged": only_merged, "traffic_min": traffic_min, "sort": sort,
        "assigned_to": assigned_to, "workflow_status": workflow_status, "remind": remind,
    }
    if assigned_to == "me":
        params["_me_id"] = _user['id']
    # SDR sees only their own leads — force filter
    if _user['role'] == 'sdr':
        params["_sdr_only_id"] = _user['id']
    sql_where, args = build_query(params)

    # Clamp per_page to safe range
    per_page = max(10, min(int(per_page), 5000))
    total = db.one(f"SELECT COUNT(*) as n FROM leads {sql_where}", args)['n']
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, pages))
    offset = (page - 1) * per_page

    ORDER = {
        "created": "created_date DESC, id DESC",
        "traffic": "(organic_traffic IS NULL), organic_traffic DESC, id DESC",
        "rank": "(semrush_rank IS NULL OR semrush_rank = 0), semrush_rank ASC, id DESC",
        "domain": "domain ASC",
        "assigned": "assigned_to IS NULL, assigned_to ASC, id DESC",
        "status": "workflow_status ASC, id DESC",
        "last_action": "(last_activity IS NULL), last_activity DESC, id DESC",
        "remind": "(remind_later IS NULL OR remind_later = ''), remind_later DESC, id DESC",
    }
    order_by = ORDER.get(sort, ORDER["created"])

    rows = db.query(f"""
        SELECT leads.*,
               (SELECT MAX(created_at) FROM lead_activities WHERE lead_id = leads.id) as last_activity
        FROM leads {sql_where}
        ORDER BY {order_by}
        LIMIT ? OFFSET ?
    """, args + [per_page, offset])

    # Facet lists
    source_systems = [r['source_system'] for r in db.query("SELECT DISTINCT source_system FROM leads WHERE source_system IS NOT NULL AND source_system != '' ORDER BY source_system")]
    pipelines = [r['pipeline'] for r in db.query("SELECT DISTINCT pipeline FROM leads WHERE pipeline IS NOT NULL AND pipeline != '' ORDER BY pipeline")]
    icps = [r['icp'] for r in db.query("SELECT DISTINCT icp FROM leads WHERE icp IS NOT NULL AND icp != '' ORDER BY icp")]
    owners = [r['owner'] for r in db.query("SELECT DISTINCT owner FROM leads WHERE owner IS NOT NULL AND owner != '' ORDER BY owner")]

    sdrs = auth_module.all_sdrs()
    return templates.TemplateResponse("index.html", {
        "request": request, "rows": rows, "total": total, "page": page, "pages": pages,
        "per_page": per_page, "params": params,
        "source_systems": source_systems, "pipelines": pipelines, "icps": icps, "owners": owners,
        "sdrs": sdrs, "statuses": workflow.STATUSES, "status_label": workflow.STATUS_LABEL,
        "status_color": workflow.STATUS_COLOR,
        "hubspot_portal": HUBSPOT_PORTAL, "kommo_subdomain": KOMMO_SUBDOMAIN,
    })


@app.get("/lead/{lead_id}", response_class=HTMLResponse)
async def lead_detail(request: Request, lead_id: int, _user: dict = Depends(require_user), msg: str = ""):
    row = db.one("SELECT l.*, u.name as assigned_name FROM leads l LEFT JOIN users u ON u.id = l.assigned_to WHERE l.id = ?", (lead_id,))
    if not row:
        return HTMLResponse("Лід не знайдено", status_code=404)
    # SDR can only view their own leads
    if _user['role'] == 'sdr' and row.get('assigned_to') != _user['id']:
        raise HTTPException(403, "Лід призначено іншому SDR")
    activities = workflow.get_activities(lead_id)
    return templates.TemplateResponse("lead.html", {
        "request": request, "row": row, "activities": activities, "msg": msg,
        "action_types": workflow.ACTION_TYPES, "outcomes": workflow.OUTCOMES,
        "status_color": workflow.STATUS_COLOR, "status_label": workflow.STATUS_LABEL,
        "hubspot_portal": HUBSPOT_PORTAL, "kommo_subdomain": KOMMO_SUBDOMAIN,
        "sdrs": auth_module.all_sdrs() if _user['role'] == 'admin' else [],
    })


@app.get("/export.xlsx")
async def export_xlsx(_user: dict = Depends(require_user),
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
    cols = ['sources','pipeline','stage','workflow_status','domain','organic_traffic','organic_keywords','semrush_rank',
            'deal_name','company','contact_name','phone','email','owner','icp','service','source','quality','remind_later',
            'budget','status','created_date','closed_date','merged_from','notes','original_ids']
    labels = ['Системи','Воронка','Стадія в CRM','SDR статус','Домен','Organic Traffic','Organic KW','Semrush Rank',
              'Назва угоди','Компанія','Контакт','Телефон','Email','Власник','ICP','Послуга','Канал','Якість','Смикнути?',
              'Бюджет','Статус','Створено','Закрито','Злито','Нотатки','ID']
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
async def admin_page(request: Request, _user: dict = Depends(require_admin), msg: str = ""):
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
async def admin_upload(file: UploadFile = File(...), _user: dict = Depends(require_admin)):
    os.makedirs(RAW_DIR, exist_ok=True)
    dest = os.path.join(RAW_DIR, file.filename)
    with open(dest, "wb") as f:
        shutil.copyfileobj(file.file, f)
    size_mb = round(os.path.getsize(dest)/1024/1024, 2)
    return RedirectResponse(f"/admin?msg=Uploaded+{file.filename}+({size_mb}+MB)", status_code=303)

@app.post("/admin/delete/{filename}")
async def admin_delete(filename: str, _user: dict = Depends(require_admin)):
    p = os.path.join(RAW_DIR, filename)
    if os.path.isfile(p):
        os.remove(p)
    return RedirectResponse(f"/admin?msg=Deleted+{filename}", status_code=303)

@app.post("/admin/ingest")
async def admin_ingest(_user: dict = Depends(require_admin)):
    """Trigger ingest+dedupe. Runs synchronously — may take minutes."""
    import ingest
    ingest.run()
    total = db.one("SELECT COUNT(*) as n FROM leads")['n']
    return RedirectResponse(f"/admin?msg=Ingest+complete:+{total}+leads", status_code=303)

@app.post("/admin/clear")
async def admin_clear(_user: dict = Depends(require_admin)):
    """Clear all leads (use before re-importing)."""
    db.execute("DELETE FROM leads")
    db.execute("DELETE FROM leads_fts")
    return RedirectResponse("/admin?msg=Database+cleared", status_code=303)

@app.post("/admin/cleanup")
async def admin_cleanup(_user: dict = Depends(require_admin)):
    """Remove social/aggregator/junk records. Keep only real website domains."""
    import cleanup
    before = db.one("SELECT COUNT(*) as n FROM leads")['n']
    cleanup.run()
    after = db.one("SELECT COUNT(*) as n FROM leads")['n']
    return RedirectResponse(f"/admin?msg=Cleanup+done:+{before}+-%3E+{after}+({before-after}+removed)", status_code=303)

@app.post("/admin/normalize-phones")
async def admin_normalize_phones(_user: dict = Depends(require_admin)):
    """Standardize phone numbers (strip .0, #ERROR, normalize to +380...)."""
    import normalize_phones
    normalize_phones.run()
    return RedirectResponse("/admin?msg=Phones+normalized", status_code=303)

@app.post("/admin/migrate-ids")
async def admin_migrate_ids(_user: dict = Depends(require_admin)):
    """One-off migration: populate hubspot_id/kommo_id from existing data."""
    import migrate_ids
    migrate_ids.run()
    return RedirectResponse("/admin?msg=IDs+migrated", status_code=303)

_remind_thread = None

@app.post("/admin/migrate-remind")
async def admin_migrate_remind(_user: dict = Depends(require_admin)):
    """One-off migration: populate remind_later from raw xlsx files.
    Runs in background thread (can take 1-3 min for large Kommo file)."""
    global _remind_thread
    if _remind_thread and _remind_thread.is_alive():
        return RedirectResponse("/admin?msg=Міграція+вже+виконується", status_code=303)
    import migrate_remind, threading
    def _runner():
        try: migrate_remind.run()
        except Exception as e: print(f"Migrate err: {e}")
    _remind_thread = threading.Thread(target=_runner, daemon=True)
    _remind_thread.start()
    return RedirectResponse("/admin?msg=Міграція+запущена+у+фоні+(~1-3+хв)", status_code=303)

# ============== USERS MANAGEMENT ==============
@app.get("/admin/users", response_class=HTMLResponse)
async def users_page(request: Request, _user: dict = Depends(require_admin), msg: str = ""):
    users = auth_module.all_users(include_inactive=True)
    return templates.TemplateResponse("users.html", {
        "request": request, "users": users, "msg": msg
    })

@app.post("/admin/users/create")
async def users_create(_user: dict = Depends(require_admin),
                       name: str = Form(...), email: str = Form(...),
                       password: str = Form(...), role: str = Form("sdr")):
    try:
        auth_module.create_user(name, email, password, role=role)
        return RedirectResponse(f"/admin/users?msg=Created+{email}", status_code=303)
    except Exception as e:
        return RedirectResponse(f"/admin/users?msg=Error:+{str(e)[:50]}", status_code=303)

@app.post("/admin/users/{user_id}/password")
async def users_password(user_id: int, _user: dict = Depends(require_admin),
                         new_password: str = Form(...)):
    auth_module.set_password(user_id, new_password)
    return RedirectResponse("/admin/users?msg=Password+changed", status_code=303)

@app.post("/admin/users/{user_id}/toggle")
async def users_toggle(user_id: int, _user: dict = Depends(require_admin)):
    u = auth_module.get_user(user_id)
    is_active = bool(u and u['active'])
    auth_module.set_active(user_id, not is_active)
    return RedirectResponse("/admin/users?msg=Toggled", status_code=303)

# ============== ASSIGN LEADS ==============
@app.post("/admin/assign")
async def admin_assign(_user: dict = Depends(require_admin),
                       lead_ids: str = Form(...),
                       sdr_id: str = Form(...),
                       priority: str = Form("normal")):
    """Bulk assign leads to SDR. lead_ids = comma-separated."""
    ids = [int(x) for x in lead_ids.split(',') if x.strip().isdigit()]
    if not ids:
        return RedirectResponse("/?msg=No+leads+selected", status_code=303)
    if sdr_id == "unassign":
        n = workflow.unassign(ids)
        return RedirectResponse(f"/?msg=Unassigned+{n}+leads", status_code=303)
    n = workflow.bulk_assign(ids, int(sdr_id), _user['id'])
    if priority and priority != "normal":
        ph = ','.join(['?']*len(ids))
        db.execute(f"UPDATE leads SET priority = ? WHERE id IN ({ph})", [priority] + ids)
    sdr = auth_module.get_user(int(sdr_id))
    return RedirectResponse(f"/?msg=Assigned+{n}+leads+to+{sdr['name'] if sdr else sdr_id}", status_code=303)

@app.post("/admin/assign-filtered")
async def admin_assign_filtered(request: Request, _user: dict = Depends(require_admin),
                                sdr_id: str = Form(...),
                                q: str = Form(""), source_system: str = Form(""),
                                pipeline: str = Form(""), stage: str = Form(""),
                                icp: str = Form(""), owner: str = Form(""),
                                date_from: str = Form(""), date_to: str = Form(""),
                                has_phone: str = Form(""), has_email: str = Form(""),
                                has_domain: str = Form(""), only_merged: str = Form(""),
                                traffic_min: str = Form(""), workflow_status: str = Form(""),
                                limit: str = Form("")):
    """Assign ALL leads matching current filter to an SDR."""
    params = {k:v for k,v in locals().items() if k not in ('request','_user','sdr_id','limit')}
    sql_where, args = build_query(params)
    ids_sql = f"SELECT id FROM leads {sql_where}"
    if limit and limit.isdigit():
        ids_sql += f" LIMIT {int(limit)}"
    ids = [r['id'] for r in db.query(ids_sql, args)]
    if not ids:
        return RedirectResponse("/?msg=Нічого+не+знайдено+за+фільтром", status_code=303)
    n = workflow.bulk_assign(ids, int(sdr_id), _user['id'])
    sdr = auth_module.get_user(int(sdr_id))
    return RedirectResponse(f"/?msg=Призначено+{n}+лідів+для+{sdr['name']}", status_code=303)

# ============== DELETE LEADS ==============
def _safe_return_to(return_to: str, default: str = "/"):
    """Only allow local redirect (prevent open-redirect attacks)."""
    if return_to and return_to.startswith('/') and not return_to.startswith('//'):
        sep = '&' if '?' in return_to else '?'
        return f"{return_to}{sep}msg="
    return default + "?msg="

@app.post("/admin/lead/{lead_id}/remind")
async def admin_set_remind(lead_id: int, _user: dict = Depends(require_admin),
                           value: str = Form(""), return_to: str = Form("/")):
    """Quick-update remind_later from the table dropdown."""
    v = value.strip().lower()
    if v in ('так', 'да', 'yes'): new_val = 'так'
    elif v in ('ні', 'нет', 'no'): new_val = 'ні'
    elif v == '': new_val = None
    else: new_val = v
    db.execute("UPDATE leads SET remind_later = ? WHERE id = ?", (new_val, lead_id))
    dest = _safe_return_to(return_to) + "Reactivate+оновлено"
    return RedirectResponse(dest, status_code=303)

@app.post("/admin/lead/{lead_id}/delete")
async def admin_delete_lead(lead_id: int, _user: dict = Depends(require_admin),
                            return_to: str = Form("/")):
    db.execute("DELETE FROM lead_activities WHERE lead_id = ?", (lead_id,))
    db.execute("DELETE FROM leads WHERE id = ?", (lead_id,))
    dest = _safe_return_to(return_to) + "Лід+видалено"
    return RedirectResponse(dest, status_code=303)

@app.post("/admin/leads/bulk-delete")
async def admin_bulk_delete(_user: dict = Depends(require_admin),
                            lead_ids: str = Form(...),
                            return_to: str = Form("/")):
    ids = [int(x) for x in lead_ids.split(',') if x.strip().isdigit()]
    if not ids:
        dest = _safe_return_to(return_to) + "Не+обрано+лідів"
        return RedirectResponse(dest, status_code=303)
    ph = ','.join(['?']*len(ids))
    db.execute(f"DELETE FROM lead_activities WHERE lead_id IN ({ph})", ids)
    db.execute(f"DELETE FROM leads WHERE id IN ({ph})", ids)
    dest = _safe_return_to(return_to) + f"Видалено+{len(ids)}+лідів"
    return RedirectResponse(dest, status_code=303)

# ============== TOUCHES ==============
@app.post("/lead/{lead_id}/touch")
async def lead_touch(lead_id: int, _user: dict = Depends(require_user),
                     action_type: str = Form(...), outcome: str = Form(""),
                     notes: str = Form(""), next_action_date: str = Form("")):
    # SDR can only touch their own leads
    if _user['role'] == 'sdr':
        lead = db.one("SELECT assigned_to FROM leads WHERE id = ?", (lead_id,))
        if not lead or lead['assigned_to'] != _user['id']:
            raise HTTPException(403, "Not your lead")
    workflow.add_activity(lead_id, _user['id'], action_type, outcome, notes, next_action_date)
    return RedirectResponse(f"/lead/{lead_id}?msg=Touch+saved", status_code=303)

# ============== /my — SDR dashboard ==============
@app.get("/my", response_class=HTMLResponse)
async def my_dashboard(request: Request, _user: dict = Depends(require_user)):
    uid = _user['id']
    # Today = due today OR due in past but not closed
    today = db.query("""SELECT * FROM leads WHERE assigned_to = ?
                        AND due_date IS NOT NULL AND due_date <= date('now')
                        AND workflow_status NOT IN ('won','lost','not_interested','bad_contact','qualified')
                        ORDER BY due_date ASC, (priority='urgent') DESC LIMIT 100""", (uid,))
    in_prog = db.query("""SELECT * FROM leads WHERE assigned_to = ?
                          AND workflow_status = 'in_progress'
                          AND (due_date IS NULL OR due_date > date('now'))
                          ORDER BY (priority='urgent') DESC, assigned_at DESC LIMIT 100""", (uid,))
    new = db.query("""SELECT * FROM leads WHERE assigned_to = ?
                      AND (workflow_status = 'new' OR workflow_status IS NULL)
                      ORDER BY (priority='urgent') DESC, assigned_at DESC LIMIT 100""", (uid,))
    stats = workflow.sdr_stats(uid)
    return templates.TemplateResponse("my.html", {
        "request": request, "today": today, "in_prog": in_prog, "new": new,
        "stats": stats, "status_color": workflow.STATUS_COLOR, "status_label": workflow.STATUS_LABEL,
        "hubspot_portal": HUBSPOT_PORTAL, "kommo_subdomain": KOMMO_SUBDOMAIN,
    })

# ============== /admin/sdr-dashboard — Admin monitoring ==============
@app.get("/admin/sdr-dashboard", response_class=HTMLResponse)
async def admin_sdr_dashboard(request: Request, _user: dict = Depends(require_admin)):
    sdrs = auth_module.all_sdrs()
    rows = []
    for s in sdrs:
        st = workflow.sdr_stats(s['id'])
        st['sdr'] = s
        rows.append(st)
    feed = workflow.recent_feed(50)
    return templates.TemplateResponse("sdr_dashboard.html", {
        "request": request, "rows": rows, "feed": feed,
        "status_color": workflow.STATUS_COLOR, "status_label": workflow.STATUS_LABEL,
    })

# ============== SEMRUSH ENRICHMENT ==============
import threading
_enrich_thread = None

@app.post("/admin/enrich")
async def admin_enrich(_user: dict = Depends(require_admin), limit: str = "", refresh: str = ""):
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
async def admin_enrich_status(_user: dict = Depends(require_admin)):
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
