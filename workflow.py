"""SDR workflow helpers: statuses, action types, outcome → status mapping."""
import db
from datetime import datetime

# Workflow statuses (lifecycle of a lead in SDR work)
STATUSES = [
    ("new", "🆕 Новий", "#5A3F8C"),
    ("in_progress", "⏳ В роботі", "#856404"),
    ("meeting_booked", "📅 Мітинг", "#0F6E56"),
    ("qualified", "🎯 SQL (sales)", "#0F6E56"),
    ("no_answer", "📞 Не відповідає", "#5A5A5A"),
    ("not_interested", "❌ Не цікаво", "#9F2D26"),
    ("bad_contact", "⚠ Поганий контакт", "#9F2D26"),
    ("snoozed", "😴 Відкладено", "#0C5460"),
    ("won", "💰 Won", "#0F6E56"),
    ("lost", "☠ Lost", "#9F2D26"),
]
STATUS_LABEL = {k: lbl for k, lbl, _ in STATUSES}
STATUS_COLOR = {k: c for k, _, c in STATUSES}

# Action types SDR can log
ACTION_TYPES = [
    ("call_attempted", "📞 Call — не додзвонився"),
    ("call_connected", "📞 Call — поговорили"),
    ("email_sent", "✉️ Email — надіслав"),
    ("email_replied", "✉️ Email — відповіли"),
    ("linkedin_sent", "💼 LinkedIn — надіслав"),
    ("linkedin_replied", "💼 LinkedIn — відповіли"),
    ("meeting_booked", "📅 Мітинг — записано"),
    ("meeting_held", "📅 Мітинг — проведено"),
    ("meeting_canceled", "📅 Мітинг — скасовано"),
    ("proposal_sent", "📄 КП — надіслав"),
    ("note", "📝 Нотатка"),
    ("closed_won", "💰 Won (укладено угоду)"),
    ("closed_lost", "☠ Lost (остаточно відмовив)"),
    ("snoozed", "😴 Відкласти на потім"),
]
ACTION_LABEL = {k: lbl for k, lbl in ACTION_TYPES}

# Outcomes (optional dropdown within action)
OUTCOMES = [
    ("connected", "✓ Connected"),
    ("no_answer", "📞 No answer"),
    ("interested", "🔥 Interested"),
    ("not_interested", "❌ Not interested"),
    ("follow_up", "⏳ Follow up"),
    ("meeting_set", "📅 Meeting set"),
    ("wrong_contact", "⚠ Wrong contact"),
    ("do_not_call", "🚫 Do not call"),
]

# Mapping: when SDR adds an action, auto-update workflow_status
ACTION_TO_STATUS = {
    "meeting_booked": "meeting_booked",
    "meeting_held": "meeting_booked",
    "closed_won": "won",
    "closed_lost": "lost",
    "snoozed": "snoozed",
    "proposal_sent": "qualified",
}

OUTCOME_TO_STATUS = {
    "no_answer": "no_answer",
    "not_interested": "not_interested",
    "wrong_contact": "bad_contact",
    "do_not_call": "bad_contact",
    "meeting_set": "meeting_booked",
    "interested": "in_progress",
    "follow_up": "in_progress",
    "connected": "in_progress",
}

def add_activity(lead_id, user_id, action_type, outcome='', notes='', next_action_date=''):
    """Record a touch + auto-update lead workflow_status + due_date."""
    db.execute("""INSERT INTO lead_activities(lead_id, user_id, action_type, outcome, notes, next_action_date)
                  VALUES (?,?,?,?,?,?)""",
               (lead_id, user_id, action_type, outcome or None, notes or None, next_action_date or None))

    # Determine new status: outcome wins over action_type
    new_status = OUTCOME_TO_STATUS.get(outcome) or ACTION_TO_STATUS.get(action_type) or "in_progress"
    updates = ["workflow_status = ?"]
    params = [new_status]
    if next_action_date:
        updates.append("due_date = ?")
        params.append(next_action_date)
    params.append(lead_id)
    db.execute(f"UPDATE leads SET {', '.join(updates)} WHERE id = ?", params)

def get_activities(lead_id, limit=50):
    return db.query("""SELECT a.*, u.name as user_name
                       FROM lead_activities a
                       LEFT JOIN users u ON u.id = a.user_id
                       WHERE lead_id = ?
                       ORDER BY created_at DESC
                       LIMIT ?""", (lead_id, limit))

def recent_feed(limit=100):
    """Activity feed for admin — all SDRs, recent first."""
    return db.query("""SELECT a.*, u.name as user_name, l.domain, l.deal_name, l.id as lead_id
                       FROM lead_activities a
                       LEFT JOIN users u ON u.id = a.user_id
                       LEFT JOIN leads l ON l.id = a.lead_id
                       ORDER BY a.created_at DESC
                       LIMIT ?""", (limit,))

def sdr_stats(user_id):
    """KPI dict for one SDR."""
    assigned = db.one("SELECT COUNT(*) as n FROM leads WHERE assigned_to = ?", (user_id,))['n']
    in_prog = db.one("SELECT COUNT(*) as n FROM leads WHERE assigned_to = ? AND workflow_status = 'in_progress'", (user_id,))['n']
    new_leads = db.one("SELECT COUNT(*) as n FROM leads WHERE assigned_to = ? AND (workflow_status = 'new' OR workflow_status IS NULL)", (user_id,))['n']
    meetings = db.one("SELECT COUNT(*) as n FROM leads WHERE assigned_to = ? AND workflow_status IN ('meeting_booked','qualified','won')", (user_id,))['n']
    rejected = db.one("SELECT COUNT(*) as n FROM leads WHERE assigned_to = ? AND workflow_status IN ('not_interested','bad_contact','lost')", (user_id,))['n']
    today_due = db.one("""SELECT COUNT(*) as n FROM leads
                           WHERE assigned_to = ? AND due_date <= date('now')
                           AND workflow_status NOT IN ('won','lost','not_interested','bad_contact','qualified')""",
                        (user_id,))['n']
    touches_week = db.one("""SELECT COUNT(*) as n FROM lead_activities
                             WHERE user_id = ? AND created_at >= datetime('now','-7 days')""",
                          (user_id,))['n']
    stuck = db.one("""SELECT COUNT(*) as n FROM leads
                      WHERE assigned_to = ? AND workflow_status NOT IN ('won','lost','not_interested','bad_contact','qualified')
                      AND (id NOT IN (SELECT lead_id FROM lead_activities WHERE user_id = ? AND created_at >= datetime('now','-3 days')))""",
                   (user_id, user_id))['n']
    return {
        "assigned": assigned, "in_progress": in_prog, "new": new_leads,
        "meetings": meetings, "rejected": rejected,
        "today_due": today_due, "touches_week": touches_week, "stuck": stuck,
    }

def bulk_assign(lead_ids, sdr_id, admin_id):
    """Assign many leads at once."""
    if not lead_ids: return 0
    placeholders = ','.join(['?']*len(lead_ids))
    db.execute(f"""UPDATE leads
                   SET assigned_to = ?, assigned_by = ?, assigned_at = datetime('now'),
                       workflow_status = COALESCE(workflow_status, 'new')
                   WHERE id IN ({placeholders})""",
               [sdr_id, admin_id] + list(lead_ids))
    return len(lead_ids)

def unassign(lead_ids):
    if not lead_ids: return 0
    placeholders = ','.join(['?']*len(lead_ids))
    db.execute(f"""UPDATE leads
                   SET assigned_to = NULL, assigned_by = NULL, assigned_at = NULL
                   WHERE id IN ({placeholders})""", list(lead_ids))
    return len(lead_ids)
