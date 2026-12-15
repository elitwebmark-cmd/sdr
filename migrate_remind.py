"""One-off migration: populate `remind_later` field on existing leads from raw xlsx files.
Does NOT touch assignments, touches, workflow_status, or any other fields.

Matches leads by external_id (HubSpot deal ID / Kommo lead ID).
For DRP records (no external_id) matches by domain.
"""
import os, openpyxl, re
from db import execute, query, one, tx

RAW_DIR = os.environ.get("SDR_RAW", "data/raw")

def clean(v):
    if v in (None, '', 'Unassigned'): return ''
    return str(v).strip()

def norm(v):
    """Normalize to canonical lowercase form."""
    s = clean(v).lower()
    if s in ('да', 'так', 'yes', 'true', '1'): return 'так'
    if s in ('нет', 'ні', 'no', 'false', '0'): return 'ні'
    return s

def do_hubspot(path):
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb['SDR база'] if 'SDR база' in wb.sheetnames else wb.active
    rows = list(ws.iter_rows(values_only=True))
    headers = [str(h) if h else '' for h in rows[0]]
    idx = {h: i for i,h in enumerate(headers)}
    deal_col = idx.get('Deal ID')
    r_col = None
    for name in ('Contact in future', 'Дернуть в будущем', 'Дергнуть в будущем', 'Дернуть в будущем?'):
        if name in idx: r_col = idx[name]; break
    if deal_col is None or r_col is None:
        print(f"  hubspot: no deal_id or remind column (have: {headers[:5]}...)")
        return 0
    updated = 0
    with tx() as c:
        for row in rows[1:]:
            if not row[deal_col]: continue
            did = str(row[deal_col]).strip()
            rl = norm(row[r_col] if r_col < len(row) else '')
            if rl:
                c.execute("UPDATE leads SET remind_later=? WHERE hubspot_id=? OR external_id=?",
                          (rl, did, did))
                updated += c.rowcount
    return updated

KOMMO_SHEETS = ['Продвижение Elit-Web', 'Продвижение Wezom', 'Партнерские лиды']

def do_kommo(path):
    wb = openpyxl.load_workbook(path, data_only=True)
    total = 0
    for sheet_name in KOMMO_SHEETS:
        if sheet_name not in wb.sheetnames: continue
        ws = wb[sheet_name]
        rows = list(ws.iter_rows(values_only=True))
        headers = [str(h) if h else '' for h in rows[0]]
        idx = {h: i for i,h in enumerate(headers)}
        id_col = idx.get('ID')
        r_col = None
        for name in ('Дернуть в будущем', 'Дергнуть в будущем', 'Дернуть в будущем?', 'Contact in future'):
            if name in idx: r_col = idx[name]; break
        if id_col is None or r_col is None:
            print(f"  kommo/{sheet_name}: no ID or remind col")
            continue
        updated = 0
        with tx() as c:
            for row in rows[1:]:
                if not row[id_col]: continue
                lid = str(row[id_col]).strip()
                rl = norm(row[r_col] if r_col < len(row) else '')
                if rl:
                    c.execute("UPDATE leads SET remind_later=? WHERE kommo_id=? OR external_id=?",
                              (rl, lid, lid))
                    updated += c.rowcount
        print(f"  kommo/{sheet_name}: {updated} updated")
        total += updated
    return total

def extract_domain(text):
    if not text: return ''
    s = str(text).strip().lower()
    s = re.sub(r'^https?://', '', s)
    s = re.sub(r'^www\.', '', s)
    m = re.search(r'([a-zA-Z0-9][a-zA-Z0-9\-]*(?:\.[a-zA-Z0-9][a-zA-Z0-9\-]*)+)', s)
    return m.group(1) if m else ''

def do_drp(path):
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    headers = [str(h) if h else '' for h in rows[0]]
    idx = {h: i for i,h in enumerate(headers)}
    site_col = idx.get('Сайт')
    r_col = idx.get('Дергнуть в будущем') or idx.get('Дернуть в будущем')
    if site_col is None or r_col is None:
        print(f"  drp: no Сайт or remind col")
        return 0
    updated = 0
    with tx() as c:
        for row in rows[1:]:
            site = row[site_col] if site_col < len(row) else None
            if not site: continue
            dom = extract_domain(site)
            rl = norm(row[r_col] if r_col < len(row) else '')
            if dom and rl:
                c.execute("UPDATE leads SET remind_later=? WHERE domain=? AND (remind_later IS NULL OR remind_later = '')",
                          (rl, dom))
                updated += c.rowcount
    return updated

def run():
    # Ensure remind_later column exists
    cols = [r['name'] for r in query("PRAGMA table_info(leads)")]
    if 'remind_later' not in cols:
        execute("ALTER TABLE leads ADD COLUMN remind_later TEXT")
    print(f"Migrating `remind_later` from {RAW_DIR}/ ...")
    if not os.path.exists(RAW_DIR):
        print(f"ERROR: {RAW_DIR} not found")
        return
    # Reset existing values to see fresh update (optional — comment out to merge)
    # execute("UPDATE leads SET remind_later = NULL")

    total = 0
    for f in sorted(os.listdir(RAW_DIR)):
        path = os.path.join(RAW_DIR, f)
        low = f.lower()
        if 'hubspot' in low or 'sdr_contact' in low:
            print(f"→ {f} (HubSpot)")
            n = do_hubspot(path); total += n
            print(f"  hubspot: {n} updated")
        elif 'kommo' in low:
            print(f"→ {f} (Kommo)")
            n = do_kommo(path); total += n
        elif 'drp' in low:
            print(f"→ {f} (DRP full)")
            n = do_drp(path); total += n
            print(f"  drp: {n} updated")

    yes = one("SELECT COUNT(*) as n FROM leads WHERE lower(remind_later) IN ('так','да','yes')")['n']
    no_ = one("SELECT COUNT(*) as n FROM leads WHERE lower(remind_later) IN ('ні','нет','no')")['n']
    other = one("SELECT COUNT(*) as n FROM leads WHERE remind_later IS NOT NULL AND remind_later != '' AND lower(remind_later) NOT IN ('так','да','yes','ні','нет','no')")['n']
    print(f"\n✅ Updated {total} rows total")
    print(f"   Так: {yes}  ·  Ні: {no_}  ·  Інше: {other}")

if __name__ == '__main__':
    run()
