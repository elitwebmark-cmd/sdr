"""Semrush enrichment — fetch organic traffic, keywords, Semrush rank for each unique domain.

Uses Semrush API directly (not MCP). Needs SEMRUSH_API_KEY env var.

Cost: ~10 API units per domain per database (ua by default).
For 17K domains: ~170 000 units. Takes ~20 min with concurrency=5.

Usage:
  python enrich_semrush.py           # enrich all unique domains not yet fetched
  python enrich_semrush.py --limit 100  # pilot on first 100
  python enrich_semrush.py --refresh    # re-fetch all, ignore cache
"""
import os, sys, httpx, asyncio, time
from datetime import datetime, timedelta
from db import execute, query, one, tx

SEMRUSH_KEY = os.environ.get("SEMRUSH_API_KEY", "")
SEMRUSH_DB = os.environ.get("SEMRUSH_DB", "ua")  # Ukrainian database
SEMRUSH_URL = "https://api.semrush.com/"
CONCURRENCY = int(os.environ.get("SEMRUSH_CONCURRENCY", "5"))
CACHE_DAYS = int(os.environ.get("SEMRUSH_CACHE_DAYS", "30"))  # skip if enriched < 30 days ago

# Column → Semrush abbreviation mapping (compact API response)
COLUMNS = "Dn,Rk,Or,Ot,Oc,Ad,At,Ac"
# Dn=Domain, Rk=Rank, Or=Organic Keywords, Ot=Organic Traffic, Oc=Organic Traffic Cost
# Ad=Paid Keywords, At=Paid Traffic, Ac=Paid Traffic Cost

def ensure_columns():
    """Add traffic/rank/enriched_at columns if missing."""
    cols = [r['name'] for r in query("PRAGMA table_info(leads)")]
    if 'organic_traffic' not in cols:
        execute("ALTER TABLE leads ADD COLUMN organic_traffic INTEGER DEFAULT NULL")
    if 'organic_keywords' not in cols:
        execute("ALTER TABLE leads ADD COLUMN organic_keywords INTEGER DEFAULT NULL")
    if 'semrush_rank' not in cols:
        execute("ALTER TABLE leads ADD COLUMN semrush_rank INTEGER DEFAULT NULL")
    if 'paid_traffic' not in cols:
        execute("ALTER TABLE leads ADD COLUMN paid_traffic INTEGER DEFAULT NULL")
    if 'enriched_at' not in cols:
        execute("ALTER TABLE leads ADD COLUMN enriched_at TEXT DEFAULT NULL")
    # Progress-tracking table
    execute("""CREATE TABLE IF NOT EXISTS enrichment_state (
        key TEXT PRIMARY KEY,
        value TEXT
    )""")

def set_state(key, value):
    execute("INSERT OR REPLACE INTO enrichment_state(key, value) VALUES(?, ?)", (key, str(value)))

def get_state(key, default=""):
    r = one("SELECT value FROM enrichment_state WHERE key=?", (key,))
    return r['value'] if r else default

async def fetch_one(client: httpx.AsyncClient, domain: str):
    """Fetch Semrush data for one domain. Returns dict or None."""
    try:
        r = await client.get(SEMRUSH_URL, params={
            "type": "domain_ranks",
            "key": SEMRUSH_KEY,
            "domain": domain,
            "database": SEMRUSH_DB,
            "export_columns": COLUMNS,
        })
        if r.status_code != 200:
            return {"error": f"HTTP {r.status_code}"}
        text = r.text.strip()
        # "ERROR 50 :: NOTHING FOUND" means no data — zero traffic
        if text.startswith("ERROR"):
            if "NOTHING FOUND" in text:
                return {"organic_traffic": 0, "organic_keywords": 0, "semrush_rank": None, "paid_traffic": 0}
            return {"error": text[:200]}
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
        return {"error": str(e)[:200]}

async def run_async(limit=None, refresh=False):
    if not SEMRUSH_KEY:
        print("ERROR: SEMRUSH_API_KEY env var not set")
        return
    ensure_columns()

    # Pick unique domains to enrich
    cutoff = (datetime.utcnow() - timedelta(days=CACHE_DAYS)).isoformat()
    if refresh:
        where = "WHERE domain != '' AND domain IS NOT NULL"
    else:
        where = f"WHERE domain != '' AND domain IS NOT NULL AND (enriched_at IS NULL OR enriched_at < '{cutoff}')"
    sql = f"SELECT DISTINCT domain FROM leads {where} ORDER BY domain"
    if limit:
        sql += f" LIMIT {limit}"
    domains = [r['domain'] for r in query(sql)]
    total = len(domains)
    if not total:
        print("Nothing to enrich.")
        return

    set_state("status", "running")
    set_state("started_at", datetime.utcnow().isoformat())
    set_state("total", total)
    set_state("done", 0)
    set_state("errors", 0)

    print(f"Enriching {total} domains (database: {SEMRUSH_DB}, cache: {CACHE_DAYS}d)...")
    print(f"Estimated cost: {total*10} API units")

    sem = asyncio.Semaphore(CONCURRENCY)
    done = [0]
    errors = [0]
    start = time.time()

    async with httpx.AsyncClient(timeout=30) as client:
        async def worker(dom):
            async with sem:
                res = await fetch_one(client, dom)
                if "error" in res:
                    errors[0] += 1
                    # Still mark enriched_at so we don't retry hopeless errors
                    with tx() as c:
                        c.execute("UPDATE leads SET enriched_at=? WHERE domain=?",
                                  (datetime.utcnow().isoformat(), dom))
                else:
                    with tx() as c:
                        c.execute("""UPDATE leads SET
                            organic_traffic=?, organic_keywords=?,
                            semrush_rank=?, paid_traffic=?, enriched_at=?
                            WHERE domain=?""",
                            (res.get("organic_traffic"), res.get("organic_keywords"),
                             res.get("semrush_rank"), res.get("paid_traffic"),
                             datetime.utcnow().isoformat(), dom))
                done[0] += 1
                if done[0] % 50 == 0 or done[0] == total:
                    elapsed = time.time() - start
                    rate = done[0] / elapsed if elapsed > 0 else 0
                    eta = (total - done[0]) / rate if rate > 0 else 0
                    print(f"  {done[0]}/{total} ({done[0]*100//total}%) · {errors[0]} errors · {rate:.1f}/s · ETA {int(eta)}s")
                    set_state("done", done[0])
                    set_state("errors", errors[0])
        await asyncio.gather(*[worker(d) for d in domains])

    set_state("status", "completed")
    set_state("finished_at", datetime.utcnow().isoformat())
    set_state("done", done[0])
    set_state("errors", errors[0])

    # Stats
    with_traffic = one("SELECT COUNT(*) as n FROM leads WHERE organic_traffic > 0")['n']
    print(f"\n✅ Enrichment complete:")
    print(f"   Processed: {done[0]}")
    print(f"   Errors: {errors[0]}")
    print(f"   With organic traffic > 0: {with_traffic}")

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
