"""Genres list for the search bar: most used first. Genres only exist because an import created them."""
from flask import Blueprint, jsonify, request

from database import db
from models.chapter import Chapter
from models.genre import Genre, manga_genres
from models.manga import SECTION_ADULT, SECTION_NORMAL, Manga
from utils.authz import require_user, viewer_adult_ok, viewer_is_admin
from utils.http import like_pattern, search_term
from utils.sections import adult_denied, requested_section, requested_type

genres_bp = Blueprint("genres", __name__)


@genres_bp.get("/")
@require_user
def list_genres():
    """?section=normal|sainte_culture  &type=manga|webtoon|comic  &q=text (filters the names)  &limit=1..200"""
    section = requested_section() or SECTION_NORMAL
    if section == SECTION_ADULT and not viewer_adult_ok():
        return adult_denied()
    q = (db.session.query(Genre.id, Genre.name, Genre.slug, db.func.count(Manga.id))
         .join(manga_genres, manga_genres.c.genre_id == Genre.id).join(Manga, Manga.id == manga_genres.c.manga_id)
         .filter(Manga.section == section))
    if not viewer_is_admin():
        q = q.filter(Manga.visibility == "public", Manga.coming_soon.is_(False),
                     db.exists().where(db.and_(Chapter.manga_id == Manga.id, Chapter.status == "published", Chapter.visibility == "public")))
    ctype = requested_type()
    if ctype:
        q = q.filter(Manga.content_type == ctype)
    term = search_term()
    if term:
        q = q.filter(Genre.name.ilike(like_pattern(term), escape="\\"))
    limit = max(1, min(request.args.get("limit", 100, type=int) or 100, 200))
    rows = q.group_by(Genre.id, Genre.name, Genre.slug).order_by(db.func.count(Manga.id).desc(), Genre.name.asc()).limit(limit).all()
    return jsonify(success=True, genres=[{"id": i, "name": n, "slug": s, "count": int(c)} for i, n, s, c in rows])
