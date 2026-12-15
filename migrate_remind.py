"""One-off migration: populate `remind_later` field on existing leads from raw xlsx files.
Safe for Railway: read_only streaming, own DB connection, batched writes.
"""
import os, openpyxl, re, sqlite3

RAW_DIR = os.environ.get("SDR_RAW", "data/raw")
DB_PATH = os.environ.get("SDR_DB", "data/sdr.db")

def _conn():
    c = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA busy_timeout=30000")
    return c

def set_state(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO enrichment_state(key, value) VALUES(?, ?)", (key, str(value)))

def clean(v):
    if v in (None, '', 'Unassigned'): return ''
    return str(v).strip()

def norm(v):
    s = clean(v).lower()
    if s in ('да', 'так', 'yes', 'true', '1'): return 'так'
    if s in ('нет', 'ні', 'no', 'false', '0'): return 'ні'
    return s

def find_col(headers_row, names):
    hdr = {str(h) if h else '': i for i, h in enumerate(headers_row)}
    for n in names:
        if n in hdr: return hdr[n]
    return None

def process_sheet(conn, ws, id_col_names, remind_col_names, match_col='external_id', total_tracker=None):
    """Stream rows and update."""
    it = ws.iter_rows(values_only=True)
    try:
        headers = next(it)
    except StopIteration:
        return 0
    id_col = find_col(headers, id_col_names)
    r_col = find_col(headers, remind_col_names)
    if id_col is None or r_col is None:
        return 0
    updated = 0
    batch = []
    for row in it:
        if id_col >= len(row): continue
        rid = row[id_col]
        if not rid: continue
        rid = str(rid).strip()
        rl = norm(row[r_col]) if r_col < len(row) else ''
        if not rl: continue
        batch.append((rl, rid))
        if len(batch) >= 200:
            _flush(conn, batch, match_col)
            updated += len(batch)
            batch = []
            if total_tracker: total_tracker[0] = updated
    if batch:
        _flush(conn, batch, match_col)
        updated += len(batch)
    return updated

def _flush(conn, batch, match_col):
    """Apply a batch of (remind, id) tuples."""
    try:
        conn.execute("BEGIN")
        if match_col == 'hubspot_or_external':
            for rl, rid in batch:
                conn.execute("UPDATE leads SET remind_later=? WHERE hubspot_id=? OR external_id=?", (rl, rid, rid))
        elif match_col == 'kommo_or_external':
            for rl, rid in batch:
                conn.execute("UPDATE leads SET remind_later=? WHERE kommo_id=? OR external_id=?", (rl, rid, rid))
        elif match_col == 'domain':
            for rl, rid in batch:
                conn.execute("UPDATE leads SET remind_later=? WHERE domain=? AND (remind_later IS NULL OR remind_later='')", (rl, rid))
        conn.execute("COMMIT")
    except Exception as e:
        try: conn.execute("ROLLBACK")
        except: pass
        print(f"[flush] {e}")

def extract_domain(text):
    if not text: return ''
    s = str(text).strip().lower()
    s = re.sub(r'^https?://', '', s)
    s = re.sub(r'^www\.', '', s)
    m = re.search(r'([a-zA-Z0-9][a-zA-Z0-9\-]*(?:\.[a-zA-Z0-9][a-zA-Z0-9\-]*)+)', s)
    return m.group(1) if m else ''

KOMMO_SHEETS = ['Продвижение Elit-Web', 'Продвижение Wezom', 'Партнерские лиды']

def process_drp(conn, path):
    """DRP has 'Сайт' column, not ID — match by domain."""
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    ws = wb.active
    try:
        updated = 0
        batch = []
        it = ws.iter_rows(values_only=True)
        try:
            headers = next(it)
        except StopIteration:
            return 0
        site_col = find_col(headers, ['Сайт'])
        r_col = find_col(headers, ['Дергнуть в будущем', 'Дернуть в будущем', 'Contact in future'])
        if site_col is None or r_col is None: return 0
        for row in it:
            if site_col >= len(row): continue
            site = row[site_col]
            if not site: continue
            dom = extract_domain(site)
            rl = norm(row[r_col]) if r_col < len(row) else ''
            if not dom or not rl: continue
            batch.append((rl, dom))
            if len(batch) >= 200:
                _flush(conn, batch, 'domain')
                updated += len(batch)
                batch = []
        if batch:
            _flush(conn, batch, 'domain')
            updated += len(batch)
        return updated
    finally:
        wb.close()

def run():
    conn = _new_conn() if False else _conn()
    try:
        # Ensure column exists
        cols = [r[1] for r in conn.execute("PRAGMA table_info(leads)").fetchall()]
        if 'remind_later' not in cols:
            try: conn.execute("ALTER TABLE leads ADD COLUMN remind_later TEXT")
            except: pass
        conn.execute("""CREATE TABLE IF NOT EXISTS enrichment_state (
            key TEXT PRIMARY KEY, value TEXT)""")

        set_state(conn, "remind_status", "running")
        set_state(conn, "remind_done", 0)

        if not os.path.exists(RAW_DIR):
            print(f"ERROR: {RAW_DIR} not found")
            set_state(conn, "remind_status", "error:no_raw_dir")
            return

        total = 0
        for f in sorted(os.listdir(RAW_DIR)):
            path = os.path.join(RAW_DIR, f)
            low = f.lower()
            print(f"→ {f}")
            if 'hubspot' in low or 'sdr_contact' in low:
                wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
                try:
                    ws = wb['SDR база'] if 'SDR база' in wb.sheetnames else wb.active
                    n = process_sheet(conn, ws, ['Deal ID'], ['Contact in future','Дернуть в будущем'], 'hubspot_or_external')
                    print(f"  hubspot: {n}")
                    total += n
                finally:
                    wb.close()
            elif 'kommo' in low:
                wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
                try:
                    for sh in KOMMO_SHEETS:
                        if sh in wb.sheetnames:
                            n = process_sheet(conn, wb[sh], ['ID'], ['Дернуть в будущем','Дергнуть в будущем'], 'kommo_or_external')
                            print(f"  kommo/{sh}: {n}")
                            total += n
                finally:
                    wb.close()
            elif 'drp' in low:
                n = process_drp(conn, path)
                print(f"  drp: {n}")
                total += n
            set_state(conn, "remind_done", total)

        yes = conn.execute("SELECT COUNT(*) FROM leads WHERE lower(remind_later) IN ('так','да','yes')").fetchone()[0]
        no_ = conn.execute("SELECT COUNT(*) FROM leads WHERE lower(remind_later) IN ('ні','нет','no')").fetchone()[0]
        set_state(conn, "remind_status", "completed")
        set_state(conn, "remind_total", total)
        set_state(conn, "remind_yes", yes)
        set_state(conn, "remind_no", no_)
        print(f"\n✅ Updated {total} total · Так: {yes} · Ні: {no_}")
    finally:
        try: conn.close()
        except: pass

if __name__ == '__main__':
    run()
