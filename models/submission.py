from datetime import datetime

from database import db


class Submission(db.Model):
    """Une œuvre proposée par un membre (après parrainage). Elle n'est visible de personne tant qu'un administrateur ne l'a pas acceptée :
    à l'acceptation, un vrai titre (Manga) et son premier chapitre sont créés."""

    __tablename__ = "submissions"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    title = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=True)
    content_type = db.Column(db.String(30), nullable=False, default="manga")
    category_id = db.Column(db.Integer, nullable=True)
    cover_url = db.Column(db.Text, nullable=True)
    chapter_title = db.Column(db.String(255), nullable=True)
    pages = db.Column(db.JSON, nullable=False, default=list)

    status = db.Column(db.String(20), nullable=False, default="pending", index=True)   # pending | approved | rejected
    reject_reason = db.Column(db.Text, nullable=True)
    reviewed_by_id = db.Column(db.Integer, nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    manga_id = db.Column(db.Integer, nullable=True)

    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = db.relationship("User", foreign_keys=[user_id])

    def to_dict(self, full=False):
        d = {"id": self.id, "title": self.title, "description": self.description, "content_type": self.content_type,
             "category_id": self.category_id, "cover_url": self.cover_url, "chapter_title": self.chapter_title,
             "pages_count": len(self.pages or []), "status": self.status, "reject_reason": self.reject_reason,
             "manga_id": self.manga_id,
             "created_at": self.created_at.isoformat() if self.created_at else None,
             "reviewed_at": self.reviewed_at.isoformat() if self.reviewed_at else None}
        if full:
            d["pages"] = list(self.pages or [])
        return d


class UserBlob(db.Model):
    """Qui a envoyé quelle image (couverture / page). Une œuvre ne peut utiliser que les images de son auteur, et une seule fois :
    refuser ou supprimer une œuvre ne peut donc jamais effacer les images d'un autre titre."""

    __tablename__ = "user_blobs"

    blob_id = db.Column(db.String(40), primary_key=True)
    user_id = db.Column(db.Integer, nullable=False, index=True)
    submission_id = db.Column(db.Integer, nullable=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class UserJob(db.Model):
    """Propriétaire d'un traitement de pages (ImportJob) lancé par un membre."""

    __tablename__ = "user_jobs"

    job_id = db.Column(db.String(40), primary_key=True)
    user_id = db.Column(db.Integer, nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
