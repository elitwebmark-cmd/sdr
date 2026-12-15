"""Semrush enrichment — fetch organic traffic, keywords, Semrush rank for each unique domain.

Safe for background execution:
- Dedicated SQLite connection inside the worker thread (no sharing with FastAPI connection)
- Batched writes (flush every 50 processed)
- Per-domain try/except so one bad domain doesn't kill the run
- Progress snapshots to enrichment_state every 10 domains

Usage:
  python enrich_semrush.py              # enrich all unique domains not fetched in last 30 days
  python enrich_semrush.py --limit 100  # pilot
  python enrich_semrush.py --refresh    # ignore cache, re-fetch everything
"""
import os, sys, httpx, asyncio, time, sqlite3
from datetime import datetime, timedelta

DB_PATH = os.environ.get("SDR_DB", "data/sdr.db")
SEMRUSH_KEY = os.environ.get("SEMRUSH_API_KEY", "")
SEMRUSH_DB = os.environ.get("SEMRUSH_DB", "ua")
SEMRUSH_URL = "https://api.semrush.com/"
CONCURRENCY = int(os.environ.get("SEMRUSH_CONCURRENCY", "3"))
CACHE_DAYS = int(os.environ.get("SEMRUSH_CACHE_DAYS", "30"))
BATCH_SIZE = 50  # how many results to flush at once
COLUMNS = "Dn,Rk,Or,Ot,Oc,Ad,At,Ac"


def _new_conn():
    """Separate connection for the worker thread (never share with main thread)."""
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def ensure_columns(conn):
    cols = [r[1] for r in conn.execute("PRAGMA table_info(leads)").fetchall()]
    for col in ('organic_traffic', 'organic_keywords', 'semrush_rank', 'paid_traffic'):
        if col not in cols:
            try: conn.execute(f"ALTER TABLE leads ADD COLUMN {col} INTEGER")
            except: pass
    if 'enriched_at' not in cols:
        try: conn.execute("ALTER TABLE leads ADD COLUMN enriched_at TEXT")
        except: pass
    conn.execute("""CREATE TABLE IF NOT EXISTS enrichment_state (
        key TEXT PRIMARY KEY, value TEXT
    )""")


def set_state(conn, key, value):
    try:
        conn.execute("INSERT OR REPLACE INTO enrichment_state(key, value) VALUES(?, ?)",
                     (key, str(value)))
    except Exception as e:
        print(f"[state] {e}")


async def fetch_one(client, domain):
    try:
        r = await client.get(SEMRUSH_URL, params={
            "type": "domain_ranks",
            "key": SEMRUSH_KEY,
            "domain": domain,
            "database": SEMRUSH_DB,
            "export_columns": COLUMNS,
        })
        if r.status_code != 200:
            return {"_error": f"HTTP {r.status_code}"}
        text = r.text.strip()
        if text.startswith("ERROR"):
            if "NOTHING FOUND" in text:
                return {"organic_traffic": 0, "organic_keywords": 0, "semrush_rank": None, "paid_traffic": 0}
            return {"_error": text[:200]}
        lines = text.split('\n')
        if len(lines) < 2:
            return {"organic_traffic": 0, "organic_keywords": 0, "semrush_rank": None, "paid_traffic": 0}
        headers = lines[0].split(';')
        values = lines[1].split(';')
        row = dict(zip(headers, values))
        def to_int(v):
            try: return int(float(v))
            except: return None
        return {
            "organic_traffic": to_int(row.get("Organic Traffic")),
            "organic_keywords": to_int(row.get("Organic Keywords")),
            "semrush_rank": to_int(row.get("Rank")),
            "paid_traffic": to_int(row.get("Adwords Traffic") or row.get("Paid Traffic")),
        }
    except Exception as e:
        return {"_error": str(e)[:200]}


def flush_batch(conn, batch):
    """Write a batch of results atomically. batch is list of (domain, data_dict)."""
    if not batch:
        return
    now = datetime.utcnow().isoformat()
    try:
        conn.execute("BEGIN")
        for domain, data in batch:
            if "_error" in data:
                conn.execute("UPDATE leads SET enriched_at=? WHERE domain=?", (now, domain))
            else:
                conn.execute("""UPDATE leads SET
                    organic_traffic=?, organic_keywords=?, semrush_rank=?, paid_traffic=?, enriched_at=?
                    WHERE domain=?""",
                    (data.get("organic_traffic"), data.get("organic_keywords"),
                     data.get("semrush_rank"), data.get("paid_traffic"), now, domain))
        conn.execute("COMMIT")
    except Exception as e:
        try: conn.execute("ROLLBACK")
        except: pass
        print(f"[flush] {e}")


async def run_async(limit=None, refresh=False):
    if not SEMRUSH_KEY:
        print("ERROR: SEMRUSH_API_KEY env var not set")
        return
    conn = _new_conn()
    try:
        ensure_columns(conn)

        cutoff = (datetime.utcnow() - timedelta(days=CACHE_DAYS)).isoformat()
        if refresh:
            where = "WHERE domain != '' AND domain IS NOT NULL"
        else:
            where = f"WHERE domain != '' AND domain IS NOT NULL AND (enriched_at IS NULL OR enriched_at < '{cutoff}')"
        sql = f"SELECT DISTINCT domain FROM leads {where} ORDER BY domain"
        if limit:
            sql += f" LIMIT {limit}"
        domains = [r[0] for r in conn.execute(sql).fetchall()]
        total = len(domains)

        if not total:
            set_state(conn, "status", "idle")
            print("Nothing to enrich.")
            return

        set_state(conn, "status", "running")
        set_state(conn, "started_at", datetime.utcnow().isoformat())
        set_state(conn, "finished_at", "")
        set_state(conn, "total", total)
        set_state(conn, "done", 0)
        set_state(conn, "errors", 0)
        print(f"Enriching {total} domains · concurrency={CONCURRENCY} · batch={BATCH_SIZE}")
        print(f"Estimated cost: {total*10} API units")

        sem = asyncio.Semaphore(CONCURRENCY)
        results_queue = []  # list of (domain, data)
        done = [0]
        errors = [0]
        start = time.time()

        async with httpx.AsyncClient(timeout=30, limits=httpx.Limits(max_connections=CONCURRENCY*2)) as client:
            async def worker(dom):
                async with sem:
                    res = await fetch_one(client, dom)
                    if "_error" in res:
                        errors[0] += 1
                    results_queue.append((dom, res))
                    done[0] += 1
                    # Flush in batches
                    if len(results_queue) >= BATCH_SIZE:
                        batch = results_queue[:BATCH_SIZE]
                        del results_queue[:BATCH_SIZE]
                        flush_batch(conn, batch)
                        set_state(conn, "done", done[0])
                        set_state(conn, "errors", errors[0])
                        elapsed = time.time() - start
                        rate = done[0] / elapsed if elapsed > 0 else 0
                        eta = (total - done[0]) / rate if rate > 0 else 0
                        print(f"  {done[0]}/{total} ({done[0]*100//total}%) · {errors[0]} err · {rate:.1f}/s · ETA {int(eta)}s")

            await asyncio.gather(*[worker(d) for d in domains], return_exceptions=True)

        # Flush remaining
        if results_queue:
            flush_batch(conn, results_queue)

        set_state(conn, "status", "completed")
        set_state(conn, "finished_at", datetime.utcnow().isoformat())
        set_state(conn, "done", done[0])
        set_state(conn, "errors", errors[0])

        with_tr = conn.execute("SELECT COUNT(*) FROM leads WHERE organic_traffic > 0").fetchone()[0]
        print(f"\n✅ Done · {done[0]} processed · {errors[0]} errors · {with_tr} have traffic > 0")
    finally:
        try: conn.close()
        except: pass


def run(limit=None, refresh=False):
    asyncio.run(run_async(limit=limit, refresh=refresh))


if __name__ == '__main__':
    args = sys.argv[1:]
    limit = None
    refresh = False
    for i, a in enumerate(args):
        if a == '--limit' and i+1 < len(args):
            limit = int(args[i+1])
        elif a == '--refresh':
            refresh = True
    run(limit=limit, refresh=refresh)
