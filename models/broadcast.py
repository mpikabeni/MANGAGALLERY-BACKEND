"""Draft of an owner announcement (see services/broadcast.py). One row per element, so two photos of an album arriving at the same
moment on two gunicorn workers never overwrite each other. Created automatically at startup."""
from datetime import datetime

from database import db


class BroadcastItem(db.Model):
    __tablename__ = "broadcast_items"

    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.BigInteger, nullable=False, index=True)          # Telegram id of the owner who writes the announcement
    kind = db.Column(db.String(10), nullable=False)                           # "open" = draft started, "item" = a text or a photo
    message_id = db.Column(db.BigInteger, nullable=True)                      # keeps the order the owner sent things in
    payload = db.Column(db.JSON, nullable=False, default=dict)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
