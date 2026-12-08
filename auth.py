"""Session-based auth + permission helpers."""
from __future__ import annotations

import secrets
from functools import wraps

from flask import abort, redirect, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash


# ── Password utilities ────────────────────────────────────────────────────────

def hash_password(plain: str) -> str:
    return generate_password_hash(plain, method="pbkdf2:sha256", salt_length=16)


def verify_password(plain: str, stored: str) -> bool:
    # Support legacy plain-text passwords during migration
    if stored.startswith("pbkdf2:") or stored.startswith("scrypt:"):
        return check_password_hash(stored, plain)
    # Plain-text: verify then upgrade hash in DB
    if plain == stored:
        return True
    return False


# ── CSRF ─────────────────────────────────────────────────────────────────────

def get_csrf_token() -> str:
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(32)
    return session["csrf_token"]


def validate_csrf():
    """Call at the start of every mutating POST route."""
    token = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
    if not token or token != session.get("csrf_token"):
        abort(403)


# ── Login / Logout ────────────────────────────────────────────────────────────

def login_user(username: str, password: str) -> bool:
    import db_backup
    user = db_backup.get_user_db(username)
    if not user:
        return False
    stored = user.get("password", "")
    if not verify_password(password, stored):
        return False
    # Upgrade plain-text password to hash on first successful login
    if not (stored.startswith("pbkdf2:") or stored.startswith("scrypt:")):
        db_backup.upgrade_password_hash(username, hash_password(password))
    session["username"]     = username
    session["role"]         = user["role"]
    session["display_name"] = user["display_name"]
    session["team_name"]    = user.get("team_name", "")
    session.permanent       = True
    return True


def logout_user():
    session.clear()


# ── Permission checks ─────────────────────────────────────────────────────────

def is_manager() -> bool:
    return session.get("role") == "manager"


def can_edit_task(task_member: str) -> bool:
    if is_manager():
        return True
    return session.get("team_name") == task_member


def can_delete_task() -> bool:
    return is_manager()


def can_manage_users() -> bool:
    return is_manager()


# ── Decorators ────────────────────────────────────────────────────────────────

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "username" not in session:
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


def manager_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "username" not in session:
            return redirect(url_for("login"))
        if not is_manager():
            return redirect(url_for("dashboard"))
        return f(*args, **kwargs)
    return decorated


def member_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "username" not in session:
            return redirect(url_for("login"))
        if is_manager():
            return redirect(url_for("dashboard"))
        return f(*args, **kwargs)
    return decorated
