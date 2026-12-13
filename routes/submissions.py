"""Publication par les membres.

1. Un membre partage son lien de parrainage (``t.me/<bot>?start=ref_<id>``). Chaque nouveau compte créé par ce lien compte pour lui.
2. À REFERRALS_REQUIRED filleuls (20 par défaut) il peut envoyer une œuvre : titre, couverture, pages du premier chapitre.
3. L'œuvre reste invisible (table ``submissions``) jusqu'à ce qu'un administrateur ou un co-administrateur l'accepte :
   un vrai titre + son chapitre 1 sont alors créés et annoncés comme n'importe quel nouveau titre.
4. Seul le propriétaire (ADMIN_TELEGRAM_ID) ajoute ou retire des co-administrateurs.
"""
import os
import re
import secrets
import shutil
import tempfile
import threading
from datetime import datetime, timedelta

from flask import Blueprint, current_app, jsonify, request

from config import Config
from database import db
from models.category import Category
from models.chapter import Chapter
from models.manga import ALL_TYPES, SECTION_NORMAL, Manga
from models.media import ImportJob, MediaBlob
from models.notification import Notification
from models.submission import Submission, UserBlob, UserJob
from models.user import User
from routes.uploads import (FULL_MESSAGE, STALE_SECONDS, URL_ID_RE, _public_base, _public_url, _run_job, _save, _widths,
                            release_urls, storage_full)
from services.chapter_import import ImportFailure, ensure_supported, kind_of, natural_key
from services.app_settings import log_event
from utils.authz import current_user, is_admin, is_moderator, is_owner, require_moderator, require_owner, require_user
from utils.http import fail, paginate
from utils.security import clean_multiline, clean_text, limiter
from utils.slug import slugify, unique_slug

submissions_bp = Blueprint("submissions", __name__)

MAX_UPLOAD_BYTES = 150 * 1024 * 1024       # per "pages" request (members send lighter files than the administrator)
MAX_COVER_BYTES = 8 * 1024 * 1024
MAX_FILES = 100


# ------------------------------------------------------------------ referral helpers
def referral_count(user_id):
    return User.query.filter(User.referred_by_id == user_id, User.status == "active").count()


def referral_link(user):
    bot = Config.TELEGRAM_BOT_USERNAME
    if not bot:
        return None
    code = f"ref_{user.id}"
    if Config.TELEGRAM_MINI_APP_SHORT_NAME:
        return f"https://t.me/{bot}/{Config.TELEGRAM_MINI_APP_SHORT_NAME}?startapp={code}"
    return f"https://t.me/{bot}?start={code}"


def can_publish(user):
    need = Config.REFERRALS_REQUIRED
    return bool(is_moderator(user) or need <= 0 or referral_count(user.id) >= need)


def _locked():
    return fail(f"Invite {Config.REFERRALS_REQUIRED} personnes avec ton lien de parrainage pour débloquer la publication.", 403,
                code="REFERRALS_REQUIRED", required=Config.REFERRALS_REQUIRED)


# ------------------------------------------------------------------ background notifications (never block a request)
def _staff():
    q = User.query.filter(User.status == "active")
    cond = db.or_(User.is_moderator.is_(True), User.is_full_admin.is_(True))
    if Config.ADMIN_TELEGRAM_ID:
        cond = db.or_(cond, User.telegram_id == Config.ADMIN_TELEGRAM_ID)
    return q.filter(cond).all()


def _bot_message(app, chat_ids, text, go=None):
    if not (Config.TELEGRAM_BOT_TOKEN and chat_ids):
        return

    def run():
        from services.telegram_service import TelegramError, tg_call
        base = Config.TELEGRAM_MINI_APP_URL.rstrip("/")
        for cid in chat_ids:
            payload = {"chat_id": cid, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
            if go and base.startswith("https://"):
                payload["reply_markup"] = {"inline_keyboard": [[{"text": "Ouvrir", "web_app": {"url": f"{base}/?go={go}"}}]]}
            try:
                tg_call("sendMessage", payload)
            except TelegramError:
                pass
    threading.Thread(target=run, name="submission-notify", daemon=True).start()


def _esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _notify(user_id, title, message, data=None):
    db.session.add(Notification(user_id=user_id, title=title[:200], message=message, type="manga" if data and data.get("manga_id") else "user", data=data or {}))


# ------------------------------------------------------------------ me
@submissions_bp.get("/me")
@require_user
def me():
    user = current_user()
    need = Config.REFERRALS_REQUIRED
    count = referral_count(user.id)
    recent = User.query.filter(User.referred_by_id == user.id, User.status == "active").order_by(User.created_at.desc()).limit(5).all()
    pending_review = Submission.query.filter_by(status="pending").count() if is_moderator(user) else 0
    return jsonify(success=True, referrals=count, required=need, eligible=can_publish(user), link=referral_link(user),
                   recent=[u.to_public() for u in recent], is_moderator=is_moderator(user), is_owner=is_owner(user), is_admin=is_admin(user),
                   pending_review=pending_review, max_pages=Config.SUBMISSION_MAX_PAGES)


@submissions_bp.get("/mine")
@require_user
def mine():
    rows = Submission.query.filter_by(user_id=current_user().id).order_by(Submission.created_at.desc()).limit(50).all()
    return jsonify(success=True, items=[r.to_dict() for r in rows])


# ------------------------------------------------------------------ uploads (members who unlocked publishing)
@submissions_bp.post("/cover")
@require_user
def upload_cover():
    user = current_user()
    if not can_publish(user):
        return _locked()
    if not limiter.allow(f"sub-up:{user.id}", 40, 3600):
        return fail("Trop d'envois. Réessaie dans un moment.", 429)
    if storage_full():
        return fail(FULL_MESSAGE, 507)
    f = request.files.get("file")
    if not f or not f.filename:
        return fail("Choisis une image.")
    if kind_of(f) != "image":
        return fail("Choisis une image (jpg, png, webp).")
    raw = f.stream.read(MAX_COVER_BYTES + 1)
    if len(raw) > MAX_COVER_BYTES:
        return fail("Image trop lourde (8 Mo maximum).")
    try:
        blob = _save(raw, _widths()["cover"])
        db.session.add(UserBlob(blob_id=blob.id, user_id=user.id))
        db.session.commit()
    except ImportFailure as exc:
        db.session.rollback()
        return fail(str(exc))
    return jsonify(success=True, url=_public_url(blob.id, mime=blob.mime))


@submissions_bp.post("/pages")
@require_user
def upload_pages():
    """Images, PDF or CBZ/ZIP of the chapter. Answers at once with a job id (poll GET /jobs/<id>)."""
    user = current_user()
    if not can_publish(user):
        return _locked()
    if not limiter.allow(f"sub-pages:{user.id}", 40, 3600):
        return fail("Trop d'envois. Réessaie dans un moment.", 429)
    if (request.content_length or 0) > MAX_UPLOAD_BYTES:
        return fail("Envoi trop lourd (150 Mo maximum). Envoie le chapitre en plusieurs fichiers plus légers.", 413)
    files = [f for f in request.files.getlist("files") if f and f.filename]
    if not files:
        return fail("Choisis au moins un fichier.")
    if len(files) > MAX_FILES:
        return fail(f"{MAX_FILES} fichiers maximum.")
    if storage_full():
        return fail(FULL_MESSAGE, 507)
    try:
        kinds = [ensure_supported(f) for f in files]
    except ImportFailure as exc:
        return fail(str(exc))
    if all(k == "image" for k in kinds):
        files.sort(key=lambda f: natural_key(f.filename))
    folder = tempfile.mkdtemp(prefix="mgfr_member_")
    try:
        entries = []
        for i, f in enumerate(files):
            path = os.path.join(folder, f"{i}.bin")
            f.save(path)
            entries.append((path, f.filename))
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    ImportJob.query.filter(ImportJob.created_at < datetime.utcnow() - timedelta(days=1)).delete(synchronize_session=False)
    job = ImportJob(id=secrets.token_urlsafe(16), status="processing", done=0)
    db.session.add(job)
    db.session.add(UserJob(job_id=job.id, user_id=user.id))
    db.session.commit()
    app = current_app._get_current_object()
    threading.Thread(target=_run_job, args=(app, job.id, folder, entries, _public_base(), "eco"), name="member-import", daemon=True).start()
    return jsonify(success=True, job_id=job.id), 202


@submissions_bp.get("/jobs/<job_id>")
@require_user
def job_status(job_id):
    user = current_user()
    owner = UserJob.query.get(job_id)
    job = ImportJob.query.get(job_id)
    if not owner or owner.user_id != user.id or not job:
        return fail("Traitement introuvable", 404)
    if job.status == "processing" and (datetime.utcnow() - job.updated_at).total_seconds() > STALE_SECONDS:
        job.status = "error"
        job.error = "Le traitement s'est interrompu. Réessaie avec un fichier plus léger ou en plusieurs parties."
        db.session.commit()
    out = {"success": True, "status": job.status, "done": job.done}
    if job.status == "done":
        pages = job.pages or []
        if len(pages) > Config.SUBMISSION_MAX_PAGES:
            release_urls(pages)
            job.status, job.error = "error", f"Trop de pages ({len(pages)}). {Config.SUBMISSION_MAX_PAGES} maximum par œuvre."
            db.session.commit()
            return jsonify(success=True, status="error", error=job.error, done=job.done)
        for u in pages:                                               # these images now belong to this member
            m = URL_ID_RE.search(u)
            if m and not UserBlob.query.get(m.group(1)):
                db.session.add(UserBlob(blob_id=m.group(1), user_id=user.id))
        db.session.commit()
        out.update(pages=pages, count=len(pages), skipped=job.skipped or [])
    elif job.status == "error":
        out["error"] = job.error
    return jsonify(out)


@submissions_bp.post("/discard")
@require_user
def discard():
    """Forget images that were uploaded by this member but never used in a submission."""
    user = current_user()
    urls = (request.get_json(silent=True) or {}).get("urls")
    if isinstance(urls, list):
        ids = {m.group(1) for u in urls[:300] if isinstance(u, str) for m in [URL_ID_RE.search(u)] if m}
        rows = UserBlob.query.filter(UserBlob.blob_id.in_(ids), UserBlob.user_id == user.id, UserBlob.submission_id.is_(None)).all() if ids else []
        mine_ids = [r.blob_id for r in rows]
        if mine_ids:
            MediaBlob.query.filter(MediaBlob.id.in_(mine_ids)).delete(synchronize_session=False)
            UserBlob.query.filter(UserBlob.blob_id.in_(mine_ids)).delete(synchronize_session=False)
            db.session.commit()
    return jsonify(success=True)


# ------------------------------------------------------------------ create / delete a submission
def _own_blobs(user, urls):
    """Canonical URLs of images that belong to `user` and are not used yet, or None. (A URL is never trusted as typed.)"""
    ids = []
    for u in urls:
        m = URL_ID_RE.search(u) if isinstance(u, str) else None
        if not m:
            return None
        ids.append(m.group(1))
    if len(set(ids)) != len(ids):
        return None
    rows = {r.blob_id: r for r in UserBlob.query.filter(UserBlob.blob_id.in_(ids)).all()} if ids else {}
    if len(rows) != len(ids) or any(r.user_id != user.id or r.submission_id is not None for r in rows.values()):
        return None
    mimes = {b.id: b.mime for b in db.session.query(MediaBlob.id, MediaBlob.mime).filter(MediaBlob.id.in_(ids))}
    if len(mimes) != len(ids):
        return None
    base = _public_base()
    return ids, [_public_url(i, base, mimes[i]) for i in ids]


@submissions_bp.post("/")
@require_user
def create():
    user = current_user()
    if not can_publish(user):
        return _locked()
    if not limiter.allow(f"sub-new:{user.id}", 10, 3600):
        return fail("Trop de tentatives. Réessaie dans un moment.", 429)
    if Submission.query.filter_by(user_id=user.id, status="pending").count() >= Config.SUBMISSION_MAX_PENDING:
        return fail(f"Tu as déjà {Config.SUBMISSION_MAX_PENDING} œuvres en attente de validation. Patiente qu'elles soient examinées.", 409)
    data = request.get_json(silent=True) or {}
    title = clean_text(data.get("title"), 255)
    if not title or len(title) < 2:
        return fail("Le titre est obligatoire.")
    description = clean_multiline(data.get("description"), 3000)
    if len(description) < 10:
        return fail("Ajoute une description d'au moins 10 caractères.")
    ctype = data.get("content_type")
    if ctype not in ALL_TYPES:
        return fail("Type invalide (manga, webtoon ou bande dessinée).")
    category_id = None
    if data.get("category_id") not in (None, ""):
        try:
            category_id = int(data["category_id"])
        except (TypeError, ValueError):
            return fail("Catégorie invalide.")
        if not Category.query.get(category_id):
            return fail("Catégorie introuvable.")
    pages_in = data.get("pages")
    if not isinstance(pages_in, list) or not pages_in:
        return fail("Ajoute au moins une page.")
    if len(pages_in) > Config.SUBMISSION_MAX_PAGES:
        return fail(f"{Config.SUBMISSION_MAX_PAGES} pages maximum.")
    cover = _own_blobs(user, [data.get("cover_url")])
    pages = _own_blobs(user, pages_in)
    if not cover:
        return fail("Ajoute une couverture (image envoyée depuis l'application).")
    if not pages:
        return fail("Les pages doivent venir de tes envois dans l'application, sans doublon.")
    sub = Submission(user_id=user.id, title=title, description=description, content_type=ctype, category_id=category_id,
                     cover_url=cover[1][0], chapter_title=clean_text(data.get("chapter_title"), 255), pages=pages[1], status="pending")
    db.session.add(sub)
    db.session.flush()
    UserBlob.query.filter(UserBlob.blob_id.in_(cover[0] + pages[0])).update({"submission_id": sub.id}, synchronize_session=False)
    staff = _staff()
    for s in staff:
        if s.id != user.id:
            _notify(s.id, "📥 Nouvelle œuvre à valider", f"« {title} » par {user.display_name()}", {"review_id": sub.id})
    db.session.commit()
    _bot_message(current_app._get_current_object(), [s.telegram_id for s in staff if s.telegram_id and s.id != user.id],
                 f"📥 <b>Nouvelle œuvre à valider</b>\n\n« {_esc(title)} » par {_esc(user.display_name())}\n{len(pages[1])} pages", go="review")
    return jsonify(success=True, submission=sub.to_dict()), 201


@submissions_bp.delete("/<int:sub_id>")
@require_user
def delete_mine(sub_id):
    sub = Submission.query.get(sub_id)
    if not sub or sub.user_id != current_user().id:
        return fail("Œuvre introuvable", 404)
    if sub.status == "approved":
        return fail("Une œuvre acceptée est déjà publiée : contacte un administrateur pour la retirer.", 409)
    _drop_images(sub)
    db.session.delete(sub)
    db.session.commit()
    return jsonify(success=True)


def _drop_images(sub):
    release_urls([sub.cover_url] + list(sub.pages or []))
    UserBlob.query.filter(UserBlob.submission_id == sub.id).delete(synchronize_session=False)


# ------------------------------------------------------------------ moderation (administrator + co-administrators)
def _with_author(sub, full=False):
    d = sub.to_dict(full=full)
    u = sub.user
    d["author"] = {"id": u.id, "name": u.display_name(), "photo_url": u.photo_url, "username": u.username if u.username and not u.username.startswith("tg_") else None} if u else None
    return d


@submissions_bp.get("/review")
@require_moderator
def review_list():
    status = request.args.get("status", "pending")
    q = Submission.query
    if status in ("pending", "approved", "rejected"):
        q = q.filter(Submission.status == status)
    order = Submission.created_at.asc() if status == "pending" else Submission.reviewed_at.desc().nullslast()
    return paginate(q.order_by(order, Submission.id.desc()), serialize=_with_author)


@submissions_bp.get("/review/<int:sub_id>")
@require_moderator
def review_one(sub_id):
    sub = Submission.query.get(sub_id)
    if not sub:
        return fail("Œuvre introuvable", 404)
    d = _with_author(sub, full=True)
    cat = Category.query.get(sub.category_id) if sub.category_id else None
    d["category"] = {"id": cat.id, "name": cat.name} if cat else None
    return jsonify(success=True, submission=d)


@submissions_bp.post("/review/<int:sub_id>/approve")
@require_moderator
def approve(sub_id):
    reviewer = current_user()
    sub = Submission.query.with_for_update().get(sub_id)       # two moderators tapping at once cannot create two titles
    if not sub:
        return fail("Œuvre introuvable", 404)
    if sub.status != "pending":
        return fail("Cette œuvre a déjà été examinée.", 409)
    if not sub.pages or not sub.cover_url:
        return fail("Cette œuvre n'a plus ses images.", 409)
    cat_id = sub.category_id if sub.category_id and Category.query.get(sub.category_id) else None
    manga = Manga(title=sub.title, slug=unique_slug(Manga, slugify(sub.title, "manga")), description=sub.description, cover_url=sub.cover_url,
                  status="ongoing", visibility="public", section=SECTION_NORMAL, content_type=sub.content_type, category_id=cat_id,
                  author_id=sub.user_id, coming_soon=False)
    db.session.add(manga)
    db.session.flush()
    db.session.add(Chapter(manga_id=manga.id, number=1, title=sub.chapter_title, slug="chapter-1", pages=list(sub.pages), status="published",
                           visibility="public", published_at=datetime.utcnow()))
    sub.status, sub.manga_id, sub.reviewed_by_id, sub.reviewed_at, sub.reject_reason = "approved", manga.id, reviewer.id, datetime.utcnow(), None
    _notify(sub.user_id, "✅ Ton œuvre est publiée", f"« {sub.title} » a été acceptée. Elle est maintenant visible par tous les lecteurs !", {"manga_id": manga.id})
    db.session.commit()
    author = User.query.get(sub.user_id)
    if author and author.telegram_id:
        _bot_message(current_app._get_current_object(), [author.telegram_id], f"✅ <b>Ton œuvre est publiée !</b>\n\n« {_esc(sub.title)} » a été acceptée.", go=None)
    try:
        from services.announcements import maybe_announce       # same "new title" announcement as any other title
        maybe_announce(manga)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("announcement of an approved work failed")
    return jsonify(success=True, submission=_with_author(sub), manga_id=manga.id)


@submissions_bp.post("/review/<int:sub_id>/reject")
@require_moderator
def reject(sub_id):
    reviewer = current_user()
    sub = Submission.query.with_for_update().get(sub_id)
    if not sub:
        return fail("Œuvre introuvable", 404)
    if sub.status != "pending":
        return fail("Cette œuvre a déjà été examinée.", 409)
    reason = clean_multiline((request.get_json(silent=True) or {}).get("reason"), 500)
    _drop_images(sub)                                              # the images of a refused work are not kept (storage)
    sub.pages, sub.cover_url = [], None
    sub.status, sub.reviewed_by_id, sub.reviewed_at, sub.reject_reason = "rejected", reviewer.id, datetime.utcnow(), reason or None
    _notify(sub.user_id, "❌ Œuvre refusée", f"« {sub.title} » n'a pas été acceptée." + (f" Motif : {reason}" if reason else ""), {"submission_id": sub.id})
    db.session.commit()
    author = User.query.get(sub.user_id)
    if author and author.telegram_id:
        _bot_message(current_app._get_current_object(), [author.telegram_id],
                     f"❌ <b>Œuvre refusée</b>\n\n« {_esc(sub.title)} »" + (f"\nMotif : {_esc(reason)}" if reason else ""))
    return jsonify(success=True, submission=_with_author(sub))


# ------------------------------------------------------------------ administrateurs et modérateurs (propriétaire uniquement)
def _find_user(raw):
    raw = str(raw or "").strip().lstrip("@")[:100]
    if not raw:
        return None
    if raw.isdigit():
        return User.query.filter_by(telegram_id=int(raw)).first()
    return User.query.filter(db.func.lower(User.username) == raw.lower()).first()


def _staff_dict(u):
    return {**u.to_public(), "username": u.username if u.username and not u.username.startswith("tg_") else None,
            "level": "admin" if u.is_full_admin else "moderator"}


@submissions_bp.get("/moderators")
@require_owner
def moderators():
    rows = User.query.filter(db.or_(User.is_moderator.is_(True), User.is_full_admin.is_(True))).order_by(User.created_at.asc()).all()
    return jsonify(success=True, items=[_staff_dict(u) for u in rows if not is_owner(u)])


@submissions_bp.post("/moderators")
@require_owner
def add_moderator():
    data = request.get_json(silent=True) or {}
    level = "admin" if data.get("level") == "admin" else "moderator"
    u = _find_user(data.get("user"))
    if not u:
        return fail("Aucun membre trouvé. La personne doit d'abord avoir ouvert Manga Gallery FR. Entre son @pseudo ou son identifiant Telegram.", 404)
    if is_owner(u):
        return fail("C'est déjà toi, le propriétaire.", 409)
    if u.status != "active":
        return fail("Ce compte est désactivé.", 409)
    u.is_full_admin = level == "admin"
    u.is_moderator = True                                  # un administrateur peut aussi valider les œuvres
    what = ("Tu as maintenant accès à toute l'administration (Réglages → Panneau d'administration)." if level == "admin"
            else "Tu peux maintenant valider ou refuser les œuvres publiées par les membres (Réglages → Œuvres à valider).")
    title = "🛡️ Tu es administrateur" if level == "admin" else "🛡️ Tu es modérateur"
    _notify(u.id, title, what)
    db.session.commit()
    log_event("success", "Administrateur ajouté" if level == "admin" else "Modérateur ajouté", u.display_name())
    if u.telegram_id:
        _bot_message(current_app._get_current_object(), [u.telegram_id], f"<b>{title}</b>\n{what}", go="review")
    return jsonify(success=True, user=_staff_dict(u))


@submissions_bp.delete("/moderators/<int:user_id>")
@require_owner
def remove_moderator(user_id):
    u = User.query.get(user_id)
    if not u or not (u.is_moderator or u.is_full_admin) or is_owner(u):
        return fail("Administrateur introuvable", 404)
    u.is_moderator = u.is_full_admin = False
    db.session.commit()
    log_event("warning", "Accès administrateur retiré", u.display_name())
    return jsonify(success=True)
