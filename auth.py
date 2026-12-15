"""Session-based authentication + password hashing.

Uses PBKDF2-SHA256 (stdlib hashlib) — no external deps.
Session stored in signed cookie (itsdangerous).
"""
import hashlib, os, secrets
from datetime import datetime
from fastapi import Request, HTTPException, Depends
from itsdangerous import URLSafeSerializer, BadSignature
import db

SECRET_KEY = os.environ.get("SDR_SECRET_KEY", "change-me-in-production-" + secrets.token_hex(8))
SESSION_COOKIE = "sdr_session"
serializer = URLSafeSerializer(SECRET_KEY, salt="sdr-auth")

# ========== PASSWORD HASHING ==========
def hash_password(password: str) -> str:
    """PBKDF2-SHA256, 240k iterations (OWASP 2023 recommendation)."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, 240000)
    return f"pbkdf2$240000${salt.hex()}${dk.hex()}"

def verify_password(password: str, stored: str) -> bool:
    if not stored or not stored.startswith('pbkdf2$'):
        return False
    try:
        _, iters, salt_hex, hash_hex = stored.split('$')
        salt = bytes.fromhex(salt_hex)
        dk = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, int(iters))
        return secrets.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False

# ========== USERS CRUD ==========
def create_user(name, email, password, role='sdr', active=True):
    email = email.strip().lower()
    db.execute(
        "INSERT INTO users(name, email, password_hash, role, active) VALUES (?,?,?,?,?)",
        (name.strip(), email, hash_password(password), role, 1 if active else 0)
    )

def get_user_by_email(email):
    return db.one("SELECT * FROM users WHERE lower(email) = ? AND active = 1", (email.strip().lower(),))

def get_user(user_id):
    return db.one("SELECT * FROM users WHERE id = ? AND active = 1", (user_id,))

def all_users(include_inactive=False):
    if include_inactive:
        return db.query("SELECT id, name, email, role, active, created_at, last_login FROM users ORDER BY role, name")
    return db.query("SELECT id, name, email, role, active, created_at, last_login FROM users WHERE active=1 ORDER BY role, name")

def all_sdrs():
    return db.query("SELECT id, name FROM users WHERE active=1 AND role='sdr' ORDER BY name")

def touch_login(user_id):
    db.execute("UPDATE users SET last_login = datetime('now') WHERE id = ?", (user_id,))

def set_password(user_id, new_password):
    db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new_password), user_id))

def set_active(user_id, active):
    db.execute("UPDATE users SET active = ? WHERE id = ?", (1 if active else 0, user_id))

# ========== SESSION COOKIES ==========
def make_session(user_id: int) -> str:
    return serializer.dumps({"uid": user_id})

def read_session(token: str):
    try:
        data = serializer.loads(token)
        return data.get("uid")
    except BadSignature:
        return None

# ========== BOOTSTRAP ==========
def ensure_initial_admin():
    """If no admin exists, create one from SDR_ADMIN_EMAIL + SDR_ADMIN_PASS env vars."""
    existing = db.one("SELECT COUNT(*) as n FROM users WHERE role = 'admin'")
    if existing and existing['n'] > 0:
        return
    email = os.environ.get("SDR_ADMIN_EMAIL", "").strip()
    passwd = os.environ.get("SDR_ADMIN_PASS", "").strip()
    name = os.environ.get("SDR_ADMIN_NAME", "Admin").strip()
    if email and passwd:
        try:
            create_user(name, email, passwd, role='admin')
            print(f"[auth] Created initial admin: {email}")
        except Exception as e:
            print(f"[auth] Could not create admin: {e}")
    else:
        print("[auth] No admin exists. Set SDR_ADMIN_EMAIL + SDR_ADMIN_PASS env vars and restart to create one.")

# ========== FASTAPI DEPENDENCIES ==========
def current_user(request: Request):
    """Return user dict or None if not logged in."""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    uid = read_session(token)
    if not uid:
        return None
    return get_user(uid)

def require_user(request: Request):
    """Dependency: must be logged in."""
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return user

def require_admin(request: Request):
    """Dependency: must be admin."""
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    if user['role'] != 'admin':
        raise HTTPException(status_code=403, detail="Admin only")
    return user
