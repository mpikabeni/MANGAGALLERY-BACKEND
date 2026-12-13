from datetime import datetime

from database import db


class SystemLog(db.Model):
    """Journal affiché dans Admin -> Système (actions des administrateurs et erreurs serveur)."""
    __tablename__ = "system_logs"

    id = db.Column(db.Integer, primary_key=True)
    level = db.Column(db.String(12), nullable=False, default="info")
    title = db.Column(db.String(160), nullable=False)
    detail = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    def to_dict(self):
        return {"level": self.level, "title": self.title, "description": self.detail or "",
                "created_at": self.created_at.isoformat() + "Z"}
