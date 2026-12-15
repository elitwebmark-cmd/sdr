"""SQLite layer for SDR contact base."""
import sqlite3, os
from contextlib import contextmanager

DB_PATH = os.environ.get("SDR_DB", "data/sdr.db")

# Auto-create parent dir if needed (for Railway volume mount)
os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)

def connect():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

_conn = connect()

def init_db():
    c = _conn.cursor()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS leads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        external_id TEXT,
        hubspot_id TEXT,
        kommo_id TEXT,
        source_system TEXT,
        pipeline TEXT,
        stage TEXT,
        deal_name TEXT,
        domain TEXT,
        company TEXT,
        contact_name TEXT,
        phone TEXT,
        email TEXT,
        owner TEXT,
        icp TEXT,
        service TEXT,
        source TEXT,
        quality TEXT,
        budget TEXT,
        status TEXT,
        created_date TEXT,
        closed_date TEXT,
        notes TEXT,
        imported_at TEXT DEFAULT (datetime('now'))
    );
    -- migration: ensure columns exist on older DBs
    """)
    # ALTER TABLE won't fail-ignore in executescript, do individually
    existing = [r['name'] for r in c.execute("PRAGMA table_info(leads)").fetchall()]
    # Simple TEXT columns
    for col in ('hubspot_id', 'kommo_id', 'sources', 'original_ids', 'enriched_at',
                'workflow_status', 'priority', 'due_date', 'assigned_at', 'remind_later'):
        if col not in existing:
            c.execute(f"ALTER TABLE leads ADD COLUMN {col} TEXT")
    # Integer / numeric columns
    for col in ('organic_traffic', 'organic_keywords', 'semrush_rank', 'paid_traffic',
                'merged_from', 'assigned_to', 'assigned_by'):
        if col not in existing:
            c.execute(f"ALTER TABLE leads ADD COLUMN {col} INTEGER")
    # Default workflow_status for assigned leads = 'new'
    c.execute("CREATE INDEX IF NOT EXISTS idx_assigned_to ON leads(assigned_to)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_workflow_status ON leads(workflow_status)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_due_date ON leads(due_date)")
    # Enrichment state table (progress tracker)
    c.execute("""CREATE TABLE IF NOT EXISTS enrichment_state (
        key TEXT PRIMARY KEY, value TEXT
    )""")
    # Users (admin + SDR managers)
    c.execute("""CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'sdr',
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT DEFAULT (datetime('now')),
        last_login TEXT
    )""")
    # Lead activities (touches, history of SDR actions)
    c.execute("""CREATE TABLE IF NOT EXISTS lead_activities (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lead_id INTEGER NOT NULL,
        user_id INTEGER,
        action_type TEXT NOT NULL,
        outcome TEXT,
        notes TEXT,
        next_action_date TEXT,
        created_at TEXT DEFAULT (datetime('now'))
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_act_lead ON lead_activities(lead_id)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_act_user ON lead_activities(user_id)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_act_created ON lead_activities(created_at)")
    c.executescript("""
    CREATE INDEX IF NOT EXISTS idx_hubspot_id ON leads(hubspot_id);
    CREATE INDEX IF NOT EXISTS idx_kommo_id ON leads(kommo_id);
    CREATE INDEX IF NOT EXISTS idx_domain ON leads(domain);
    CREATE INDEX IF NOT EXISTS idx_pipeline ON leads(pipeline);
    CREATE INDEX IF NOT EXISTS idx_source_system ON leads(source_system);
    CREATE INDEX IF NOT EXISTS idx_stage ON leads(stage);
    CREATE INDEX IF NOT EXISTS idx_icp ON leads(icp);
    CREATE INDEX IF NOT EXISTS idx_owner ON leads(owner);
    CREATE INDEX IF NOT EXISTS idx_created ON leads(created_date);
    CREATE INDEX IF NOT EXISTS idx_phone ON leads(phone);
    CREATE INDEX IF NOT EXISTS idx_email ON leads(email);
    CREATE VIRTUAL TABLE IF NOT EXISTS leads_fts USING fts5(
        deal_name, domain, company, contact_name, phone, email, notes,
        content='leads', content_rowid='id'
    );
    CREATE TRIGGER IF NOT EXISTS leads_ai AFTER INSERT ON leads BEGIN
        INSERT INTO leads_fts(rowid, deal_name, domain, company, contact_name, phone, email, notes)
        VALUES (new.id, new.deal_name, new.domain, new.company, new.contact_name, new.phone, new.email, new.notes);
    END;
    CREATE TRIGGER IF NOT EXISTS leads_ad AFTER DELETE ON leads BEGIN
        INSERT INTO leads_fts(leads_fts, rowid, deal_name, domain, company, contact_name, phone, email, notes)
        VALUES ('delete', old.id, old.deal_name, old.domain, old.company, old.contact_name, old.phone, old.email, old.notes);
    END;
    CREATE TRIGGER IF NOT EXISTS leads_au AFTER UPDATE ON leads BEGIN
        INSERT INTO leads_fts(leads_fts, rowid, deal_name, domain, company, contact_name, phone, email, notes)
        VALUES ('delete', old.id, old.deal_name, old.domain, old.company, old.contact_name, old.phone, old.email, old.notes);
        INSERT INTO leads_fts(rowid, deal_name, domain, company, contact_name, phone, email, notes)
        VALUES (new.id, new.deal_name, new.domain, new.company, new.contact_name, new.phone, new.email, new.notes);
    END;
    """)

@contextmanager
def tx():
    c = _conn.cursor()
    try:
        _conn.execute("BEGIN")
        yield c
        _conn.execute("COMMIT")
    except Exception:
        _conn.execute("ROLLBACK")
        raise

def query(sql, params=()):
    return [dict(r) for r in _conn.execute(sql, params).fetchall()]

def one(sql, params=()):
    r = _conn.execute(sql, params).fetchone()
    return dict(r) if r else None

def execute(sql, params=()):
    return _conn.execute(sql, params)

def bulk_insert(rows):
    """rows: list of dicts matching leads columns."""
    if not rows: return 0
    cols = ['external_id','hubspot_id','kommo_id','source_system','pipeline','stage','deal_name','domain','company',
            'contact_name','phone','email','owner','icp','service','source','quality','budget',
            'status','created_date','closed_date','notes','remind_later']
    placeholders = ','.join(['?']*len(cols))
    sql = f"INSERT INTO leads({','.join(cols)}) VALUES ({placeholders})"
    values = [tuple(r.get(k) for k in cols) for r in rows]
    with tx() as c:
        c.executemany(sql, values)
    return len(values)

init_db()
