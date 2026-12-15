"""Cleanup leads: keep only records with real website domains.

Removes:
- Records where domain is empty AND dealname has no extractable domain
- Records whose domain is a social network / aggregator / email provider
- Records whose deal_name is just "Сайта нет..." or a phone number

Before deleting: tries to re-extract domain from dealname for records where
domain is empty — some valid domains got lost on first import because of edge cases.
"""
import re
from db import execute, query, one, tx

SKIP_DOMAINS = {
    # Social networks / messengers
    'instagram.com','facebook.com','youtube.com','youtu.be','tiktok.com',
    't.me','telegram.org','twitter.com','x.com','linkedin.com','threads.net',
    'l.threads.com','l.facebook.com','m.facebook.com','fb.com','fb.me',
    'wa.me','whatsapp.com','viber.com','vk.com','ok.ru','pinterest.com',
    # Email providers
    'gmail.com','yahoo.com','hotmail.com','outlook.com','mail.ru',
    'ukr.net','i.ua','icloud.com','protonmail.com','yandex.ru','yandex.ua',
    # Search / Google-hosted
    'google.com','google.com.ua','bing.com','duckduckgo.com',
    'sites.google.com','docs.google.com','drive.google.com','forms.google.com',
    # Marketplaces (attribution, not lead site)
    'prom.ua','olx.ua','rozetka.com.ua','allo.ua','epicentrk.ua',
    # Elit-Web / Wezom own sites
    'wezom.com.ua','wezom.pl','wezom.com','wezom.pro','elit-web.ua',
    'elit-web.com','ua.wezom.com.ua','elit.web.ua','new.elit-web.ua',
    # Design / SaaS / tools
    'canva.com','notion.so','behance.net','dribbble.com','medium.com',
    'substack.com','wordpress.com','wix.com','shopify.com',
    'app-eu1.hubspot.com','clutch.co','etsy.com',
    # Marketplaces (misc)
    'ria.com','auto.ria.com',
}

# Deal names that indicate "no site" or useless placeholders
EMPTY_DEAL_PATTERNS = [
    re.compile(r'сайта\s*нет', re.I),
    re.compile(r'сайта\s*немає', re.I),
    re.compile(r'нет\s*сайта', re.I),
    re.compile(r'немає\s*сайту', re.I),
    re.compile(r'без\s*сайта', re.I),
    re.compile(r'без\s*сайту', re.I),
    # Phone-only dealname
    re.compile(r'^телефонный\s*звонок', re.I),
    re.compile(r'^звонок\s*от', re.I),
    # Popup form placeholders
    re.compile(r'popup-service', re.I),
    re.compile(r'form-offer$', re.I),
    re.compile(r'form-callback', re.I),
    re.compile(r'form-service', re.I),
    re.compile(r'^seo-form', re.I),
    re.compile(r'сделка\s*#\d+', re.I),
]

def extract_domain(text):
    """Best-effort domain extraction from any text."""
    if not text:
        return ''
    s = str(text).strip()
    # Strip emojis / checkmarks at start
    s = re.sub(r'^[^\w\d]+', '', s)
    s = re.sub(r'^https?://', '', s, flags=re.I)
    s = re.sub(r'^www\.', '', s, flags=re.I)
    m = re.search(r'([a-zA-Z0-9][a-zA-Z0-9\-]{0,62}(?:\.[a-zA-Z0-9][a-zA-Z0-9\-]{0,62})+)', s)
    if m:
        d = m.group(1).lower().rstrip('.-')
        # Must end with valid TLD
        if not re.search(r'\.[a-z]{2,10}$', d):
            return ''
        # Must not be a date
        if re.match(r'^\d{1,4}\.\d{1,2}(\.\d{1,4})?$', d):
            return ''
        return d
    return ''

def is_empty_dealname(name):
    if not name: return True
    for pat in EMPTY_DEAL_PATTERNS:
        if pat.search(name):
            return True
    # Pure digits / phone number
    if re.match(r'^[\+\d\s\(\)\-]+$', name.strip()):
        return True
    return False

def run():
    print("Starting cleanup...")
    before = one("SELECT COUNT(*) as n FROM leads")['n']

    # Step 1: try to re-extract domain for leads without one
    print("Step 1/3: Re-extract domains from dealname...")
    no_dom = query("SELECT id, deal_name FROM leads WHERE domain = '' OR domain IS NULL")
    recovered = 0
    with tx() as c:
        for r in no_dom:
            new_dom = extract_domain(r['deal_name'])
            if new_dom and new_dom.lower() not in SKIP_DOMAINS:
                c.execute("UPDATE leads SET domain = ? WHERE id = ?", (new_dom, r['id']))
                recovered += 1
    print(f"  Recovered domain for {recovered} leads from dealname")

    # Step 2: Delete records with social/aggregator domains
    print("Step 2/3: Delete social/aggregator/email-provider domains...")
    placeholders = ','.join(['?']*len(SKIP_DOMAINS))
    with tx() as c:
        deleted_social = c.execute(
            f"DELETE FROM leads WHERE lower(domain) IN ({placeholders})",
            tuple(SKIP_DOMAINS)
        ).rowcount
    print(f"  Deleted {deleted_social} social/aggregator records")

    # Step 3: Delete records with no domain AND empty/junk dealname
    print("Step 3/3: Delete records without domain and with placeholder dealnames...")
    candidates = query("SELECT id, deal_name FROM leads WHERE domain = '' OR domain IS NULL")
    deleted_empty = 0
    with tx() as c:
        for r in candidates:
            if is_empty_dealname(r['deal_name']):
                c.execute("DELETE FROM leads WHERE id = ?", (r['id'],))
                deleted_empty += 1
    print(f"  Deleted {deleted_empty} empty/junk records")

    # Final: delete remaining no-domain if deal_name has no domain-like text
    print("Final: Delete remaining records without any domain...")
    remaining = query("SELECT id, deal_name FROM leads WHERE domain = '' OR domain IS NULL")
    deleted_final = 0
    with tx() as c:
        for r in remaining:
            # If dealname doesn't contain a plausible domain, delete
            if not extract_domain(r['deal_name']):
                c.execute("DELETE FROM leads WHERE id = ?", (r['id'],))
                deleted_final += 1
    print(f"  Deleted {deleted_final} remaining no-domain records")

    # Rebuild FTS
    print("Rebuilding FTS index...")
    execute("INSERT INTO leads_fts(leads_fts) VALUES('rebuild')")

    after = one("SELECT COUNT(*) as n FROM leads")['n']
    print(f"\n✅ Cleanup complete:")
    print(f"   Before: {before}")
    print(f"   After:  {after}")
    print(f"   Removed: {before - after} ({(before-after)*100//before}%)")
    print(f"   Domain recovered: {recovered}")

if __name__ == '__main__':
    run()
