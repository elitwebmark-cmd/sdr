"""Dedupe leads by domain.

Rules:
- Domains in SKIP_DOMAINS (instagram.com, gmail.com, wezom.com.ua etc.) are NOT deduplicated
  — each row stays as its own lead because these are aggregators/social/own sites.
- Real domains (shop.com.ua, business.ua etc.) with 2+ records: pick primary + merge contacts.
- Primary selection: most recent created_date → HubSpot > Kommo > DRP preference as tie-breaker.
- Merge: phones, emails, contact_names, external_ids, source_systems concatenated by ' | ' with unique values.

Adds columns if missing:
  sources       — pipe-separated list of source_systems merged ('hubspot | kommo | drp_full')
  merged_from   — count of records merged into this one (1 = no merge)
  original_ids  — pipe-separated original external IDs
"""
import re
from db import execute, query, one, tx

# Domains that should NOT be deduplicated — they are social networks, aggregators,
# our own sites, or placeholder values that collect many unrelated leads.
SKIP_DOMAINS = {
    # Social networks / messengers
    'instagram.com', 'facebook.com', 'youtube.com', 'youtu.be', 'tiktok.com',
    't.me', 'telegram.org', 'twitter.com', 'x.com', 'linkedin.com', 'threads.net',
    'l.threads.com', 'l.facebook.com', 'm.facebook.com', 'fb.com', 'fb.me',
    'wa.me', 'whatsapp.com', 'viber.com', 'vk.com', 'ok.ru',
    # Email providers
    'gmail.com', 'yahoo.com', 'hotmail.com', 'outlook.com', 'mail.ru',
    'ukr.net', 'icloud.com', 'protonmail.com', 'yandex.ru', 'yandex.ua',
    # Search engines
    'google.com', 'google.com.ua', 'bing.com', 'yandex.ua', 'yahoo.com',
    'duckduckgo.com',
    # Elit-Web / Wezom own sites
    'wezom.com.ua', 'wezom.pl', 'wezom.com', 'wezom.pro', 'elit-web.ua',
    'elit-web.com', 'ua.wezom.com.ua', 'elit.web.ua', 'new.elit-web.ua',
    # Marketplaces that are not leads but attribution
    'prom.ua', 'olx.ua', 'rozetka.com.ua', 'allo.ua',
    # Misc
    'canva.com', 'notion.so', 'docs.google.com', 'drive.google.com',
}

def ensure_columns():
    """Add sources, merged_from, original_ids columns if they don't exist."""
    cols = [r['name'] for r in query("PRAGMA table_info(leads)")]
    if 'sources' not in cols:
        execute("ALTER TABLE leads ADD COLUMN sources TEXT DEFAULT ''")
    if 'merged_from' not in cols:
        execute("ALTER TABLE leads ADD COLUMN merged_from INTEGER DEFAULT 1")
    if 'original_ids' not in cols:
        execute("ALTER TABLE leads ADD COLUMN original_ids TEXT DEFAULT ''")

def uniq_join(values, sep=' | '):
    """Return pipe-joined unique non-empty trimmed values, preserving order."""
    seen = set()
    out = []
    for v in values:
        if not v: continue
        for part in re.split(r'[|;,\n]', str(v)):
            p = part.strip()
            if p and p not in seen:
                seen.add(p)
                out.append(p)
    return sep.join(out)

SOURCE_RANK = {'hubspot': 3, 'kommo': 2, 'drp_full': 1}

def pick_primary(group):
    """Pick the lead that should remain. Prefer most recent created_date; on tie prefer higher SOURCE_RANK."""
    def key(r):
        rank = SOURCE_RANK.get(r.get('source_system') or '', 0)
        cd = r.get('created_date') or ''
        return (cd, rank, r['id'])
    return max(group, key=key)

def run():
    print("Starting dedupe...")
    ensure_columns()

    # Set every lead's initial sources to its source_system (if empty)
    with tx() as c:
        c.execute("UPDATE leads SET sources = source_system, original_ids = COALESCE(external_id, '') WHERE sources = '' OR sources IS NULL")

    # Get candidate groups: domains with 2+ records, excluding skip list
    placeholders = ','.join(['?']*len(SKIP_DOMAINS))
    groups_meta = query(f"""
        SELECT domain, COUNT(*) as n
        FROM leads
        WHERE domain != '' AND domain IS NOT NULL
          AND lower(domain) NOT IN ({placeholders})
        GROUP BY lower(domain) HAVING n > 1
        ORDER BY n DESC
    """, tuple(SKIP_DOMAINS))

    print(f"Found {len(groups_meta)} duplicate groups to merge")
    total_removed = 0
    for i, g in enumerate(groups_meta):
        dom = g['domain']
        # Pull all records for this domain
        group = query("SELECT * FROM leads WHERE lower(domain) = lower(?)", (dom,))
        if len(group) <= 1: continue

        primary = pick_primary(group)
        others = [r for r in group if r['id'] != primary['id']]

        # Merge contact fields
        merged_phones = uniq_join([r['phone'] for r in group])
        merged_emails = uniq_join([r['email'] for r in group])
        merged_names = uniq_join([r['contact_name'] for r in group])
        merged_sources = uniq_join([r['source_system'] for r in group])
        merged_pipelines = uniq_join([r['pipeline'] for r in group])
        merged_ids = uniq_join([r['external_id'] for r in group if r['external_id']])

        # Prefer non-empty fields from primary, fall back to any other
        def first_non_empty(field):
            v = primary.get(field) or ''
            if v: return v
            for r in group:
                if r.get(field): return r[field]
            return ''

        # Collect hubspot/kommo IDs from all members of the group
        hubspot_ids = [r.get('hubspot_id') for r in group if r.get('hubspot_id')]
        kommo_ids = [r.get('kommo_id') for r in group if r.get('kommo_id')]
        # Fallback: if column empty, infer from external_id by source_system
        for r in group:
            if not r.get('hubspot_id') and r.get('source_system') == 'hubspot' and r.get('external_id'):
                hubspot_ids.append(r['external_id'])
            if not r.get('kommo_id') and r.get('source_system') == 'kommo' and r.get('external_id'):
                kommo_ids.append(r['external_id'])
        hubspot_id = hubspot_ids[0] if hubspot_ids else ''
        kommo_id = kommo_ids[0] if kommo_ids else ''

        new_values = {
            'phone': merged_phones,
            'email': merged_emails,
            'contact_name': merged_names,
            'sources': merged_sources,
            'pipeline': primary['pipeline'] if primary['pipeline'] else merged_pipelines,
            'merged_from': len(group),
            'original_ids': merged_ids,
            'hubspot_id': hubspot_id,
            'kommo_id': kommo_id,
            'company': first_non_empty('company'),
            'icp': first_non_empty('icp'),
            'service': first_non_empty('service'),
            'source': first_non_empty('source'),
            'quality': first_non_empty('quality'),
            'owner': first_non_empty('owner'),
        }

        # Merge notes: prepend info about merges
        merge_note = f"[Злито з {len(group)} записів: {merged_sources}]"
        existing_notes = ' || '.join(filter(None, [r.get('notes','') for r in group]))
        new_values['notes'] = (merge_note + '\n' + existing_notes).strip()

        set_sql = ', '.join([f"{k} = ?" for k in new_values.keys()])
        with tx() as c:
            # Update primary
            c.execute(f"UPDATE leads SET {set_sql} WHERE id = ?",
                      list(new_values.values()) + [primary['id']])
            # Delete others
            if others:
                c.execute(f"DELETE FROM leads WHERE id IN ({','.join(['?']*len(others))})",
                          [r['id'] for r in others])
                total_removed += len(others)

        if (i+1) % 500 == 0:
            print(f"  ...processed {i+1}/{len(groups_meta)} groups, removed {total_removed} records")

    # Rebuild FTS
    print("Rebuilding FTS index...")
    execute("INSERT INTO leads_fts(leads_fts) VALUES('rebuild')")

    total = one("SELECT COUNT(*) as n FROM leads")['n']
    merged = one("SELECT COUNT(*) as n FROM leads WHERE merged_from > 1")['n']
    print(f"\n✅ Dedupe complete:")
    print(f"   Removed {total_removed} duplicate records")
    print(f"   Final total: {total} leads")
    print(f"   Merged lead groups: {merged}")

if __name__ == '__main__':
    run()
