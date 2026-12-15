"""Automatic genres: every import (MangaDex, AniList, Jikan, MangaUpdates, Google Books) hands its genre names to `attach`,
which creates the missing ones and links them to the title. English names are shown in French when we know the word."""
import logging
import re

from database import db
from models.genre import Genre
from models.manga import Manga
from utils.slug import slugify

log = logging.getLogger("mgfr.genres")

FR = {
    "action": "Action", "adventure": "Aventure", "comedy": "Comédie", "drama": "Drame", "fantasy": "Fantastique",
    "horror": "Horreur", "mystery": "Mystère", "romance": "Romance", "sci-fi": "Science-fiction", "science fiction": "Science-fiction",
    "slice of life": "Tranche de vie", "sports": "Sport", "sport": "Sport", "supernatural": "Surnaturel", "thriller": "Thriller",
    "psychological": "Psychologique", "historical": "Historique", "isekai": "Isekai", "mecha": "Mecha", "music": "Musique",
    "martial arts": "Arts martiaux", "school life": "Vie scolaire", "magic": "Magie", "crime": "Crime", "tragedy": "Tragédie",
    "philosophical": "Philosophique", "superhero": "Super-héros", "military": "Militaire", "post-apocalyptic": "Post-apocalyptique",
    "reincarnation": "Réincarnation", "survival": "Survie", "gore": "Gore", "harem": "Harem", "ecchi": "Ecchi", "shounen": "Shōnen",
    "shonen": "Shōnen", "shoujo": "Shōjo", "shojo": "Shōjo", "seinen": "Seinen", "josei": "Josei", "gender bender": "Travestissement",
    "cooking": "Cuisine", "medical": "Médical", "detective": "Policier", "western": "Western", "war": "Guerre", "family": "Famille",
    "animals": "Animaux", "monsters": "Monstres", "vampires": "Vampires", "zombies": "Zombies", "ghosts": "Fantômes", "demons": "Démons",
    "samurai": "Samouraï", "ninja": "Ninja", "video games": "Jeux vidéo", "virtual reality": "Réalité virtuelle", "time travel": "Voyage dans le temps",
    "boys' love": "Boys' Love", "girls' love": "Girls' Love", "award winning": "Primé", "biography": "Biographie", "comics": "Comics",
}
_GENRES_LINE = re.compile(r"(?:\n\s*)*Genres\s*:\s*([^\n]+?)\.?\s*$")


def label(name):
    n = re.sub(r"\s+", " ", str(name or "")).strip(" .,;")
    return FR.get(n.lower(), n[:1].upper() + n[1:])[:120] if n else ""


def attach(manga, names):
    """Link `manga` to its genres (created when missing). Call before the commit; never raises."""
    wanted, seen = [], set()
    for raw in names or []:
        name = label(raw)
        if name and name.lower() not in seen:
            seen.add(name.lower())
            wanted.append(name)
    found = []
    for name in wanted[:12]:
        try:
            g = Genre.query.filter(db.func.lower(Genre.name) == name.lower()).first()
            if not g:
                with db.session.begin_nested():            # two imports creating the same genre at once: the second one reads it back
                    g = Genre(name=name, slug=slugify(name, "genre"))
                    db.session.add(g)
                    db.session.flush()
            found.append(g)
        except Exception:
            log.warning("genre %r not created", name, exc_info=True)
            g = Genre.query.filter(db.func.lower(Genre.name) == name.lower()).first()
            if g:
                found.append(g)
    manga.genres = found
    return found


def backfill():
    """Titles imported before this feature carry their genres as a last line of the synopsis ("Genres : A, B.").
    Move them into real genres and remove the line. Idempotent: a second run finds nothing to do."""
    rows = Manga.query.filter(Manga.description.ilike("%Genres :%"), ~Manga.genres.any()).all()
    done = 0
    for m in rows:
        hit = _GENRES_LINE.search(m.description or "")
        if not hit:
            continue
        attach(m, hit.group(1).split(","))
        m.description = (m.description[:hit.start()]).rstrip() or None
        done += 1
    if done:
        db.session.commit()
        log.warning("Genres: %d titles migrated from their synopsis", done)
    return done
