"""One-off migration: populate hubspot_id / kommo_id columns on existing records.

Logic:
- Non-merged lead → use external_id based on source_system.
- Merged lead → parse original_ids (pipe-separated) and distinguish:
    HubSpot IDs are typically 11-12 digits (e.g. 550450208965)
    Kommo IDs are typically 8-9 digits (e.g. 75461951)
    So anything >= 10 digits → hubspot_id, < 10 digits → kommo_id.
"""
import re
from db import execute, query, one, tx

def pick_ids(id_string):
    """Returns (hubspot_id, kommo_id) parsed from a pipe-separated string."""
    hs = ''
    km = ''
    for part in re.split(r'[|,;]+', id_string or ''):
        p = part.strip()
        if not p.isdigit():
            continue
        # HubSpot IDs are 11+ digits, Kommo IDs are 8-9 digits
        if len(p) >= 10:
            if not hs: hs = p
        else:
            if not km: km = p
    return hs, km

def run():
    # Ensure columns exist (db.init_db handles this)
    cols = [r['name'] for r in query("PRAGMA table_info(leads)")]
    if 'hubspot_id' not in cols:
        execute("ALTER TABLE leads ADD COLUMN hubspot_id TEXT")
    if 'kommo_id' not in cols:
        execute("ALTER TABLE leads ADD COLUMN kommo_id TEXT")

    rows = query("""SELECT id, external_id, original_ids, source_system, sources, hubspot_id, kommo_id
                    FROM leads
                    WHERE (hubspot_id IS NULL OR hubspot_id = '')
                       OR (kommo_id IS NULL OR kommo_id = '')""")
    print(f"Migrating {len(rows)} leads...")
    updated = 0
    with tx() as c:
        for r in rows:
            hs = r.get('hubspot_id') or ''
            km = r.get('kommo_id') or ''
            # If we have original_ids (merged), parse all
            if r.get('original_ids'):
                hs2, km2 = pick_ids(r['original_ids'])
                if not hs and hs2: hs = hs2
                if not km and km2: km = km2
            # If still empty, use external_id based on source_system
            ext = r.get('external_id') or ''
            srcs = r.get('sources') or ''
            if ext and ext.isdigit():
                is_hs_system = 'hubspot' in (r.get('source_system','').lower()) or 'hubspot' in srcs.lower()
                is_km_system = 'kommo' in (r.get('source_system','').lower()) or 'kommo' in srcs.lower()
                if len(ext) >= 10 and is_hs_system and not hs:
                    hs = ext
                elif len(ext) < 10 and is_km_system and not km:
                    km = ext
            if hs != (r.get('hubspot_id') or '') or km != (r.get('kommo_id') or ''):
                c.execute("UPDATE leads SET hubspot_id=?, kommo_id=? WHERE id=?",
                          (hs or None, km or None, r['id']))
                updated += 1
    # Stats
    with_hs = one("SELECT COUNT(*) as n FROM leads WHERE hubspot_id IS NOT NULL AND hubspot_id != ''")['n']
    with_km = one("SELECT COUNT(*) as n FROM leads WHERE kommo_id IS NOT NULL AND kommo_id != ''")['n']
    with_both = one("SELECT COUNT(*) as n FROM leads WHERE hubspot_id IS NOT NULL AND hubspot_id != '' AND kommo_id IS NOT NULL AND kommo_id != ''")['n']
    print(f"\n✅ Migration complete:")
    print(f"   Updated: {updated}")
    print(f"   With HubSpot ID: {with_hs}")
    print(f"   With Kommo ID: {with_km}")
    print(f"   With both: {with_both}")

if __name__ == '__main__':
    run()
