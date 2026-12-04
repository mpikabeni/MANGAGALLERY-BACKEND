"""Owner-only announcement to every reader, with PREMIUM (custom) EMOJIS and PHOTOS.

    /annonce   start a draft; then send the text and/or photos (an album works too). Premium emojis are kept as they are.
    /envoyer   the bot shows the preview + the number of readers, and asks for confirmation
    /annuler   throw the draft away

How the premium emojis survive: the bot does not rebuild the text. It stores what Telegram gives it (text + `entities`, photo
file_id + `caption_entities`) and sends exactly that back with sendMessage / sendPhoto / sendMediaGroup.

Telegram rule (Bot API 9.4): a bot can use custom emojis in private chats only if its OWNER has Telegram Premium, and never in a channel.
Readers without Premium see the normal emoji that stands in for the custom one. If Telegram refuses the custom emojis anyway, the
announcement is sent again with plain emojis (nothing is lost).
"""
import logging
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timedelta

from flask import current_app, has_app_context

from config import Config
from database import db
from models.broadcast import BroadcastItem
from models.user import User
from services.telegram_service import TelegramError, tg_call

log = logging.getLogger("mgfr.broadcast")

CB_PREFIX = "nx:ann:"
DRAFT_TTL = timedelta(hours=24)
MAX_ITEMS = 30
_PERMANENT = ("blocked", "deactivated", "chat not found", "forbidden", "not found")     # the reader left: retrying is pointless


def _ctx():
    """Database access: already there inside the webhook; `python bot.py` (long polling) has to open the Flask app first."""
    if has_app_context():
        return nullcontext()
    from main import app
    return app.app_context()


def _say(chat_id, text, markup=None):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if markup:
        payload["reply_markup"] = markup
    try:
        return tg_call("sendMessage", payload)
    except TelegramError:
        log.exception("could not answer the owner")


# ------------------------------------------------------------------ draft storage
def _is_open(owner_id):
    marker = BroadcastItem.query.filter_by(owner_id=owner_id, kind="open").first()
    if marker and datetime.utcnow() - marker.created_at > DRAFT_TTL:
        _clear(owner_id)
        return False
    return bool(marker)


def _clear(owner_id):
    n = BroadcastItem.query.filter_by(owner_id=owner_id).delete()
    db.session.commit()
    return n


def _items(owner_id):
    rows = BroadcastItem.query.filter_by(owner_id=owner_id, kind="item").all()
    rows.sort(key=lambda r: (r.message_id or 0, r.id))
    return [r.payload for r in rows]


def _item_from_message(message):
    """What we keep of a message: only what is needed to send it again identically."""
    if message.get("photo"):
        best = max(message["photo"], key=lambda p: p.get("file_size") or (p.get("width", 0) * p.get("height", 0)))
        return {"type": "photo", "file_id": best["file_id"], "caption": message.get("caption") or "",
                "entities": message.get("caption_entities") or [], "mgid": message.get("media_group_id")}
    if message.get("text"):
        return {"type": "text", "text": message["text"], "entities": message.get("entities") or [], "mgid": None}
    return None


# ------------------------------------------------------------------ sending
def _recipients():
    return [tid for (tid,) in User.query.filter(User.status == "active", User.telegram_id.isnot(None)).with_entities(User.telegram_id).all()]


def _app_markup():
    url = Config.TELEGRAM_MINI_APP_URL
    if not url.startswith("https://"):
        return None
    return {"inline_keyboard": [[{"text": "🚀 Ouvrir " + Config.APP_NAME, "web_app": {"url": url}}]]}


def _blocks(items):
    """Consecutive photos become one album (10 max); every text is its own message."""
    blocks = []
    for it in items:
        if it["type"] == "photo" and blocks and blocks[-1]["kind"] == "photos" and len(blocks[-1]["photos"]) < 10:
            blocks[-1]["photos"].append(it)
        elif it["type"] == "photo":
            blocks.append({"kind": "photos", "photos": [it]})
        else:
            blocks.append({"kind": "text", "item": it})
    return blocks


def _plain(entities):
    return [e for e in (entities or []) if e.get("type") != "custom_emoji"]


def _send_block(chat_id, block, markup, plain=False):
    ents = _plain if plain else (lambda e: e or [])
    if block["kind"] == "text":
        it = block["item"]
        payload = {"chat_id": chat_id, "text": it["text"], "entities": ents(it["entities"]), "disable_web_page_preview": True}
        if markup:
            payload["reply_markup"] = markup
        return tg_call("sendMessage", payload)
    photos = block["photos"]
    if len(photos) == 1:
        it = photos[0]
        payload = {"chat_id": chat_id, "photo": it["file_id"]}
        if it["caption"]:
            payload.update(caption=it["caption"], caption_entities=ents(it["entities"]))
        if markup:
            payload["reply_markup"] = markup
        return tg_call("sendPhoto", payload)
    media = []
    for it in photos:
        m = {"type": "photo", "media": it["file_id"]}
        if it["caption"]:
            m.update(caption=it["caption"], caption_entities=ents(it["entities"]))
        media.append(m)
    return tg_call("sendMediaGroup", {"chat_id": chat_id, "media": media})


def _has_custom_emoji(block):
    parts = [block["item"]] if block["kind"] == "text" else block["photos"]
    return any(e.get("type") == "custom_emoji" for it in parts for e in it["entities"])


def _send_resilient(chat_id, block, markup):
    """One block, with the two retries that make sense: Telegram asks to slow down -> wait 5 s; custom emojis refused -> plain emojis."""
    plain = waited = False
    while True:
        try:
            return _send_block(chat_id, block, markup, plain=plain)
        except TelegramError as exc:
            msg = str(exc).lower()
            if any(w in msg for w in _PERMANENT):
                raise
            if "too many requests" in msg and not waited:
                waited = True
                time.sleep(5)
                continue
            if not plain and _has_custom_emoji(block):
                plain = True
                continue
            raise


def _deliver(chat_id, items, markup):
    """Send the whole announcement to one chat. Raises TelegramError when it fails."""
    blocks = _blocks(items)
    for i, block in enumerate(blocks):
        album = block["kind"] == "photos" and len(block["photos"]) > 1          # an album cannot carry a button
        _send_resilient(chat_id, block, markup if (i == len(blocks) - 1 and not album) else None)


def _run(app, owner_id, items):
    with app.app_context():
        ok = fail = 0
        try:
            markup = _app_markup()
            for tid in _recipients():
                try:
                    _deliver(tid, items, markup)
                    ok += 1
                except TelegramError:
                    fail += 1                                       # blocked the bot or never started it
                time.sleep(0.07)                                    # far below Telegram's ~30 messages / second
            log.warning("Announcement sent: %s ok, %s failed", ok, fail)
        except Exception:
            log.exception("Announcement failed")
        finally:
            db.session.remove()
        _say(owner_id, f"✅ <b>Annonce envoyée</b>\n\nReçue par {ok} lecteur(s).\nNon reçue : {fail} (ont bloqué le bot ou ne l'ont jamais lancé).")


# ------------------------------------------------------------------ owner commands
HELP = ("📣 <b>Nouvelle annonce</b>\n\nEnvoie-moi maintenant ton message : du <b>texte</b> et/ou des <b>photos</b> (un album marche aussi). "
        "Tes <b>emojis premium</b> sont conservés.\n\n/envoyer — voir l'aperçu puis confirmer\n/annuler — tout effacer")


def handle_message(message, command):
    """Called for every private message of the OWNER. Returns True when the message belongs to the announcement flow."""
    owner_id = (message.get("from") or {}).get("id")
    chat_id = (message.get("chat") or {}).get("id")
    if command not in ("/annonce", "/envoyer", "/annuler", ""):
        return False
    try:
        with _ctx():
            if command == "/annonce":
                _clear(owner_id)
                db.session.add(BroadcastItem(owner_id=owner_id, kind="open", payload={}))
                db.session.commit()
                _say(chat_id, HELP)
                return True
            if command == "/annuler":
                had = _is_open(owner_id)
                _clear(owner_id)
                _say(chat_id, "🗑 Annonce annulée." if had else "Aucune annonce en cours. Tape /annonce pour en écrire une.")
                return True
            if command == "/envoyer":
                return _preview(owner_id, chat_id)
            # plain content: only taken while a draft is open
            if not _is_open(owner_id):
                return False
            return _capture(owner_id, chat_id, message)
    except Exception:
        db.session.rollback()
        log.exception("announcement command failed")
        _say(chat_id, "⚠️ Une erreur est survenue. Réessaie avec /annonce.")
        return True


def _capture(owner_id, chat_id, message):
    item = _item_from_message(message)
    if not item:
        _say(chat_id, "Je prends seulement le <b>texte</b> et les <b>photos</b>. Envoie-moi l'un des deux.")
        return True
    count = BroadcastItem.query.filter_by(owner_id=owner_id, kind="item").count()
    if count >= MAX_ITEMS:
        _say(chat_id, f"Maximum {MAX_ITEMS} éléments. Tape /envoyer ou /annuler.")
        return True
    mgid = item.get("mgid")
    first_of_group = not mgid or not any(p.get("mgid") == mgid for p in _items(owner_id))      # one answer per album, not one per photo
    db.session.add(BroadcastItem(owner_id=owner_id, kind="item", message_id=message.get("message_id"), payload=item))
    db.session.commit()
    if first_of_group:
        _say(chat_id, "✅ Ajouté. Tu peux en envoyer d'autres (texte ou photos).\n\n/envoyer — aperçu et confirmation\n/annuler — tout effacer")
    return True


def _preview(owner_id, chat_id):
    if not _is_open(owner_id) or not _items(owner_id):
        _say(chat_id, "Rien à envoyer. Tape /annonce puis envoie ton texte et tes photos.")
        return True
    items = _items(owner_id)
    try:
        _deliver(chat_id, items, _app_markup())
    except TelegramError as exc:
        _say(chat_id, f"⚠️ Telegram refuse cette annonce : {str(exc)[:200]}\n\nRaccourcis-la si le texte d'une photo dépasse 1024 caractères, puis refais /annonce.")
        return True
    n = len(_recipients())
    _say(chat_id, f"👆 Voici l'aperçu. Les lecteurs sans Premium verront un emoji classique à la place des emojis premium.\n\nEnvoyer à <b>{n}</b> lecteur(s) ?",
         {"inline_keyboard": [[{"text": f"✅ Envoyer à {n} lecteurs", "callback_data": CB_PREFIX + "go"},
                               {"text": "❌ Annuler", "callback_data": CB_PREFIX + "no"}]]})
    return True


def handle_callback(cb):
    """Buttons under the preview. Only the owner reaches this (checked by the caller)."""
    owner_id = (cb.get("from") or {}).get("id")
    chat_id = ((cb.get("message") or {}).get("chat") or {}).get("id") or owner_id
    action = (cb.get("data") or "")[len(CB_PREFIX):]
    try:
        tg_call("answerCallbackQuery", {"callback_query_id": cb["id"]})
    except TelegramError:
        pass
    try:
        with _ctx():
            if action == "no":
                _clear(owner_id)
                _say(chat_id, "🗑 Annonce annulée.")
            elif action == "go":
                items = _items(owner_id) if _is_open(owner_id) else []
                # the draft is deleted BEFORE sending: a double tap cannot send the announcement twice
                if not items or BroadcastItem.query.filter_by(owner_id=owner_id).delete() == 0:
                    db.session.rollback()
                    _say(chat_id, "Cette annonce a déjà été envoyée ou annulée.")
                    return
                db.session.commit()
                _say(chat_id, f"📤 Envoi en cours à {len(_recipients())} lecteur(s)… Je te préviens quand c'est fini.")
                threading.Thread(target=_run, args=(current_app._get_current_object(), owner_id, items), name="broadcast", daemon=True).start()
    except Exception:
        db.session.rollback()
        log.exception("announcement callback failed")
        _say(chat_id, "⚠️ Une erreur est survenue. Réessaie avec /annonce.")
