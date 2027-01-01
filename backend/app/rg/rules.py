"""Checks on what players send. Mirrors the local server of the site (Node)."""
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit

MAX_LOCKS = 2  # per character
MAX_TITLE = 40
MAX_FAVORITES = 5
MAX_ABOUT = 300
MAX_AVATAR = 300_000
MAX_RELICS = 600

DATA = Path(__file__).parent / "tables"  # not "data": .gitignore skips that


def _load(name):
    return json.loads((DATA / f"{name}.json").read_text(encoding="utf-8"))


CHARACTERS = {c["id"] for c in _load("characters-list")}
CONES = {c["name"] for c in _load("cones")}
MODES = {m["id"]: m for m in _load("endgame")}

# Only these sites can be linked, so a profile cannot send visitors anywhere else.
SOCIALS = {
    "youtube": ["youtube.com", "youtu.be"],
    "twitch": ["twitch.tv"],
    "telegram": ["t.me"],
    "x": ["x.com", "twitter.com"],
    "tiktok": ["tiktok.com"],
}


def _split(text):
    if not re.match(r"https?://", text, re.I):
        text = f"https://{text}"
    if any(c.isspace() or c == "\\" for c in text):
        raise ValueError("bad url")
    url = urlsplit(text)
    if url.username or url.password or url.port or not url.hostname:
        raise ValueError("bad url")
    return url


def _social_link(name, value):
    try:
        url = _split(value)
    except ValueError:
        return None
    if re.sub(r"^(www|m)\.", "", url.hostname) not in SOCIALS[name]:
        return None
    link = urlunsplit(("https", url.netloc.lower(), url.path or "/", url.query, url.fragment))
    return link if len(link) <= 200 else None


def clean_profile(data):
    """Returns (profile, None), or (None, message saying what is wrong)."""
    about = str(data.get("about") or "").strip()
    if len(about) > MAX_ABOUT:
        return None, f"“About me” is limited to {MAX_ABOUT} characters."

    given = data.get("socials") if isinstance(data.get("socials"), dict) else {}
    socials = {}
    for name in SOCIALS:
        value = str(given.get(name) or "").strip()
        if not value:
            continue
        link = _social_link(name, value)
        if not link:
            return None, f"The {name} link must lead to {SOCIALS[name][0]}."
        socials[name] = link

    favorites = data.get("favorites") or []
    if (not isinstance(favorites, list) or len(favorites) > MAX_FAVORITES
            or any(not isinstance(i, str) or i not in CHARACTERS for i in favorites)
            or len(set(favorites)) != len(favorites)):
        return None, f"Pick up to {MAX_FAVORITES} different characters."

    avatar = data.get("avatar") or None
    if avatar is not None and (
        not isinstance(avatar, str) or len(avatar) > MAX_AVATAR
        or not re.fullmatch(r"data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/]+=*", avatar)
    ):
        return None, "The picture must be a PNG, JPEG or WebP image of a small size."
    return {"about": about, "socials": socials, "favorites": favorites, "avatar": avatar}, None


def video_link(value):
    """The link rebuilt from its video id, or None when it is not an accepted video."""
    try:
        url = _split(str(value or "").strip())
    except ValueError:
        return None
    parts = [p for p in url.path.split("/") if p]
    first = parts[0] if parts else ""
    second = parts[1] if len(parts) > 1 else ""
    query = parse_qs(url.query)
    host = url.hostname

    def youtube(video):
        return f"https://www.youtube.com/watch?v={video}" if re.fullmatch(r"[\w-]{11}", video, re.A) else None

    if host == "youtu.be":
        return youtube(first)
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        if first == "watch":
            return youtube(query.get("v", [""])[0])
        return youtube(second) if first in ("shorts", "live") else None
    if host == "b23.tv":
        return f"https://b23.tv/{first}" if re.fullmatch(r"[0-9A-Za-z]+", first) else None
    if (host in ("bilibili.com", "www.bilibili.com", "m.bilibili.com") and first == "video"
            and re.fullmatch(r"BV[0-9A-Za-z]{10}|av\d+", second, re.A)):
        part = query.get("p", [""])[0]  # a run can be one part of a longer upload
        return f"https://www.bilibili.com/video/{second}" + (f"?p={part}" if re.fullmatch(r"\d+", part, re.A) else "")
    return None


def _int_within(n, low, high):
    return type(n) is int and low <= n <= high


def read_teams(data, count):
    """Keeps only known fields. Returns (teams, None) or (None, message)."""
    if not isinstance(data, list) or len(data) != count:
        return None, f"Teams to fill in: {count}."
    used = set()
    teams = []
    for team in data:
        if not isinstance(team, list) or not 1 <= len(team) <= 4:
            return None, "A team has 1 to 4 characters."
        members = []
        for m in team:
            char = m.get("charId") if isinstance(m, dict) else None
            if not isinstance(char, str) or char not in CHARACTERS:
                return None, "Pick a character from the list."
            if char in used:
                return None, f"{char} is listed twice: characters cannot repeat within one run."
            used.add(char)
            if not _int_within(m.get("eidolon"), 0, 6):
                return None, "Eidolon goes from E0 to E6."
            cone = m.get("cone") or None
            if cone is not None and (not isinstance(cone, str) or cone not in CONES):
                return None, "Pick a Light Cone from the list."
            if cone and not _int_within(m.get("superimposition"), 1, 5):
                return None, "Superimposition goes from S1 to S5."
            members.append({"charId": char, "eidolon": m["eidolon"], "cone": cone,
                            "superimposition": m["superimposition"] if cone else None})
        teams.append(members)
    return teams, None


def _subs(relic):
    return {s.get("affixId"): (s.get("cnt", 1), s.get("step", 0)) for s in relic.get("subAffixList") or []}


def _grew_from(new, old):
    """Whether `new` can be the same piece as `old`, possibly upgraded."""
    if (new.get("tid") != old.get("tid") or new.get("mainAffixId") != old.get("mainAffixId")
            or (new.get("level") or 0) < (old.get("level") or 0)):
        return False
    now = _subs(new)
    return all(i in now and now[i][0] >= count and now[i][1] >= step for i, (count, step) in _subs(old).items())


def add_relics(inventory, builds):
    """The game gives a relic no id, so a copy is recognised by what it is."""
    out = list(inventory)
    for build in builds:
        for worn in build.get("relicList") or []:
            relic = {k: worn.get(k) for k in ("tid", "level", "mainAffixId", "subAffixList") if k in worn}
            relic["charId"] = str(build.get("avatarId"))
            at = next((i for i, old in enumerate(out) if _grew_from(relic, old)), None)
            if at is None:
                out.insert(0, relic)
            else:
                out[at] = relic
    return out[:MAX_RELICS]
