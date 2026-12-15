"""Import leads from HubSpot export, Kommo multi-sheet workbook, and DRP base
into unified SQLite table.

Usage:
  python ingest.py  # imports all files from data/raw/
"""
import openpyxl, re, json, os, sys
from datetime import datetime
from db import bulk_insert, execute, query

RAW_DIR = os.environ.get("SDR_RAW", "data/raw")

def clean(v):
    if v in (None, '', 'Unassigned'): return ''
    return str(v).strip()

def extract_domain(dealname, company_domain=''):
    cd = clean(company_domain)
    if cd: return cd.lower()
    dn = clean(dealname)
    if not dn: return ''
    dn = re.sub(r'^https?://', '', dn, flags=re.I)
    dn = re.sub(r'^www\.', '', dn, flags=re.I)
    m = re.search(r'([a-zA-Z0-9][a-zA-Z0-9\-]*(?:\.[a-zA-Z0-9][a-zA-Z0-9\-]*)+)', dn)
    if m:
        d = m.group(1).lower()
        if re.match(r'^\d{1,2}\.\d{1,2}\.\d{2,4}$', d): return ''
        if not re.search(r'\.[a-z]{2,10}$', d): return ''
        return d
    return ''

def to_iso(v):
    if not v: return ''
    if isinstance(v, datetime): return v.isoformat()
    s = str(v).strip()
    # Try common formats
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d', '%d.%m.%Y', '%m/%d/%y', '%Y-%m-%dT%H:%M:%S'):
        try:
            return datetime.strptime(s, fmt).isoformat()
        except: pass
    return s

# ============== HUBSPOT ==============
def import_hubspot(path):
    """Import consolidated HubSpot xlsx (from previous export)."""
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb['SDR база'] if 'SDR база' in wb.sheetnames else wb.active
    rows = list(ws.iter_rows(values_only=True))
    headers = [str(h) if h else '' for h in rows[0]]
    idx = {h: i for i,h in enumerate(headers)}
    def g(row, name): return clean(row[idx[name]]) if name in idx and idx[name] < len(row) else ''
    out = []
    for row in rows[1:]:
        if not row[0]: continue
        deal_id = g(row, 'Deal ID')
        out.append({
            'external_id': deal_id,
            'hubspot_id': deal_id,
            'kommo_id': '',
            'remind_later': g(row, 'Contact in future') or g(row, 'Дернуть в будущем'),
            'source_system': 'hubspot',
            'pipeline': g(row, 'Pipeline'),
            'stage': 'Закрыто и нереализовано',
            'deal_name': g(row, 'Deal Name'),
            'domain': g(row, 'Domain') or extract_domain(g(row, 'Deal Name')),
            'company': g(row, 'Company Name'),
            'contact_name': (g(row, 'First Name') + ' ' + g(row, 'Last Name')).strip(),
            'phone': g(row, 'Phone'),
            'email': g(row, 'Email'),
            'owner': g(row, 'Deal Owner'),
            'icp': g(row, 'ICP'),
            'service': g(row, 'Service'),
            'source': g(row, 'Source'),
            'quality': g(row, 'Lead Quality'),
            'budget': '',
            'status': 'closed',
            'created_date': to_iso(g(row, 'Create Date')),
            'closed_date': to_iso(g(row, 'Close Date')),
            'notes': ''
        })
    n = bulk_insert(out)
    print(f"  HubSpot: imported {n}")

# ============== KOMMO ==============
KOMMO_SHEETS = {
    'Продвижение Elit-Web': 'Kommo · Elit-Web',
    'Продвижение Wezom': 'Kommo · Wezom',
    'Партнерские лиды': 'Kommo · Партнерские',
}

def kommo_sheet(wb, sheet_name, pipeline_label):
    ws = wb[sheet_name]
    rows = list(ws.iter_rows(values_only=True))
    headers = [str(h) if h else '' for h in rows[0]]
    idx = {h: i for i,h in enumerate(headers)}
    def g(row, name):
        if name not in idx or idx[name] >= len(row): return ''
        return clean(row[idx[name]])

    def combine_phones(row):
        parts = []
        for fld in ('Рабочий телефон (контакт)', 'Рабочий прямой телефон (контакт)',
                    'Мобильный телефон (контакт)', 'Домашний телефон (контакт)',
                    'Другой телефон (контакт)'):
            v = g(row, fld)
            if v: parts.append(v)
        return '; '.join(parts)

    def combine_emails(row):
        parts = []
        for fld in ('Рабочий email (контакт)', 'Личный email (контакт)', 'Другой email (контакт)'):
            v = g(row, fld)
            if v: parts.append(v)
        return '; '.join(parts)

    def combine_notes(row):
        parts = []
        for fld in ('Примечание 1','Примечание 2','Примечание 3','Примечание 4','Примечание 5'):
            v = g(row, fld)
            if v: parts.append(v)
        # Last comment summary
        all_c = g(row, 'Все коментарии')
        if all_c:
            # Take only first 500 chars
            parts.append(all_c[:500])
        return ' | '.join(parts)

    out = []
    for row in rows[1:]:
        if not row[0]: continue
        deal_name = g(row, 'Название сделки')
        site_contact = g(row, 'Сайт (контакт)')
        tags = g(row, 'Теги сделки')
        domain = extract_domain(site_contact or deal_name or tags)
        kommo_id = g(row, 'ID')
        out.append({
            'external_id': kommo_id,
            'hubspot_id': '',
            'kommo_id': kommo_id,
            'remind_later': g(row, 'Дернуть в будущем'),
            'source_system': 'kommo',
            'pipeline': pipeline_label,
            'stage': g(row, 'Этап сделки'),
            'deal_name': deal_name,
            'domain': domain,
            'company': g(row, 'Компания') or g(row, 'Компания контакта'),
            'contact_name': g(row, 'Основной контакт'),
            'phone': combine_phones(row),
            'email': combine_emails(row),
            'owner': g(row, 'Ответственный'),
            'icp': g(row, 'ICP клиента'),
            'service': g(row, 'Услуга'),
            'source': g(row, 'Source (контакт)') or g(row, 'Теги сделки'),
            'quality': g(row, 'Качество лида (EW)') or g(row, 'Качество лида (W)'),
            'budget': g(row, 'Бюджет'),
            'status': 'closed' if 'Closed' in g(row, 'Этап сделки') or 'реализ' in g(row, 'Этап сделки').lower() else 'open',
            'created_date': to_iso(g(row, 'Дата создания')),
            'closed_date': to_iso(g(row, 'Дата закрытия')),
            'notes': combine_notes(row)
        })
    n = bulk_insert(out)
    print(f"  Kommo · {sheet_name}: imported {n}")

def import_kommo(path):
    wb = openpyxl.load_workbook(path, data_only=True)
    for sheet_name, label in KOMMO_SHEETS.items():
        if sheet_name in wb.sheetnames:
            kommo_sheet(wb, sheet_name, label)

# ============== DRP full base ==============
def import_drp_full(path):
    """Full DRP base from spreadsheet (not just those with meeting)."""
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    headers = [str(h) if h else '' for h in rows[0]]
    idx = {h: i for i,h in enumerate(headers)}
    def g(row, name):
        if name not in idx or idx[name] >= len(row): return ''
        return clean(row[idx[name]])
    out = []
    for row in rows[1:]:
        site = g(row, 'Сайт')
        if not site: continue
        out.append({
            'external_id': '',
            'hubspot_id': '',
            'kommo_id': '',
            'remind_later': g(row, 'Дергнуть в будущем'),
            'source_system': 'drp_full',
            'pipeline': 'DRP (повна база)',
            'stage': g(row, 'Поточний статус'),
            'deal_name': site,
            'domain': extract_domain(site),
            'company': '',
            'contact_name': g(row, 'ПІБ'),
            'phone': g(row, 'Телефон'),
            'email': g(row, 'E-mail'),
            'owner': g(row, 'DRP контакт'),
            'icp': '',
            'service': '',
            'source': 'DRP',
            'quality': g(row, 'Причина дискваліфікації ліда'),
            'budget': '',
            'status': 'open',
            'created_date': '',
            'closed_date': '',
            'notes': ' | '.join(filter(None, [
                g(row, 'Причини відмови'), g(row, 'Посада'),
                f"Organic traffic: {g(row, 'Органический трафик (Semrush, UA, міс.)')}" if g(row, 'Органический трафик (Semrush, UA, міс.)') else '',
                g(row, 'Примітка до трафіку'), g(row, 'Дергнуть в будущем')
            ]))
        })
    n = bulk_insert(out)
    print(f"  DRP full: imported {n}")

# ============== DISPATCHER ==============
def run():
    # Clear table before full re-import
    execute("DELETE FROM leads")
    execute("DELETE FROM leads_fts")
    print(f"Scanning {RAW_DIR}/")
    if not os.path.exists(RAW_DIR):
        print(f"ERROR: {RAW_DIR} does not exist. Create it and drop xlsx files there.")
        sys.exit(1)
    for f in sorted(os.listdir(RAW_DIR)):
        path = os.path.join(RAW_DIR, f)
        low = f.lower()
        if 'hubspot' in low or 'sdr_contact' in low:
            print(f"→ {f} (HubSpot)")
            import_hubspot(path)
        elif 'kommo' in low:
            print(f"→ {f} (Kommo)")
            import_kommo(path)
        elif 'drp' in low:
            print(f"→ {f} (DRP full)")
            import_drp_full(path)
        else:
            print(f"- {f} (skipped, unknown)")
    total = query("SELECT COUNT(*) as n FROM leads")[0]['n']
    by_src = query("SELECT source_system, COUNT(*) as n FROM leads GROUP BY source_system")
    print(f"\n✅ Imported {total} leads total:")
    for s in by_src:
        print(f"   {s['source_system']}: {s['n']}")
    print("\nRunning dedupe...")
    import dedupe
    dedupe.run()

if __name__ == '__main__':
    run()
