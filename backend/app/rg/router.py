"""RateGun accounts: sign-in (Discord or a proven game UID), profiles, locked
builds, build names, relic inventory, endgame results and their moderation, and
the player's showcase from Enka. Everything is kept in the database.

One account owns at most one UID. Ownership is proven by putting a code into the
in-game signature.
"""
import hashlib
import json
import logging
import re
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import delete, func, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from app.core.config import settings
from app.core.db import async_session_factory, get_session
from app.rg import rules
from app.rg.models import RgBlock, RgBuild, RgClaim, RgDoc, RgPlayer, RgResult, RgSession, RgUser

log = logging.getLogger("rategun")
router = APIRouter(prefix="/rg", tags=["rategun"])

SESSION_DAYS = 30
CLAIM_HOURS = 24
MAX_PENDING = 10
IMAGES = "https://raw.githubusercontent.com/Mar-7th/StarRailRes/master/"
# Highest first. Mods only block; reviewers edit builds and categories and check results.
ROLES = ["owner", "admin", "mod", "reviewer", "vip"]
BASE = "/rategun/"


class Refused(Exception):
    def __init__(self, status, detail):
        self.status, self.detail = status, detail


def reply(body=None, status=200):
    if body is None and status == 200:
        status = 204
    response = Response(status_code=status) if status == 204 else JSONResponse(body, status_code=status)
    response.headers["Cache-Control"] = "no-store"
    return response


def guarded(handler):
    """Turns a refusal into the {detail} answer the site shows."""
    async def wrapped(request: Request, db: AsyncSession = Depends(get_session)):
        try:
            return await handler(request, db)
        except Refused as refused:
            await db.rollback()
            return reply({"detail": refused.detail}, refused.status)
        except (httpx.HTTPError, ValueError) as error:
            log.warning("request failed: %s", type(error).__name__)
            await db.rollback()
            return reply({"detail": "Server error. Please try again."}, 502)
    wrapped.__name__ = handler.__name__
    return wrapped


def http_client():
    return httpx.AsyncClient(timeout=30, headers={"User-Agent": "RateGun"})


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def site():
    return settings.site_url.rstrip("/")


def callback_url():
    return f"{settings.api_url.rstrip('/')}{settings.api_prefix}/rg/auth/discord/callback"


def set_cookie(response, name, value, max_age):
    response.set_cookie(name, value, max_age=max_age, path="/", httponly=True, samesite="lax",
                        secure=settings.api_url.startswith("https:"))


def same_site(request: Request):
    """Changes: from the site only, and JSON only, so another website cannot make a browser send them."""
    origin = request.headers.get("origin")
    if (origin and origin != site()) or not request.headers.get("content-type", "").startswith("application/json"):
        raise Refused(403, "Forbidden")


async def read_body(request: Request, limit=10_000):
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > limit:
            raise Refused(413, "Too much data.")
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        raise Refused(400, "Bad request.")
    if not isinstance(data, dict):
        raise Refused(400, "Bad request.")
    return data


# ---------- accounts ----------

def env_ids(role):
    return [s.strip() for s in getattr(settings, f"discord_{role}_ids").split(",") if s.strip()]


def uid_list(text):
    return [s.strip() for s in text.split(",") if s.strip()]


def fixed_role(user_id, uid):
    """The role named in the server settings, which the panel cannot take away."""
    # A verified game UID proves who it is, so a role can be tied to it.
    by_uid = {"owner": uid_list(settings.owner_uids), "admin": uid_list(settings.admin_uids)}
    return next((r for r in ROLES if user_id in env_ids(r) or (uid and uid in by_uid.get(r, []))), None)


def role_of(user):
    """The highest role only; an ordinary player has none."""
    if not user:
        return None
    fixed = fixed_role(user.id, user.uid)
    return next((r for r in ROLES if r == fixed or r in (user.roles or [])), None)


def roles_of(user):
    role = role_of(user)
    return [role] if role else []


def rank(role):
    return len(ROLES) - ROLES.index(role) if role else 0


def is_admin(user):
    return rank(role_of(user)) >= rank("admin")


def can_edit(user):
    return is_admin(user) or role_of(user) == "reviewer"


def can_block(user):
    return rank(role_of(user)) >= rank("mod")


def add_roles(user, roles):
    user.roles = sorted(set(user.roles or []) | set(roles))


def new_user(user_id):
    return RgUser(id=user_id, since=now_iso(), roles=[], codes={}, profile={}, locks=[], titles={}, relics=[])


def identity(user):
    """A Discord account shows Discord's name and picture, a UID account the game's."""
    return {
        "displayName": user.display_name,
        "avatarUrl": (user.profile or {}).get("avatar") or user.avatar_url,
        "discord": not user.id.startswith("uid:"),
        "roles": roles_of(user),
    }


def card(user):
    profile = user.profile or {}
    return {**identity(user), "about": profile.get("about", ""), "socials": profile.get("socials", {}),
            "favorites": profile.get("favorites", [])}


def public_user(user):
    uid = user.uid
    return {
        "id": user.id, **card(user),
        "customAvatar": bool((user.profile or {}).get("avatar")),
        "verified": bool(uid), "uid": uid, "uids": [uid] if uid else [],
        "accounts": [{"uid": uid, "nickname": user.nickname, "verified": True}] if uid else [],
    }


async def session_user(request: Request, db: AsyncSession, lock=False):
    token = request.cookies.get("rg_session")
    if not token:
        return None
    session = await db.get(RgSession, sha(token))
    if not session or session.expires <= time.time():
        return None
    # A lock on the row keeps two clicks at once from overwriting each other.
    user = await db.get(RgUser, session.user_id, with_for_update=lock or None)
    return None if user and await is_blocked(db, user) else user  # a blocked account is a visitor


async def is_blocked(db, user):
    keys = [f"user/{user.id}"] + ([f"uid/{user.uid}"] if user.uid else [])
    return bool((await db.execute(select(RgBlock.key).where(RgBlock.key.in_(keys)))).first())


async def hidden_uids(db):
    """UIDs that are blocked themselves or belong to a blocked account."""
    keys = (await db.execute(select(RgBlock.key))).scalars().all()
    ids = [key[5:] for key in keys if key.startswith("user/")]
    owned = (await db.execute(select(RgUser.uid).where(RgUser.id.in_(ids), RgUser.uid.is_not(None)))).scalars().all()
    return {key[4:] for key in keys if key.startswith("uid/")} | set(owned)


async def signed_in(request, db, lock=False):
    user = await session_user(request, db, lock)
    if not user:
        raise Refused(401, "Sign in first.")
    return user


async def start_session(db, response, user_id):
    token = secrets.token_urlsafe(32)
    await db.execute(delete(RgSession).where(RgSession.expires <= time.time()))
    db.add(RgSession(hash=sha(token), user_id=user_id, expires=time.time() + SESSION_DAYS * 86400))
    set_cookie(response, "rg_session", token, SESSION_DAYS * 86400)


async def owner_of(db, uid):
    return (await db.execute(select(RgUser).where(RgUser.uid == uid))).scalar_one_or_none()


def forget_game_data(user):
    user.uid, user.nickname = None, ""
    user.locks, user.titles, user.relics = [], {}, []


async def attach(db, user, uid, nickname):
    """Links the UID to the user; anyone who held it before loses it."""
    other = await owner_of(db, uid)
    if other and other.id != user.id:
        if other.id.startswith("uid:"):  # a UID-only account moves into this one
            for field in ("profile", "locks", "titles", "relics"):
                if not getattr(user, field):
                    setattr(user, field, getattr(other, field))
            add_roles(user, other.roles or [])
            await db.execute(update(RgResult).where(RgResult.user_id == other.id).values(user_id=user.id))
            await db.execute(delete(RgSession).where(RgSession.user_id == other.id))
            await db.delete(other)
        else:
            forget_game_data(other)
        await db.flush()  # the UID is unique: free it before it is given away
    user.uid, user.nickname = uid, nickname
    db.add(user)


# ---------- the game ----------

async def player_of(uid):
    """The courier's answer for a UID; None when there is no such player."""
    async with http_client() as client:
        res = await client.get(f"{settings.enka_courier}/uid/{uid}")
    if res.status_code == 404:
        return None
    res.raise_for_status()
    body = res.json()
    data = body.get("data") or {}
    info = data.get("detailInfo") or data.get("player") or {}
    return {
        "source": body.get("source"),
        "nickname": str(info.get("nickname") or "")[:40],
        "signature": str(info.get("signature") or ""),
        "headIcon": info.get("headIcon"),
        "builds": (data.get("detailInfo") or {}).get("avatarDetailList") or [],
        # Only the game's own answer goes on the leaderboards.
        "detail": data.get("detailInfo") if body.get("source") == "Enka" else None,
    }


async def showcase_of(uid):
    """The owner's showcase as the game reports it, or None when Enka is not answering."""
    player = await player_of(uid)
    return player["builds"] if player and player["source"] == "Enka" else None


async def game_avatar(head_icon):
    try:
        async with http_client() as client:
            avatars = (await client.get(f"{IMAGES}index_new/en/avatars.json")).json()
        icon = (avatars.get(str(head_icon)) or {}).get("icon")
        return IMAGES + icon if icon else None
    except (httpx.HTTPError, ValueError):
        return None


def whole(value):
    return value if type(value) is int and 0 <= value < 2**31 else None


async def remember_showcase(db, uid, info):
    """Keeps what the game reports: a character that left the showcase stays as it was last seen."""
    record = info.get("recordInfo") or {}
    player = await db.get(RgPlayer, uid, with_for_update=True) or RgPlayer(uid=uid)
    player.nickname = str(info.get("nickname") or "")[:40]
    player.level = whole(info.get("level"))
    player.head_icon = whole(info.get("headIcon"))
    player.achievements = whole(record.get("achievementCount"))
    player.character_count = whole(record.get("avatarCount"))
    player.updated_at = now_iso()
    db.add(player)
    seen = set()
    for build in info.get("avatarDetailList") or []:
        avatar_id = whole(build.get("avatarId"))
        if avatar_id is None or avatar_id in seen:  # a support character can be listed twice
            continue
        seen.add(avatar_id)
        row = await db.get(RgBuild, (uid, avatar_id)) or RgBuild(uid=uid, avatar_id=avatar_id)
        row.build = build
        db.add(row)
    await db.commit()


async def keep_showcase(uid, detail):
    """Saves a freshly verified UID's showcase; in its own session, so a failure leaves the sign-in alone."""
    if not detail:
        return
    try:
        async with async_session_factory() as db:
            await remember_showcase(db, uid, detail)
    except Exception:
        log.exception("could not save a showcase")


@router.get("/enka/uid/{uid}")
async def enka(uid: str, db: AsyncSession = Depends(get_session)):
    """The showcase for the site: the courier only lets its own site call it from a browser."""
    if not re.fullmatch(r"\d{9}", uid, re.A):
        return reply({"detail": "A UID is 9 digits."}, 400)
    try:
        async with http_client() as client:
            res = await client.get(f"{settings.enka_courier}/uid/{uid}")
    except httpx.HTTPError:
        return reply({"detail": "The game data service is not answering."}, 502)
    if res.status_code == 200:
        try:
            body = res.json()
            # Only the game's own answer goes on the leaderboards.
            if body.get("source") == "Enka":
                await remember_showcase(db, uid, body["data"]["detailInfo"])
        except Exception:  # the visitor still gets the showcase if saving it failed
            log.exception("could not save a showcase")
            await db.rollback()
    return Response(res.content, status_code=res.status_code, media_type="application/json")


# ---------- leaderboards ----------

@router.get("/showcases")
@guarded
async def showcases(request, db):
    hidden = await hidden_uids(db)
    rows = [p for p in (await db.execute(select(RgPlayer))).scalars().all() if p.uid not in hidden]
    return reply([{"uid": p.uid, "nickname": p.nickname, "level": p.level, "headIcon": p.head_icon,
                   "achievements": p.achievements, "characterCount": p.character_count,
                   "updatedAt": p.updated_at} for p in rows])


@router.get("/boards/{avatar_id}")
@guarded
async def board(request, db):
    """Every known build of one character: showcased and locked. The site ranks them."""
    text = request.path_params["avatar_id"]
    if not re.fullmatch(r"\d{4}", text, re.A):
        raise Refused(404, "Not found")
    found = {}
    shown = await db.execute(select(RgBuild.uid, RgPlayer.nickname, RgBuild.build)
                             .join(RgPlayer, RgPlayer.uid == RgBuild.uid)
                             .where(RgBuild.avatar_id == int(text)))
    for uid, nickname, build in shown.all():
        found[uid] = {"uid": uid, "nickname": nickname, "builds": [build]}
    locked = await db.execute(select(RgUser.uid, RgUser.nickname, RgUser.locks).where(RgUser.uid.is_not(None)))
    for uid, nickname, locks in locked.all():
        builds = [lock["build"] for lock in locks or [] if lock["charId"] == text]
        if builds:
            found.setdefault(uid, {"uid": uid, "nickname": nickname, "builds": []})["builds"] += builds
    hidden = await hidden_uids(db)
    return reply([player for uid, player in found.items() if uid not in hidden])


# ---------- sub-categories ----------

@router.get("/categories")
@guarded
async def categories(request, db):
    """The sub-categories saved on the site; version 0 until somebody saves."""
    row = await db.get(RgDoc, "categories")
    return reply({"version": row.version if row else 0, "data": row.data if row else None})


@router.put("/categories")
@guarded
async def save_categories(request, db):
    same_site(request)
    user = await signed_in(request, db)
    if not can_edit(user):
        raise Refused(403, "Reviewers only.")
    body = await read_body(request, 3_000_000)
    data, version = body.get("data"), body.get("version")
    if not isinstance(data, list) or len(data) > 2000 or not all(
            isinstance(c, dict) and isinstance(c.get("id"), str) and isinstance(c.get("charId"), str) for c in data):
        raise Refused(400, "The category list is malformed.")
    row = await db.get(RgDoc, "categories", with_for_update=True)
    # Somebody else saved in between: theirs must not be overwritten unseen.
    if version != (row.version if row else 0):
        raise Refused(409, "The categories were changed by someone else. Reload the page and make your change again.")
    row = row or RgDoc(key="categories", version=0)
    row.data, row.version, row.at, row.by = data, row.version + 1, now_iso(), user.id
    db.add(row)
    await db.commit()
    return reply({"version": row.version})


# ---------- sign-in ----------

def configured():
    return bool(settings.discord_client_id and settings.discord_client_secret)


@router.get("/status")
async def status():
    return reply({"configured": configured()})


def to_site(path):
    return RedirectResponse(f"{site()}{BASE}#/{path}", status_code=302)


@router.get("/auth/discord")
async def discord_start():
    if not configured():
        return to_site("login/config")
    state = secrets.token_urlsafe(32)
    query = urlencode({"client_id": settings.discord_client_id, "redirect_uri": callback_url(),
                       "response_type": "code", "scope": "identify", "state": state})
    response = RedirectResponse(f"https://discord.com/oauth2/authorize?{query}", status_code=302)
    set_cookie(response, "rg_state", state, 600)
    return response


async def discord_identity(code):
    async with http_client() as client:
        token = await client.post("https://discord.com/api/oauth2/token", data={
            "client_id": settings.discord_client_id, "client_secret": settings.discord_client_secret,
            "grant_type": "authorization_code", "code": code, "redirect_uri": callback_url()})
        token.raise_for_status()
        me = await client.get("https://discord.com/api/users/@me",
                              headers={"Authorization": f"Bearer {token.json()['access_token']}"})
        me.raise_for_status()
    return me.json()


@router.get("/auth/discord/callback")
async def discord_callback(request: Request, db: AsyncSession = Depends(get_session)):
    state, code = request.query_params.get("state"), request.query_params.get("code")
    try:
        if not code or not state or state != request.cookies.get("rg_state"):
            raise ValueError("state")
        me = await discord_identity(code)

        before = await session_user(request, db)
        user = await db.get(RgUser, me["id"]) or new_user(me["id"])  # the first sign-in registers
        user.display_name = me.get("global_name") or me["username"]
        user.avatar_url = (f"https://cdn.discordapp.com/avatars/{me['id']}/{me['avatar']}.png?size=128"
                           if me.get("avatar") else None)
        if await is_blocked(db, user):
            response = to_site("login/blocked")
            set_cookie(response, "rg_state", "", 0)
            return response
        # Roles named in .env are written to the database too.
        user.roles = sorted(set(user.roles or []) | {r for r in ROLES if user.id in env_ids(r)})
        db.add(user)
        # Someone signed in by UID connects Discord: it becomes the same account.
        if before and before.id.startswith("uid:") and not user.uid and before.uid:
            await attach(db, user, before.uid, before.nickname)
        response = to_site("account" if user.uid else "link")
        await start_session(db, response, user.id)
        await db.commit()
    except (httpx.HTTPError, KeyError, ValueError) as error:
        log.warning("Discord sign-in failed: %s", type(error).__name__)
        await db.rollback()
        response = to_site("login/failed")
    set_cookie(response, "rg_state", "", 0)
    return response


@router.get("/me")
@guarded
async def me(request, db):
    user = await session_user(request, db)
    return reply(public_user(user)) if user else reply(status=204)


@router.post("/auth/logout")
@guarded
async def logout(request, db):
    same_site(request)
    token = request.cookies.get("rg_session")
    if token:
        await db.execute(delete(RgSession).where(RgSession.hash == sha(token)))
        await db.commit()
    response = reply(status=204)
    set_cookie(response, "rg_session", "", 0)
    return response


# ---------- proving a UID ----------

async def claimant(request, db):
    """Who is proving a UID: the signed-in user, or a visitor known by a cookie."""
    user = await session_user(request, db, lock=True)
    if user:
        return user, user, None
    key = request.cookies.get("rg_claim") or secrets.token_urlsafe(32)
    await db.execute(delete(RgClaim).where(RgClaim.expires <= time.time()))
    claim = await db.get(RgClaim, sha(key)) or RgClaim(hash=sha(key), codes={}, expires=0)
    claim.expires = time.time() + CLAIM_HOURS * 3600
    db.add(claim)
    return None, claim, key


async def uid_request(request, db):
    same_site(request)
    body = await read_body(request)
    uid = str(body.get("uid") or "")
    if not re.fullmatch(r"\d{9}", uid, re.A):
        raise Refused(400, "A UID is 9 digits.")
    user, holder, key = await claimant(request, db)
    if user and user.uid and user.uid != uid:
        raise Refused(409, "Only one UID per account. Unlink the current one first.")
    return uid, user, holder, key, body.get("fresh") is True


def new_code():
    # Digits only: the game's word filter refused some codes made of random letters.
    return f"RG-{100 + secrets.randbelow(900)}-{100 + secrets.randbelow(900)}"


@router.post("/uids/code")
@guarded
async def uid_code(request, db):
    uid, user, holder, key, fresh = await uid_request(request, db)
    code = (holder.codes or {}).get(uid)
    # Codes of the old letter form are replaced; "fresh" asks for another one.
    if fresh or not (code or "").startswith("RG-"):
        code = new_code()
    holder.codes = {**(holder.codes or {}), uid: code}
    await db.commit()
    response = reply({"code": code, "verified": bool(user) and user.uid == uid})
    if key:
        set_cookie(response, "rg_claim", key, CLAIM_HOURS * 3600)
    return response


@router.post("/uids/verify")
@guarded
async def uid_verify(request, db):
    uid, user, holder, key, _ = await uid_request(request, db)
    if uid in await hidden_uids(db):
        raise Refused(403, "This UID is blocked.")
    code = (holder.codes or {}).get(uid)
    player = await player_of(uid) if code else None
    if not code or not player or code not in player["signature"].upper():
        raise Refused(409, "The code is not in your signature yet. Enka takes a while to update, try again in a few minutes.")
    if user:
        await attach(db, user, uid, player["nickname"])
        await db.commit()
        await keep_showcase(uid, player.get("detail"))
        return reply(public_user(user))

    owner = await owner_of(db, uid)
    # The signature alone must not open an account that has a stronger sign-in.
    if owner and not owner.id.startswith("uid:"):
        raise Refused(403, "This UID belongs to a Discord account. Sign in with Discord.")
    owner = owner or await db.get(RgUser, f"uid:{uid}") or new_user(f"uid:{uid}")
    owner.display_name = player["nickname"] or uid
    owner.avatar_url = await game_avatar(player["headIcon"])
    await attach(db, owner, uid, player["nickname"])
    await db.execute(delete(RgClaim).where(RgClaim.hash == sha(key)))
    response = reply(public_user(owner))
    await start_session(db, response, owner.id)
    set_cookie(response, "rg_claim", "", 0)
    await db.commit()
    await keep_showcase(uid, player.get("detail"))
    return response


@router.delete("/uids")
@guarded
async def uid_unlink(request, db):
    same_site(request)
    user = await signed_in(request, db, lock=True)
    if user.id.startswith("uid:"):
        raise Refused(409, "This account is the UID itself. Sign out instead.")
    forget_game_data(user)
    await db.commit()
    return reply(public_user(user))


# ---------- profiles ----------

@router.get("/players")
@guarded
async def players(request, db):
    hidden = await hidden_uids(db)
    users = (await db.execute(select(RgUser).where(RgUser.uid.is_not(None)))).scalars().all()
    users = [u for u in users if u.uid not in hidden]
    return reply([{**identity(u), "uid": u.uid, "nickname": u.nickname} for u in users])


@router.get("/relics")
@guarded
async def all_relics(request, db):
    hidden = await hidden_uids(db)
    users = (await db.execute(select(RgUser).where(RgUser.uid.is_not(None)))).scalars().all()
    users = [u for u in users if u.uid not in hidden]
    return reply([{"uid": u.uid, "name": u.display_name, "relic": r} for u in users for r in (u.relics or [])])


@router.get("/profile/{uid}")
async def profile_of(uid: str, request: Request, db: AsyncSession = Depends(get_session)):
    if not re.fullmatch(r"\d{9}", uid, re.A):
        return reply({"detail": "Not found"}, 404)
    owner = None if uid in await hidden_uids(db) else await owner_of(db, uid)
    viewer = await session_user(request, db)
    return reply({
        "userId": None, "uid": uid, "verified": bool(owner),
        "roles": roles_of(owner) if owner else [],
        "rep": {"net": 0, "up": 0, "down": 0, "myVote": 0}, "locks": [],
        "owner": card(owner) if owner else None,
        "builds": (owner.locks or []) if owner else [],
        "titles": (owner.titles or {}) if owner else {},
        "shownBoards": (owner.profile or {}).get("boards", {}) if owner else {},
        "relics": (owner.relics or []) if owner else [],
        "isOwn": bool(owner) and bool(viewer) and viewer.id == owner.id,
    })


@router.put("/profile")
@guarded
async def save_profile(request, db):
    same_site(request)
    await signed_in(request, db)
    profile, problem = rules.clean_profile(await read_body(request, 400_000))
    if problem:
        raise Refused(400, problem)
    user = await signed_in(request, db, lock=True)
    user.profile = {**profile, "boards": (user.profile or {}).get("boards", {})}
    await db.commit()
    return reply(public_user(user))


@router.put("/shown-board")
@guarded
async def show_board(request, db):
    """Which sub-category's place and score a build is shown with."""
    same_site(request)
    user = await signed_in(request, db, lock=True)
    body = await read_body(request)
    key = str(body.get("key") or "")
    if not any(lock["id"] == key for lock in user.locks or []) and not re.fullmatch(r"live:\d{4}", key, re.A):
        raise Refused(404, "No such build.")
    category = str(body.get("categoryId") or "")
    if category and not re.fullmatch(r"[a-z0-9-]{1,80}", category, re.A | re.I):
        raise Refused(400, "No such leaderboard.")
    boards = {k: v for k, v in (user.profile or {}).get("boards", {}).items() if k != key}
    if category:
        boards[key] = category
    # Kept in the profile column: a new column would need a manual ALTER on the live database.
    user.profile = {**(user.profile or {}), "boards": boards}
    await db.commit()
    return reply({"shownBoards": boards})


# ---------- locked builds, build names, relics ----------

@router.put("/locks")
@guarded
async def lock_build(request, db):
    same_site(request)
    user = await signed_in(request, db)
    char = str((await read_body(request)).get("charId") or "")
    if not user.uid:
        raise Refused(403, "Verify your UID first.")
    full = f"A character can have {rules.MAX_LOCKS} locked builds. Remove one first."
    if sum(lock["charId"] == char for lock in user.locks or []) >= rules.MAX_LOCKS:
        raise Refused(409, full)
    # The build comes from the game, never from the browser, so it cannot be made up.
    build = next((b for b in await showcase_of(user.uid) or [] if str(b.get("avatarId")) == char), None)
    if not build:
        raise Refused(404, "This character is not in your showcase right now.")
    await db.refresh(user, with_for_update=True)
    own = [lock for lock in user.locks or [] if lock["charId"] == char]
    if len(own) >= rules.MAX_LOCKS:
        raise Refused(409, full)
    if any(lock["build"] == build for lock in own):
        raise Refused(409, "This exact build is already locked.")
    user.locks = [*(user.locks or []), {"id": secrets.token_hex(6), "charId": char, "build": build}]
    await db.commit()
    return reply({"builds": user.locks})


@router.delete("/locks")
@guarded
async def unlock_build(request, db):
    same_site(request)
    user = await signed_in(request, db, lock=True)
    lock_id = str((await read_body(request)).get("id") or "")
    if not user.uid:
        raise Refused(403, "Verify your UID first.")
    user.locks = [lock for lock in user.locks or [] if lock["id"] != lock_id]
    user.titles = {k: v for k, v in (user.titles or {}).items() if k != lock_id}
    await db.commit()
    return reply({"builds": user.locks})


@router.put("/titles")
@guarded
async def name_build(request, db):
    same_site(request)
    user = await signed_in(request, db, lock=True)
    body = await read_body(request)
    key = str(body.get("key") or "")
    if not any(lock["id"] == key for lock in user.locks or []) and not re.fullmatch(r"live:\d{4}", key, re.A):
        raise Refused(404, "No such build.")
    title = str(body.get("title") or "").strip()
    if len(title) > rules.MAX_TITLE:
        raise Refused(400, f"A build name is limited to {rules.MAX_TITLE} characters.")
    titles = {k: v for k, v in (user.titles or {}).items() if k != key}
    if title:
        titles[key] = title
    user.titles = titles
    await db.commit()
    return reply({"titles": user.titles})


@router.post("/relics/sync")
@guarded
async def sync_relics(request, db):
    """Copies every relic worn in the showcase into the inventory."""
    same_site(request)
    user = await signed_in(request, db)
    if not user.uid:
        raise Refused(403, "Verify your UID first.")
    builds = await showcase_of(user.uid)
    if builds:
        await db.refresh(user, with_for_update=True)
        user.relics = rules.add_relics(user.relics or [], builds)
        await db.commit()
    return reply({"relics": user.relics or []})


# ---------- endgame results ----------

def result_json(r, public=False):
    out = {"id": r.id, "uid": r.uid, "nickname": r.nickname, "mode": r.mode, "value": r.value,
           "version": r.version, "starward": r.starward, "teams": r.teams, "video": r.video,
           "status": r.status, "createdAt": r.created_at, "reviewedAt": r.reviewed_at}
    if not public:  # what anyone may see carries no Discord ids
        out.update(userId=r.user_id, reason=r.reason, reviewedBy=r.reviewed_by)
    return out


async def results_where(db, *conditions, oldest_first=False):
    order = RgResult.created_at.asc() if oldest_first else RgResult.created_at.desc()
    return (await db.execute(select(RgResult).where(*conditions).order_by(order))).scalars().all()


@router.get("/results")
@guarded
async def approved_results(request, db):
    uid = request.query_params.get("uid")
    conditions = [RgResult.status == "approved"] + ([RgResult.uid == uid] if uid else [])
    hidden = await hidden_uids(db)
    return reply([result_json(r, public=True) for r in await results_where(db, *conditions) if r.uid not in hidden])


@router.get("/results/mine")
@guarded
async def my_results(request, db):
    user = await signed_in(request, db)
    return reply([result_json(r) for r in await results_where(db, RgResult.user_id == user.id)])


@router.get("/results/queue")
@guarded
async def queue(request, db):
    user = await signed_in(request, db)
    if not can_edit(user):
        raise Refused(403, "Reviewers only.")
    return reply([result_json(r) for r in await results_where(db, RgResult.status == "pending", oldest_first=True)])


@router.post("/results")
@guarded
async def submit_result(request, db):
    same_site(request)
    user = await signed_in(request, db, lock=True)
    body = await read_body(request)
    mode = rules.MODES.get(str(body.get("mode")))
    if not mode:
        raise Refused(400, "Pick a mode.")
    if not user.uid or user.uid != str(body.get("uid")):
        raise Refused(403, "Results can only be sent from a verified UID.")
    value, version = body.get("value"), body.get("version")
    if type(value) is not int or not 0 <= value <= mode["max"]:
        raise Refused(400, f"{mode['metric']}: a whole number from 0 to {mode['max']}.")
    if not isinstance(version, str) or not re.fullmatch(r"\d\.\d", version, re.A):
        raise Refused(400, "Write the game version like 4.8.")
    starward = body.get("starward") is True
    if starward and not mode.get("starward"):
        raise Refused(400, "This mode has no Starward stage.")
    teams, problem = rules.read_teams(body.get("teams"), mode["teams"] + (1 if starward else 0))
    if problem:
        raise Refused(400, problem)
    video = rules.video_link(body.get("video"))
    if not video:
        raise Refused(400, "A YouTube or Bilibili video link is required.")
    waiting = (await db.execute(select(func.count()).select_from(RgResult)
               .where(RgResult.user_id == user.id, RgResult.status == "pending"))).scalar_one()
    if waiting >= MAX_PENDING:
        raise Refused(429, "Too many results are waiting for review. Please wait for a decision.")
    result = RgResult(id=secrets.token_hex(8), user_id=user.id, uid=user.uid, nickname=user.nickname,
                      mode=mode["id"], value=value, version=version, starward=starward, teams=teams,
                      video=video, status="pending", reason="", created_at=now_iso())
    db.add(result)
    await db.commit()
    return reply(result_json(result), 201)


@router.post("/results/{result_id}/review")
@guarded
async def review_result(request, db):
    same_site(request)
    user = await signed_in(request, db)
    if not can_edit(user):
        raise Refused(403, "Reviewers only.")
    result = await db.get(RgResult, request.path_params["result_id"])
    if not result:
        raise Refused(404, "Result not found.")
    body = await read_body(request)
    if body.get("status") not in ("approved", "rejected"):
        raise Refused(400, "Unknown decision.")
    result.status, result.reason = body["status"], str(body.get("reason") or "")[:200]
    result.reviewed_by, result.reviewed_at = user.id, now_iso()
    await db.commit()
    return reply(result_json(result))


@router.delete("/results/{result_id}")
@guarded
async def delete_result(request, db):
    same_site(request)
    user = await signed_in(request, db)
    result = await db.get(RgResult, request.path_params["result_id"])
    if not result:
        raise Refused(404, "Result not found.")
    if result.user_id != user.id and not can_edit(user):
        raise Refused(403, "No access.")
    await db.delete(result)
    await db.commit()
    return reply(status=204)


# ---------- roles and blocking ----------

async def account_list(db, actor):
    """What the panel shows of an account, and no more."""
    users = (await db.execute(select(RgUser).order_by(RgUser.since))).scalars().all()
    return [{"id": u.id, "method": "uid" if u.id.startswith("uid:") else "discord", "nickname": u.display_name,
             "uid": u.uid, "role": role_of(u) or "", "editable": may_edit_role(actor, u)} for u in users]


def may_edit_role(actor, target):
    if target.id == actor.id or fixed_role(target.id, target.uid):
        return False
    return role_of(actor) == "owner" or role_of(target) != "owner"


async def admin_user(request, db):
    user = await signed_in(request, db)
    if not is_admin(user):
        raise Refused(403, "Owners and admins only.")
    return user


@router.get("/admin/accounts")
@guarded
async def admin_accounts(request, db):
    return reply(await account_list(db, await admin_user(request, db)))


@router.put("/admin/role")
@guarded
async def set_role(request, db):
    same_site(request)
    actor = await admin_user(request, db)
    body = await read_body(request)
    role = str(body.get("role") or "")
    target = await db.get(RgUser, str(body.get("id") or ""), with_for_update=True)
    if not target:
        raise Refused(404, "No such account.")
    if role and role not in ROLES:
        raise Refused(400, "No such role.")
    if not may_edit_role(actor, target) or (role == "owner" and role_of(actor) != "owner"):
        raise Refused(403, "You cannot change this role.")
    target.roles = [role] if role else []
    await db.commit()
    return reply(await account_list(db, actor))


async def moderator(request, db):
    user = await signed_in(request, db)
    if not can_block(user):
        raise Refused(403, "Moderators only.")
    return user


async def block_list(db):
    rows = (await db.execute(select(RgBlock).order_by(RgBlock.at))).scalars().all()
    out = []
    for row in rows:
        kind, value = row.key.split("/", 1)
        account = await (db.get(RgUser, value) if kind == "user" else owner_of(db, value))
        out.append({"kind": kind, "value": value, "at": row.at,
                    "nickname": account.display_name if account else ""})
    return out


async def block_keys(db, actor, text):
    """A UID or an account id -> everything the block covers, or a refusal."""
    target = text.strip()
    is_uid = bool(re.fullmatch(r"\d{9}", target, re.A))
    user = await (owner_of(db, target) if is_uid else db.get(RgUser, target))
    uid = target if is_uid else (user.uid if user else None)
    if not is_uid and not user and not await db.get(RgBlock, f"user/{target}"):
        raise Refused(404, "No such account or UID.")
    theirs = max(rank(role_of(user)), rank(fixed_role(user.id if user else "", uid)))
    mine = role_of(actor)
    if (user and user.id == actor.id) or (uid and uid == actor.uid):
        raise Refused(403, "You cannot block yourself.")
    if mine != "owner" and (theirs >= rank("owner") or (mine == "mod" and theirs >= rank("mod"))):
        raise Refused(403, "You cannot block this account.")
    user_id = user.id if user else (None if is_uid else target)
    return ([f"uid/{uid}"] if uid else []) + ([f"user/{user_id}"] if user_id else [])


@router.get("/blocks")
@guarded
async def blocks(request, db):
    await moderator(request, db)
    return reply(await block_list(db))


async def change_blocks(request, db, blocked):
    same_site(request)
    actor = await moderator(request, db)
    keys = await block_keys(db, actor, str((await read_body(request)).get("target") or ""))
    for key in keys:
        row = await db.get(RgBlock, key)
        if blocked and not row:
            db.add(RgBlock(key=key, at=now_iso(), by=actor.id))
        elif not blocked and row:
            await db.delete(row)
    await db.commit()
    return reply(await block_list(db))


@router.put("/blocks")
@guarded
async def block(request, db):
    return await change_blocks(request, db, True)


@router.delete("/blocks")
@guarded
async def unblock(request, db):
    return await change_blocks(request, db, False)
