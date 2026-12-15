"""Genres (Action, Romance, Fantastique…): created automatically when a title is imported, never typed by hand."""
from datetime import datetime

from database import db

manga_genres = db.Table(
    "manga_genres",
    db.Column("manga_id", db.Integer, db.ForeignKey("mangas.id", ondelete="CASCADE"), primary_key=True),
    db.Column("genre_id", db.Integer, db.ForeignKey("genres.id", ondelete="CASCADE"), primary_key=True, index=True),
)


class Genre(db.Model):
    __tablename__ = "genres"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False, index=True)
    slug = db.Column(db.String(120), unique=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    mangas = db.relationship("Manga", secondary=manga_genres, back_populates="genres", lazy=True)

    def to_dict(self):
        return {"id": self.id, "name": self.name, "slug": self.slug}

    def __repr__(self):
        return f"<Genre {self.name}>"
