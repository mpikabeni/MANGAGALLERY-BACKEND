import re
import time
from datetime import datetime

from flask import Blueprint, jsonify, request

from database import db
from models.role import Role
from models.user import User
from config import Config
from utils.authz import current_user, is_admin, require_admin
from utils.http import fail, like_pattern, paginate, search_term
from utils.security import clean_text, is_safe_url

users_bp = Blueprint("users", __name__)
STATUSES = {"active", "inactive", "suspended", "banned"}


def _protected(user):
    """The administrator account cannot be edited, disabled, demoted or deleted through the API."""
    return is_admin(user)


@users_bp.get("/")
@require_admin
def list_users():
    q = User.query
    term = search_term()
    if term:
        p = like_pattern(term)
        q = q.filter(db.or_(User.username.ilike(p, escape="\\"), User.first_name.ilike(p, escape="\\"),
                            User.last_name.ilike(p, escape="\\"), User.email.ilike(p, escape="\\")))
    role = request.args.get("role")
    if role == "admin":
        q = q.filter(db.or_(User.role == "admin", User.is_full_admin.is_(True)))
    elif role == "moderator":
        q = q.filter(User.is_moderator.is_(True), User.is_full_admin.is_(False), User.role != "admin")
    elif role == "user":
        q = q.filter(User.is_moderator.is_(False), User.is_full_admin.is_(False), User.role != "admin")
    if request.args.get("status") in STATUSES:
        q = q.filter(User.status == request.args["status"])
    return paginate(q.order_by(User.id), lambda u: u.to_dict(), key="users")


# ------------------------------------------------------------------ accounts that blocked the bot
# Telegram has no list of the people who blocked a bot: the only way to know is to try to reach each account. `sendChatAction`
# ("typing") is used: it sends no message and shows nothing unless that chat is open. The check is done in small batches driven by
# the admin page (progress bar), so it works with several workers and never runs longer than a request may.
_PURGEABLE = ("blocked", "deactivated")      # "unreachable" (never pressed Start) are active mini-app users: never purged


def _bot_state(description):
    d = (description or "").lower()
    if "blocked by the user" in d:
        return "blocked"
    if "deactivated" in d:
        return "deactivated"
    if "chat not found" in d or "can't initiate" in d or "cannot initiate" in d:
        return "unreachable"
    return None


def _scan_candidates():
    q = User.query.filter(User.telegram_id.isnot(None))
    if Config.ADMIN_TELEGRAM_ID:
        q = q.filter(User.telegram_id != Config.ADMIN_TELEGRAM_ID)
    return q


@users_bp.get("/bot-status")
@require_admin
def bot_status():
    rows = dict(db.session.query(User.bot_status, db.func.count(User.id)).group_by(User.bot_status).all())
    total = _scan_candidates().count()
    return jsonify(success=True, total=total, blocked=rows.get("blocked", 0), deactivated=rows.get("deactivated", 0),
                   unreachable=rows.get("unreachable", 0), ok=rows.get("ok", 0), unchecked=rows.get(None, 0))


@users_bp.post("/bot-scan")
@require_admin
def bot_scan():
    """Checks up to `limit` accounts after `after_id` (≈20 per second, 20 s maximum). Call again with `next_after_id` until it is null."""
    from services.telegram_service import TelegramError, tg_call
    if not Config.TELEGRAM_BOT_TOKEN:
        return fail("Le bot Telegram n'est pas configuré (TELEGRAM_BOT_TOKEN).", 400)
    data = request.get_json(silent=True) or {}
    try:
        after = max(0, int(data.get("after_id") or 0))
        limit = max(1, min(int(data.get("limit") or 100), 200))
    except (TypeError, ValueError):
        return fail("Paramètres invalides")
    users = _scan_candidates().filter(User.id > after).order_by(User.id).limit(limit).all()
    t0, done, last, retry = time.time(), 0, after, 0
    for u in users:
        if time.time() - t0 > 20:
            break
        try:
            tg_call("sendChatAction", {"chat_id": u.telegram_id, "action": "typing"}, timeout=8)
            state = "ok"
        except TelegramError as exc:
            msg = str(exc)
            m = re.search(r"retry after (\d+)", msg, re.I)
            if m:                                                   # Telegram asks us to slow down: stop here, the page waits and resumes
                retry = int(m.group(1))
                break
            state = _bot_state(msg)
            if state is None:                                       # network hiccup / unknown answer: leave the account as it was
                last, done = u.id, done + 1
                continue
        u.bot_status, u.bot_checked_at = state, datetime.utcnow()
        last, done = u.id, done + 1
        time.sleep(0.05)
    db.session.commit()
    finished = (not retry) and not _scan_candidates().filter(User.id > last).first()
    return jsonify(success=True, processed=done, next_after_id=None if finished else last, retry_after=retry)


@users_bp.post("/bot-purge")
@require_admin
def bot_purge():
    """Deletes the accounts found blocked / deactivated by the last scan (never the owner, an administrator or a co-administrator)."""
    wanted = (request.get_json(silent=True) or {}).get("statuses") or list(_PURGEABLE)
    statuses = [s for s in wanted if s in _PURGEABLE]
    if not statuses:
        return fail("Choisis au moins un type de compte.")
    rows = User.query.filter(User.bot_status.in_(statuses)).all()
    deleted = 0
    for u in rows:
        if _protected(u) or u.is_moderator or u.is_full_admin or (u.role or "") == "admin":
            continue
        if u.last_login and u.bot_checked_at and u.last_login > u.bot_checked_at:
            continue                                                # used the app since the scan: not a dead account
        db.session.delete(u)
        deleted += 1
    db.session.commit()
    return jsonify(success=True, deleted=deleted, message=f"{deleted} compte(s) supprimé(s)")


@users_bp.get("/search")
@require_admin
def search_users():
    return list_users()


@users_bp.get("/<int:user_id>")
@require_admin
def get_user(user_id):
    u = User.query.get(user_id)
    return jsonify(u.to_dict()) if u else fail("Utilisateur introuvable", 404)


@users_bp.post("/")
@require_admin
def create_user():
    data = request.get_json(silent=True) or {}
    username = clean_text(data.get("username"), 100)
    email = clean_text(data.get("email"), 255)
    if not username:
        return fail("Nom d'utilisateur obligatoire")
    if User.query.filter(db.func.lower(User.username) == username.lower()).first():
        return fail("Nom d'utilisateur déjà utilisé", 409)
    if email and User.query.filter_by(email=email).first():
        return fail("Email déjà utilisé", 409)
    status = data.get("status", "active")
    if status not in STATUSES:
        return fail("Statut invalide")
    u = User(username=username, email=email, first_name=clean_text(data.get("first_name")),
             last_name=clean_text(data.get("last_name")), role="user", status=status,
             is_verified=bool(data.get("is_verified", False)))
    db.session.add(u)
    db.session.commit()
    return jsonify(success=True, message="Utilisateur créé", user=u.to_dict()), 201


@users_bp.put("/<int:user_id>")
@require_admin
def update_user(user_id):
    u = User.query.get(user_id)
    if not u:
        return fail("Utilisateur introuvable", 404)
    if _protected(u) and u.id != current_user().id:
        return fail("Le compte administrateur est protégé", 403)
    data = request.get_json(silent=True) or {}
    if _protected(u) and ("status" in data or "role" in data):
        return fail("Le statut et le rôle de l'administrateur ne peuvent pas être modifiés", 403)
    for f in ("first_name", "last_name"):
        if f in data:
            setattr(u, f, clean_text(data[f]))
    if "username" in data:
        name = clean_text(data["username"], 100)
        if not name:
            return fail("Nom d'utilisateur invalide")
        if User.query.filter(db.func.lower(User.username) == name.lower(), User.id != u.id).first():
            return fail("Nom d'utilisateur déjà utilisé", 409)
        u.username = name
    if "email" in data:
        email = clean_text(data["email"], 255)
        if email and User.query.filter(User.email == email, User.id != u.id).first():
            return fail("Email déjà utilisé", 409)
        u.email = email
    if "photo_url" in data:
        if data["photo_url"] and not is_safe_url(data["photo_url"], allow_relative=False):
            return fail("photo_url invalide")
        u.photo_url = data["photo_url"] or None
    if "status" in data:
        if data["status"] not in STATUSES:
            return fail("Statut invalide")
        u.status = data["status"]
    if "is_verified" in data:
        u.is_verified = bool(data["is_verified"])
    db.session.commit()
    return jsonify(success=True, message="Utilisateur mis à jour", user=u.to_dict())


@users_bp.delete("/<int:user_id>")
@require_admin
def delete_user(user_id):
    u = User.query.get(user_id)
    if not u:
        return fail("Utilisateur introuvable", 404)
    if _protected(u):
        return fail("Le compte administrateur ne peut pas être supprimé", 403)
    db.session.delete(u)
    db.session.commit()
    return jsonify(success=True, message="Utilisateur supprimé")


@users_bp.patch("/<int:user_id>/status")
@require_admin
def set_status(user_id):
    u = User.query.get(user_id)
    if not u:
        return fail("Utilisateur introuvable", 404)
    if _protected(u):
        return fail("Le compte administrateur ne peut pas être désactivé", 403)
    status = (request.get_json(silent=True) or {}).get("status")
    if status not in STATUSES:
        return fail("Statut invalide")
    u.status = status
    db.session.commit()
    return jsonify(success=True, user=u.to_dict())


@users_bp.patch("/<int:user_id>/role")
@require_admin
def set_role(user_id):
    u = User.query.get(user_id)
    if not u:
        return fail("Utilisateur introuvable", 404)
    if _protected(u):
        return fail("Le rôle de l'administrateur ne peut pas être modifié", 403)
    name = str((request.get_json(silent=True) or {}).get("role", "user")).strip()
    if name in ("admin", "super_admin"):
        return fail("Aucun autre administrateur ne peut être créé", 403)
    role = Role.query.filter_by(name=name).first()
    if name != "user" and not role:
        return fail("Rôle introuvable", 404)
    u.role, u.role_id = name, (role.id if role else None)
    db.session.commit()
    return jsonify(success=True, message="Rôle mis à jour", user=u.to_dict())


@users_bp.get("/status")
def status():
    return jsonify(service="Users", status="online")
