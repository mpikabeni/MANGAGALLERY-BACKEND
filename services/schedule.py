"""Manga Gallery FR - planning des sorties MangaDex (semaine / mois), pour le bot Telegram.

Source : GET https://api.mangadex.org/chapter avec includeFuturePublishAt=1, publishAtSince=<maintenant> et order[publishAt]=asc.
MangaDex n'expose que les chapitres que les groupes de scan ont PROGRAMMÉS à l'avance : un titre sans chapitre programmé
n'apparaît pas. Le planning peut donc être court, et ce n'est pas un bug.

Ce module ne touche ni à la base de données ni à Telegram : il récupère, filtre, regroupe et met en forme.
Les contenus adultes (erotica, pornographic) sont exclus, car le bot répond à tout le monde.
"""
import html
import logging
import time
from datetime import datetime, timedelta, timezone

from config import Config
from services import mangadex

log = logging.getLogger("mgfr.schedule")

PERIODS = {"w": "week", "m": "month"}
KINDS = {"a": "all", "m": "manga", "w": "webtoon"}
ORIGINS_BY_KIND = {"manga": ["ja"], "webtoon": ["ko", "zh", "zh-hk"]}      # même logique que parse_manga (manhwa / manhua = webtoon)
WEBTOON_ORIGINS = {"ko", "zh", "zh-hk"}
MAX_PAGES = 15                  # 15 x 100 chapitres programmés au maximum par recherche
CACHE_TTL = 15 * 60
PAGE_CHARS = 3500               # Telegram refuse plus de 4096 caractères par message
_CACHE = {}                     # (period, kind, lang) -> (expires_at, entries, until)

DAYS = {"fr": ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"],
        "en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]}
MONTHS = {"fr": ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"],
          "en": ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]}


def local_tz():
    """Fuseau d'affichage (SCHEDULE_TIMEZONE, Africa/Brazzaville par défaut). UTC+1 fixe si la base de fuseaux est absente."""
    name = getattr(Config, "SCHEDULE_TIMEZONE", "") or "Africa/Brazzaville"
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        log.warning("Fuseau %s introuvable, UTC+1 utilisé", name)
        return timezone(timedelta(hours=1))


def period_bounds(period, now=None):
    """-> (début, fin) en heure locale. Début = maintenant ; fin = dimanche 23:59:59 (semaine) ou dernier jour du mois."""
    tz = local_tz()
    now = (now or datetime.now(tz)).astimezone(tz)
    if period == "week":
        end_day = now.date() + timedelta(days=6 - now.weekday())
    else:
        first_next = (now.replace(day=1) + timedelta(days=32)).replace(day=1)
        end_day = (first_next - timedelta(days=1)).date()
    end = datetime(end_day.year, end_day.month, end_day.day, 23, 59, 59, tzinfo=tz)
    return now, end


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _parse_dt(value):
    try:
        return datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def _fetch(start, end, lang, kind):
    """Chapitres programmés entre `start` et `end` (ordre chronologique). Lève MangaDexError si MangaDex ne répond pas."""
    out, offset = [], 0
    for _ in range(MAX_PAGES):
        params = [("limit", 100), ("offset", offset), ("translatedLanguage[]", lang), ("order[publishAt]", "asc"),
                  ("publishAtSince", _iso(start)), ("includeFuturePublishAt", 1), ("includeEmptyPages", 1),
                  ("includeExternalUrl", 1), ("includes[]", "manga")]
        params += [("contentRating[]", r) for r in mangadex.SAFE_RATINGS]
        params += [("originalLanguage[]", o) for o in ORIGINS_BY_KIND.get(kind, [])]
        data = mangadex._get("/chapter", params)
        items = data.get("data", [])
        past_end = False
        for item in items:
            when = _parse_dt((item.get("attributes") or {}).get("publishAt"))
            if not when:
                continue
            if when > end:                       # tri croissant : tout ce qui suit est hors période
                past_end = True
                break
            if when < start:
                continue
            out.append(item)
        offset += 100
        if past_end or not items or offset >= data.get("total", 0):
            break
        time.sleep(0.25)                          # bien en dessous de la limite de 5 requêtes / seconde de MangaDex
    return out


def _entries(items, lang):
    """Regroupe par titre et par jour local : [{when, manga_id, title, kind, chapters[]}] triés par date."""
    tz, groups = local_tz(), {}
    for item in items:
        attrs = item.get("attributes") or {}
        manga = next((r for r in item.get("relationships", []) if r.get("type") == "manga"), None)
        if not manga:
            continue
        m_attrs = manga.get("attributes") or {}
        if m_attrs.get("contentRating") in mangadex.ADULT_RATINGS:
            continue
        when = _parse_dt(attrs.get("publishAt"))
        if not when:
            continue
        when = when.astimezone(tz)
        key = (manga["id"], when.date())
        g = groups.setdefault(key, {"when": when, "manga_id": manga["id"], "chapters": [],
                                     "title": (mangadex._title(m_attrs, lang) if m_attrs else "") or "Sans titre",
                                     "kind": "webtoon" if m_attrs.get("originalLanguage") in WEBTOON_ORIGINS else "manga"})
        g["when"] = min(g["when"], when)
        g["chapters"].append(attrs.get("chapter"))
    return sorted(groups.values(), key=lambda g: (g["when"], g["title"].lower()))


def _chapter_label(chapters, lang):
    nums = []
    for c in chapters:
        try:
            nums.append(float(c))
        except (TypeError, ValueError):
            pass
    if not nums:
        return "one-shot" if lang == "en" else "chapitre unique"
    nums = sorted(set(nums))
    fmt = lambda n: str(int(n)) if n == int(n) else str(n)
    word = "ch." if lang == "fr" else "ch."
    return f"{word} {fmt(nums[0])}" if len(nums) == 1 else f"{word} {fmt(nums[0])}–{fmt(nums[-1])}"


def get_schedule(period, kind, lang="fr"):
    """-> (entries, until). Résultat gardé 15 minutes en mémoire : changer de page ou de filtre ne rappelle pas MangaDex."""
    key, now = (period, kind, lang), time.time()
    hit = _CACHE.get(key)
    if hit and hit[0] > now:
        return hit[1], hit[2]
    start, end = period_bounds(period)
    entries = _entries(_fetch(start, end, lang, kind), lang)
    if len(_CACHE) > 40:
        _CACHE.clear()
    _CACHE[key] = (now + CACHE_TTL, entries, end)
    return entries, end


def render(period, kind, ui_lang="fr", content_lang=None):
    """-> liste de pages HTML (chacune < 4096 caractères). Une seule page si peu de sorties."""
    content_lang = content_lang or getattr(Config, "SCHEDULE_LANG", "fr") or "fr"
    entries, end = get_schedule(period, kind, content_lang)
    fr = ui_lang == "fr"
    title_kind = {"all": "Mangas & webtoons" if fr else "Manga & webtoons", "manga": "Mangas" if fr else "Manga",
                  "webtoon": "Webtoons"}[kind]
    when_label = (("Cette semaine" if period == "week" else "Ce mois-ci") if fr else ("This week" if period == "week" else "This month"))
    until = f"{end.day} {MONTHS[ui_lang][end.month - 1]}"
    head = f"<b>🗓 {when_label} — {title_kind}</b>\n<i>{'Jusqu’au' if fr else 'Until'} {until} · MangaDex ({content_lang.upper()})</i>\n"
    foot = ("\n<i>Source : MangaDex. Seuls les chapitres programmés à l’avance par les groupes de scan sont listés.</i>" if fr else
            "\n<i>Source: MangaDex. Only chapters scheduled in advance by scanlation groups are listed.</i>")
    if not entries:
        empty = ("Aucune sortie programmée pour le moment sur cette période." if fr else "No scheduled release for this period yet.")
        return [head + "\n" + empty + "\n" + foot]

    blocks, current_day = [], None
    for e in entries:
        if e["when"].date() != current_day:
            current_day = e["when"].date()
            blocks.append(f"\n📅 <b>{DAYS[ui_lang][current_day.weekday()]} {current_day.day} {MONTHS[ui_lang][current_day.month - 1]}</b>")
        icon = "📱" if e["kind"] == "webtoon" else "📖"
        link = f'<a href="https://mangadex.org/title/{e["manga_id"]}">{html.escape(e["title"])}</a>'
        blocks.append(f'{icon} {e["when"].strftime("%H:%M")} · {link} — {_chapter_label(e["chapters"], ui_lang)}')

    pages, buf = [], head
    for line in blocks:
        if len(buf) + len(line) + len(foot) + 1 > PAGE_CHARS:
            pages.append(buf + foot)
            buf = head
        buf += "\n" + line
    pages.append(buf + foot)
    return pages
