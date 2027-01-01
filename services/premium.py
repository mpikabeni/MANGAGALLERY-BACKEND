"""Premium (Telegram Stars) and chapter -> PDF delivery in the bot."""
import io, json, logging, threading, uuid, re
from datetime import datetime, timedelta
from urllib import request

import fitz
from PIL import Image

from config import Config
from database import db
from models.chapter import Chapter
from models.manga import Manga
from models.media import MediaBlob
from services import mangadex as md
from services.telegram_service import TelegramError, tg_call, is_owner

log = logging.getLogger("mgfr.premium")

# Change prices / download limits here.
PLANS = {"week": {"stars": 50, "days": 7, "limit": 20},
         "month": {"stars": 150, "days": 30, "limit": 100}}
_SLOT = threading.BoundedSemaphore(1)          # one PDF at a time (small server)


class PremiumSub(db.Model):
    __tablename__ = "premium_subs"
    telegram_id = db.Column(db.BigInteger, primary_key=True, autoincrement=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    quota = db.Column(db.Integer, nullable=False, default=0)
    used = db.Column(db.Integer, nullable=False, default=0)


class StarPayment(db.Model):
    __tablename__ = "star_payments"
    charge_id = db.Column(db.String(255), primary_key=True)
    telegram_id = db.Column(db.BigInteger, nullable=False, index=True)
    plan = db.Column(db.String(10), nullable=False)
    stars = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


def status(tid):
    sub = db.session.get(PremiumSub, tid)
    on = bool(sub and sub.expires_at > datetime.utcnow())
    return {"active": on, "unlimited": is_owner(tid), "plans": PLANS,
            "expires_at": sub.expires_at.isoformat() + "Z" if on else None,
            "limit": sub.quota if on else 0, "used": sub.used if on else 0}


def invoice_link(tid, plan):
    p = PLANS[plan]
    label = f"Premium {p['days']} jours"
    return tg_call("createInvoiceLink", {
        "title": label, "description": f"{p['limit']} téléchargements PDF pendant {p['days']} jours",
        "payload": f"prem:{plan}:{tid}", "currency": "XTR", "provider_token": "",
        "prices": [{"label": label, "amount": p["stars"]}]})


def _parse(payload, tid, amount, currency):
    parts = (payload or "").split(":")
    ok = (len(parts) == 3 and parts[0] == "prem" and parts[1] in PLANS and parts[2] == str(tid)
          and currency == "XTR" and amount == PLANS[parts[1]]["stars"])
    return parts[1] if ok else None


def pre_checkout(q):
    ok = _parse(q.get("invoice_payload"), q["from"]["id"], q.get("total_amount"), q.get("currency"))
    data = {"pre_checkout_query_id": q["id"], "ok": bool(ok)}
    if not ok:
        data["error_message"] = "Offre invalide, réessaie depuis l'application."
    tg_call("answerPreCheckoutQuery", data)


def paid(message):
    tid, pay = message["from"]["id"], message["successful_payment"]
    plan = _parse(pay.get("invoice_payload"), tid, pay.get("total_amount"), pay.get("currency"))
    charge = pay.get("telegram_payment_charge_id")
    if not plan or db.session.get(StarPayment, charge):      # never credit twice
        return
    p, now = PLANS[plan], datetime.utcnow()
    sub = db.session.get(PremiumSub, tid)
    if not sub:
        sub = PremiumSub(telegram_id=tid, expires_at=now, quota=0, used=0)
        db.session.add(sub)
    active = sub.expires_at > now                            # renewal: time and downloads add up
    sub.quota = p["limit"] + (max(sub.quota - sub.used, 0) if active else 0)
    sub.used = 0
    sub.expires_at = (sub.expires_at if active else now) + timedelta(days=p["days"])
    db.session.add(StarPayment(charge_id=charge, telegram_id=tid, plan=plan, stars=p["stars"]))
    db.session.commit()
    tg_call("sendMessage", {"chat_id": tid, "text":
            f"⭐ Premium activé jusqu'au {sub.expires_at:%d/%m/%Y} : {sub.quota} téléchargements PDF."})


def reserve(tid):
    """Atomically takes one download. False when there is no active plan or the limit is reached."""
    if is_owner(tid):
        return True
    n = PremiumSub.query.filter(PremiumSub.telegram_id == tid, PremiumSub.expires_at > datetime.utcnow(),
                                PremiumSub.used < PremiumSub.quota).update(
        {PremiumSub.used: PremiumSub.used + 1}, synchronize_session=False)
    db.session.commit()
    return bool(n)


def _refund(tid):
    if not is_owner(tid):
        PremiumSub.query.filter(PremiumSub.telegram_id == tid, PremiumSub.used > 0).update(
            {PremiumSub.used: PremiumSub.used - 1}, synchronize_session=False)
        db.session.commit()


def _page_bytes(chapter, src):
    m = re.search(r"/api/uploads/([A-Za-z0-9_-]+)\.(?:jpg|webp)", src)
    if m:
        return db.session.get(MediaBlob, m.group(1)).data
    return md.fetch_bytes(src)[0]


def _build_pdf(chapter, quality, width):
    doc = fitz.open()
    for src in chapter.pages:
        if isinstance(src, dict):
            src = src.get("url", "")
        img = Image.open(io.BytesIO(_page_bytes(chapter, src))).convert("RGB")
        img.thumbnail((width, 20000))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
        page = doc.new_page(width=img.width, height=img.height)
        page.insert_image(page.rect, stream=buf.getvalue())
    return doc.tobytes(deflate=True)


def _send_document(tid, name, data, caption):
    mark = uuid.uuid4().hex
    body = b"".join(f'--{mark}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                    for k, v in (("chat_id", tid), ("caption", caption)))
    body += (f'--{mark}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
             "Content-Type: application/pdf\r\n\r\n").encode() + data + f"\r\n--{mark}--\r\n".encode()
    req = request.Request(f"https://api.telegram.org/bot{Config.TELEGRAM_BOT_TOKEN}/sendDocument", data=body,
                          headers={"Content-Type": f"multipart/form-data; boundary={mark}"})
    with request.urlopen(req, timeout=120) as resp:
        if not json.load(resp).get("ok"):
            raise TelegramError("sendDocument failed")


def deliver(app, tid, chapter_id):
    def job():
        with app.app_context(), _SLOT:
            try:
                c = db.session.get(Chapter, chapter_id)
                title = db.session.get(Manga, c.manga_id).title
                data = _build_pdf(c, 85, 1600)
                if len(data) > 49_000_000:              # Telegram bot upload limit: 50 MB
                    data = _build_pdf(c, 60, 1000)
                safe = re.sub(r"[^\w -]", "", title)[:60].strip() or "manga"
                _send_document(tid, f"{safe} - {c.number:g}.pdf", data, f"{title} — chapitre {c.number:g}")
            except Exception:
                log.exception("PDF delivery failed (chapter %s)", chapter_id)
                db.session.rollback()
                _refund(tid)
                try:
                    tg_call("sendMessage", {"chat_id": tid, "text": "❌ PDF impossible. Ton téléchargement n'a pas été décompté."})
                except TelegramError:
                    pass
    threading.Thread(target=job, daemon=True).start()
