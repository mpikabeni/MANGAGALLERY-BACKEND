from flask import Blueprint, current_app, jsonify, request

from routes.chapters import _adult_manga, _visible
from models.chapter import Chapter
from services import premium
from services.telegram_service import TelegramError
from utils.authz import current_user, require_user
from utils.http import fail

premium_bp = Blueprint("premium", __name__)


@premium_bp.get("/")
@require_user
def me():
    return jsonify(success=True, **premium.status(current_user().telegram_id))


@premium_bp.post("/invoice")
@require_user
def invoice():
    plan = (request.get_json(silent=True) or {}).get("plan")
    if plan not in premium.PLANS:
        return fail("Offre inconnue", 400)
    try:
        return jsonify(success=True, link=premium.invoice_link(current_user().telegram_id, plan))
    except TelegramError:
        return fail("Paiement indisponible", 502)


@premium_bp.post("/download/<int:chapter_id>")
@require_user
def download(chapter_id):
    c = _visible(Chapter.query).filter(Chapter.id == chapter_id).first()
    if not c or not c.pages:
        return fail("Chapitre introuvable", 404)
    if _adult_manga(c.manga_id):
        return fail("Contenu réservé", 403)
    if c.source == "mangadex":      # MangaDex forbids paid services built on its content
        return jsonify(success=False, code="SOURCE_LOCKED"), 403
    tid = current_user().telegram_id
    if not premium.reserve(tid):
        return jsonify(success=False, code="PREMIUM_REQUIRED"), 402
    premium.deliver(current_app._get_current_object(), tid, c.id)
    return jsonify(success=True)
