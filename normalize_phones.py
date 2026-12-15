"""Normalize phone numbers in the leads table.

Handles:
- Excel float coercion (trailing .0): "380506118211.0" → "+380506118211"
- "#ERROR!" junk fragments
- Multiple formats: (066)996-0009 / 066 996 0009 / 38(066)9960009 / +380669960009
- Multi-phone fields (separator |)
- Dedupe within a single lead's phone field

Rules:
- 12 digits starting with 380 → +380XXXXXXXXX (UA)
- 10 digits starting with 0 → +380 + (digits[1:]) (UA short form)
- 9 digits (no country, no leading 0) → +380 + digits (UA mobile raw)
- Starts with + (any country) → keep digits, prepend +
- Everything else: tried best, fallback to digits-only with + if plausible, else skip.
"""
import re
from db import execute, query, one, tx

JUNK_TOKENS = ('#error', '#ERROR!', 'null', 'nan', 'none', 'Unassigned')

def clean_token(s):
    """Normalize a single phone fragment. Returns normalized phone or '' if junk."""
    if not s: return ''
    s = str(s).strip()
    if not s: return ''
    # Reject junk
    low = s.lower()
    for j in JUNK_TOKENS:
        if j.lower() in low:
            return ''
    # Strip Excel trailing .0 / .00
    s = re.sub(r'\.0+$', '', s)
    # Keep only digits and leading + (if any)
    has_plus = s.lstrip().startswith('+')
    digits = re.sub(r'\D+', '', s)
    if not digits:
        return ''
    # Strip international-dial-out prefix 00 (e.g. "00380..." → "380...", "0014..." → "14...")
    while digits.startswith('00') and len(digits) > 10:
        digits = digits[2:]
        has_plus = True
    # Reject if too short (less than 9 digits = definitely not a real phone)
    if len(digits) < 9:
        return ''
    # Reject if absurdly long (> 15 is ITU max)
    if len(digits) > 15:
        # Could be concatenated phones — take last 12 as fallback (UA)
        if digits[-12:].startswith('380'):
            digits = digits[-12:]
        else:
            return ''
    # Normalize UA
    if len(digits) == 12 and digits.startswith('380'):
        return '+' + digits
    if len(digits) == 11 and digits.startswith('38') and not digits.startswith('380'):
        # Rare — probably mangled, skip
        return ''
    if len(digits) == 10 and digits.startswith('0'):
        # UA 0-prefix → +380
        return '+380' + digits[1:]
    if len(digits) == 9 and digits[0] in '3456789':
        # UA mobile without 0 prefix
        return '+380' + digits
    # Has explicit + → keep international
    if has_plus:
        return '+' + digits
    # Other country code lengths
    if len(digits) in (11, 12, 13) and digits[0] in '123456789':
        # Likely international without +, prepend +
        return '+' + digits
    # Fallback: return as-is with +
    return '+' + digits if len(digits) >= 10 else ''

def normalize_phone_field(raw):
    """Takes a multi-phone string (separator |), returns normalized unique joined."""
    if not raw or raw == 'Unassigned':
        return ''
    # Split by common separators
    parts = re.split(r'[|;,\n]|\s{2,}', str(raw))
    out = []
    seen = set()
    for p in parts:
        cleaned = clean_token(p)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return ' | '.join(out)

def run():
    print("Starting phone normalization...")
    rows = query("SELECT id, phone FROM leads WHERE phone != '' AND phone IS NOT NULL")
    total = len(rows)
    changed = 0
    cleared = 0
    with tx() as c:
        for r in rows:
            new_phone = normalize_phone_field(r['phone'])
            if new_phone != r['phone']:
                c.execute("UPDATE leads SET phone = ? WHERE id = ?", (new_phone, r['id']))
                changed += 1
                if not new_phone:
                    cleared += 1
    # Rebuild FTS to pick up updated phones
    execute("INSERT INTO leads_fts(leads_fts) VALUES('rebuild')")
    # Stats
    after = one("SELECT COUNT(*) as n FROM leads WHERE phone != '' AND phone IS NOT NULL")['n']
    print(f"\n✅ Phone normalization complete:")
    print(f"   Scanned: {total}")
    print(f"   Updated: {changed}")
    print(f"   Cleared (all junk): {cleared}")
    print(f"   With phone after: {after}")

if __name__ == '__main__':
    run()
