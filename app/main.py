"""cosmoslab recipes: a public, no-nonsense recipe site. Anyone signed in by an emailed link can post
recipes in a fixed format and upvote; the most-voted recipes rise to the top."""
import asyncio
import base64
import contextlib
import datetime as dt
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yaml
from fastapi import FastAPI, Form, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations

from . import mail
from .db import DB
from .recipe import LIMITS, MAX, RESERVED, TAGS, slugify, validate

HERE = Path(__file__).parent
log = logging.getLogger("recipes")
SESSION_DAYS = 90
LINK_MINUTES = 20
HIDE_AT_REPORTS = 3
REASONS = {"spam": "Spam or advertising", "offensive": "Offensive", "copied": "Copied from somewhere else",
           "not-recipe": "Not a recipe"}


def turnstile_ok(secret: str, token: str, remote_ip: str) -> bool:
    """Ask Cloudflare whether the Turnstile token from the form is genuine (fails closed)."""
    if not token:
        return False
    body = urllib.parse.urlencode({"secret": secret, "response": token, "remoteip": remote_ip}).encode()
    try:
        with urllib.request.urlopen("https://challenges.cloudflare.com/turnstile/v0/siteverify", data=body, timeout=10) as r:
            return bool(json.load(r).get("success"))
    except (OSError, ValueError) as ex:
        log.warning("turnstile check failed: %s", ex)
        return False


def h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


SAFE_NEXT = re.compile(r"/[A-Za-z0-9/_\-?=&#.%+]*")
EMAIL = re.compile(r"[^@\s{}\"]{1,100}@[^@\s{}\"]{1,100}\.[^@\s{}\"]{1,50}")


def create_app(env: dict | None = None) -> FastAPI:
    e = {**os.environ, **(env or {})}
    base = e.get("BASE_URL", "https://recipes.cosmoslab.dev").rstrip("/")
    owners = {x.strip().lower() for x in e.get("OWNER_EMAILS", "").split(",") if x.strip()}
    mail_host, mail_port = e.get("MAIL_HOST", ""), int(e.get("MAIL_PORT", "25"))
    sender = e.get("MAIL_FROM", "cosmoslab recipes <service@cosmoslab.dev>")
    indexnow_key = e.get("INDEXNOW_KEY", "")
    g_id, g_secret = e.get("GOOGLE_CLIENT_ID", ""), e.get("GOOGLE_CLIENT_SECRET", "")
    ts_key, ts_secret = e.get("TURNSTILE_SITEKEY", ""), e.get("TURNSTILE_SECRET", "")
    google_token_url = e.get("GOOGLE_TOKEN_URL", "https://oauth2.googleapis.com/token")
    secure = base.startswith("https://")
    db = DB(Path(e.get("DATA_DIR", "data")) / "recipes.db")

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with _app.state.mcp.session_manager.run():
            yield

    app = FastAPI(title="cosmoslab recipes API", version="1.0.0", lifespan=lifespan, docs_url="/api/docs", redoc_url=None,
                  openapi_url="/api/openapi.json",
                  description="Community recipes ranked by votes. Reads are open; adding and voting need a personal "
                              "token from /me sent as `Authorization: Bearer cr_...`. MCP server at /mcp.")
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"],
                       allow_headers=["Authorization", "Content-Type", "Mcp-Session-Id", "Mcp-Protocol-Version"],
                       expose_headers=["Mcp-Session-Id"])
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    tpl = Jinja2Templates(directory=HERE / "templates")
    tpl.env.globals.update(google=bool(g_id and g_secret), turnstile=ts_key if ts_secret else "", base=base, tags_all=TAGS, limits=LIMITS, maxes=MAX, reasons=REASONS,
                           year=dt.date.today().year)
    tpl.env.filters["day"] = lambda ts: dt.datetime.fromtimestamp(ts).strftime("%b %-d, %Y")
    tpl.env.filters["iso"] = lambda ts: dt.datetime.fromtimestamp(ts, dt.UTC).date().isoformat()

    def notify(subject: str, body: str) -> None:
        for o in owners:
            threading.Thread(target=mail.send, args=(mail_host, mail_port, sender, o, subject, body), daemon=True).start()

    def ping(urls: list[str]) -> None:
        if not indexnow_key or not secure:
            return
        host = urlparse(base).hostname
        body = json.dumps({"host": host, "key": indexnow_key, "keyLocation": f"{base}/{indexnow_key}.txt",
                           "urlList": urls}).encode()
        def go():
            try:
                urllib.request.urlopen(urllib.request.Request("https://api.indexnow.org/indexnow", data=body,
                                       headers={"Content-Type": "application/json"}), timeout=20)
            except OSError as ex:
                log.warning("indexnow ping failed: %s", ex)
        threading.Thread(target=go, daemon=True).start()

    # ---- seed: recipes/*.yaml in the repo are published once, under the first owner's account
    def seed() -> None:
        seed_dir = Path(e.get("SEED_DIR", HERE.parent / "recipes"))
        if not owners or not seed_dir.is_dir():
            return
        owner = min(owners)
        uid = user_for(owner, default_name="cosmoslab")
        for p in sorted(seed_dir.glob("*.yaml")):
            if db.one("SELECT 1 FROM recipes WHERE slug=?", p.stem):
                continue
            y = yaml.safe_load(p.read_text())
            steps = [f"{s['title']}: {s['text']}" if s.get("title") else s["text"] for s in y["steps"]]
            ts = time.mktime(dt.date.fromisoformat(str(y["added"])).timetuple()) + 12 * 3600
            db.run("INSERT INTO recipes (slug,user_id,name,description,servings,minutes,ingredients,steps,notes,"
                   "tags,created,updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", p.stem, uid, y["name"],
                   " ".join(y["description"].split()), y["servings"], y.get("minutes"),
                   json.dumps(y["ingredients"]), json.dumps(steps), json.dumps(y.get("notes", [])),
                   json.dumps([t for t in TAGS if t in y.get("tags", [])]), ts, ts)

    def user_for(email: str, default_name: str | None = None) -> int:
        r = db.one("SELECT id FROM users WHERE email=?", email)
        if r:
            return r["id"]
        return db.run("INSERT INTO users (email,name,created) VALUES (?,?,?)", email, default_name, time.time())

    seed()

    # ---- helpers
    def me(request: Request):
        tok = request.cookies.get("s")
        if not tok:
            return None
        r = db.one("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.hash=? AND s.expires>?",
                   h(tok), time.time())
        return r if r and not r["banned"] else None

    def is_owner(u) -> bool:
        return bool(u) and u["email"] in owners

    def ip(request: Request) -> str:
        return request.client.host if request.client else "?"

    def safe_next(n: str) -> str:
        """Only a same-site path made of URL-safe characters; anything else goes home."""
        return n if SAFE_NEXT.fullmatch(n or "") and not n.startswith("//") else "/"

    def same_origin(request: Request) -> bool:
        src = request.headers.get("origin") or request.headers.get("referer") or ""
        return urlparse(src).netloc == urlparse(base).netloc or (not secure and urlparse(src).netloc == "testserver")

    def page(request: Request, name: str, status: int = 200, **ctx) -> HTMLResponse:
        return tpl.TemplateResponse(request, name, {"me": me(request), "is_owner": is_owner(me(request)), **ctx},
                                    status_code=status)

    def load(r) -> dict:
        d = dict(r)
        for k in ("ingredients", "steps", "notes", "tags"):
            d[k] = json.loads(d[k])
        d["url"] = f"{base}/{d['slug']}"
        return d

    def get_recipe(slug: str, request: Request):
        r = db.one("SELECT r.*, u.name AS author FROM recipes r JOIN users u ON u.id=r.user_id WHERE r.slug=? AND r.deleted=0", slug)
        if not r:
            return None
        if r["hidden"] and not is_owner(me(request)):
            return None
        return load(r)

    def bad_request(msg: str = "That request didn't come from this site.") -> PlainTextResponse:
        return PlainTextResponse(msg, status_code=403)

    def to_login(request: Request) -> RedirectResponse:
        return RedirectResponse(f"/login?next={request.url.path}", status_code=303)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        resp: Response = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if request.url.path == "/api/docs":
            resp.headers["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' data: https://fastapi.tiangolo.com; "
                                                       "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                                                       "style-src 'self' https://cdn.jsdelivr.net; frame-ancestors 'none'")
        resp.headers.setdefault("Content-Security-Policy", "default-src 'self'; img-src 'self'; style-src 'self'; "
                                "script-src 'self' https://challenges.cloudflare.com; frame-src https://challenges.cloudflare.com; "
                                "form-action 'self' https://accounts.google.com; frame-ancestors 'none'; base-uri 'self'")
        return resp

    # ---- public pages
    @app.get("/healthz")
    def healthz():
        db.one("SELECT 1")
        return PlainTextResponse("ok")

    def search(q: str = "", tag: str = "", sort: str = "top", limit: int = 50, offset: int = 0) -> list[dict]:
        where, args = ["r.deleted=0", "r.hidden=0"], []
        for w in q.lower().split()[:6]:
            where.append("(lower(r.name) LIKE ? OR lower(r.description) LIKE ? OR lower(r.ingredients) LIKE ?)")
            args += [f"%{w}%"] * 3
        if tag in TAGS:
            where.append("r.tags LIKE ?")
            args.append(f'%"{tag}"%')
        order = "r.created DESC" if sort == "new" else "r.votes DESC, r.created DESC"
        rows = db.q(f"SELECT r.*, u.name AS author FROM recipes r JOIN users u ON u.id=r.user_id "
                    f"WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ? OFFSET ?", *args, limit, max(0, offset))
        return [load(r) for r in rows]

    def create_recipe(u, form: dict) -> tuple[str | None, list[str]]:
        r, errors = validate(form)
        if not errors and not (db.allow("post", str(u["id"]), 5, 86400) or is_owner(u)):
            errors = ["You can post up to 5 recipes a day. Try again tomorrow."]
        if errors:
            return None, errors
        base_slug, slug, n = slugify(r["name"]), None, 1
        while True:
            slug = base_slug if n == 1 else f"{base_slug}-{n}"
            if slug not in RESERVED and not db.one("SELECT 1 FROM recipes WHERE slug=?", slug):
                break
            n += 1
        now = time.time()
        db.run("INSERT INTO recipes (slug,user_id,name,description,servings,minutes,ingredients,steps,notes,tags,"
               "created,updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", slug, u["id"], r["name"], r["description"],
               r["servings"], r["minutes"], json.dumps(r["ingredients"]), json.dumps(r["steps"]),
               json.dumps(r["notes"]), json.dumps(r["tags"]), now, now)
        if not is_owner(u):
            notify(f"New recipe: {r['name']}", f"{u['name']} posted {base}/{slug}\n\nDelete it from that page if it doesn't belong.\n")
        ping([f"{base}/{slug}", f"{base}/"])
        return slug, []

    def set_vote(u, r: dict, on: bool) -> None:
        if r["user_id"] == u["id"]:
            return
        has = db.one("SELECT 1 FROM votes WHERE user_id=? AND recipe_id=?", u["id"], r["id"])
        if bool(has) == on or (on and not db.allow("vote", str(u["id"]), 200, 86400)):
            return
        # Counted from the votes themselves, so two clicks at the same moment cannot drift the total.
        db.tx([("INSERT OR IGNORE INTO votes VALUES (?,?,?)", u["id"], r["id"], time.time()) if on else
               ("DELETE FROM votes WHERE user_id=? AND recipe_id=?", u["id"], r["id"]),
               ("UPDATE recipes SET votes=(SELECT COUNT(*) FROM votes WHERE recipe_id=?) WHERE id=?", r["id"], r["id"])])

    def public(r: dict) -> dict:
        return {"slug": r["slug"], "url": r["url"], "name": r["name"], "description": r["description"],
                "author": r["author"] or "cosmoslab", "servings": r["servings"], "minutes": r["minutes"],
                "tags": r["tags"], "votes": r["votes"], "ingredients": r["ingredients"], "steps": r["steps"],
                "notes": r["notes"], "created": dt.datetime.fromtimestamp(r["created"], dt.UTC).isoformat(timespec="seconds")}

    def summary(r: dict) -> dict:
        d = public(r)
        for k in ("ingredients", "steps", "notes"):
            d.pop(k)
        return d

    def token_user(auth: str | None):
        if not auth or not auth.lower().startswith("bearer "):
            return None
        th = h(auth[7:].strip())
        row = db.one("SELECT u.* FROM api_tokens t JOIN users u ON u.id=t.user_id WHERE t.hash=?", th)
        if not row or row["banned"] or not row["name"]:
            return None
        db.run("UPDATE api_tokens SET last_used=? WHERE hash=?", time.time(), th)
        return row

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, sort: str = "top", q: str = "", tag: str = "", page_no: int = 1):
        sort = "new" if sort == "new" else "top"
        page_no = max(1, page_no)
        rows = search(q, tag, sort, 51, (page_no - 1) * 50)
        mine = set()
        u = me(request)
        if u:
            mine = {r["recipe_id"] for r in db.q("SELECT recipe_id FROM votes WHERE user_id=?", u["id"])}
        return page(request, "index.html", recipes=rows[:50], more=len(rows) > 50,
                    sort=sort, q=q, tag=tag if tag in TAGS else "", page_no=page_no, voted=mine)

    @app.get("/robots.txt", response_class=PlainTextResponse)
    def robots():
        return ("User-agent: *\nAllow: /\nDisallow: /login\nDisallow: /me\nDisallow: /new\nDisallow: /admin\n"
                "Disallow: /*/edit\nDisallow: /*?\n"
                f"Sitemap: {base}/sitemap.xml\n")

    @app.get("/privacy", response_class=HTMLResponse)
    def privacy(request: Request):
        return page(request, "privacy.html")

    @app.get("/sitemap.xml")
    def sitemap():
        rows = db.q("SELECT slug, updated FROM recipes WHERE deleted=0 AND hidden=0 ORDER BY created DESC LIMIT 45000")
        last = max((r["updated"] for r in rows), default=time.time())
        def iso(ts): return dt.datetime.fromtimestamp(ts, dt.UTC).date().isoformat()
        items = [f"<url><loc>{base}/</loc><lastmod>{iso(last)}</lastmod></url>"]
        items += [f"<url><loc>{base}/{r['slug']}</loc><lastmod>{iso(r['updated'])}</lastmod></url>" for r in rows]
        xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
               + "".join(items) + "</urlset>\n")
        return Response(xml, media_type="application/xml")

    if indexnow_key:
        @app.get(f"/{indexnow_key}.txt", response_class=PlainTextResponse)
        def indexnow_keyfile():
            return indexnow_key

    @app.get("/favicon.svg")
    def favicon():
        return Response((HERE / "static" / "favicon.svg").read_bytes(), media_type="image/svg+xml")

    # ---- sign in by emailed link
    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/"):
        return page(request, "login.html", next=safe_next(next))

    @app.post("/login", response_class=HTMLResponse)
    async def login_send(request: Request, email: str = Form(""), next: str = Form("/"), website: str = Form("")):
        if not same_origin(request):
            return bad_request()
        email = email.strip().lower()
        nxt = safe_next(next)
        if website or len(email) > 200 or not EMAIL.fullmatch(email):
            return page(request, "login.html", 400, next=nxt, error="Enter a valid email address.")
        if ts_secret:
            f = await request.form()
            if not await asyncio.to_thread(turnstile_ok, ts_secret, str(f.get("cf-turnstile-response", "")), ip(request)):
                return page(request, "login.html", 400, next=nxt, error="The robot check didn't pass. Try again.")
        # The visitor's address first: one over its own limit must not use up someone else's emails.
        if not db.allow("login-ip", ip(request), 10, 3600) or not db.allow("login-email", email, 3, 3600):
            return page(request, "login.html", 429, next=nxt,
                        error="Too many sign-in links were asked for. Use the newest email you have, or try again in an hour.")
        tok = secrets.token_urlsafe(32)
        db.run("INSERT INTO login_links VALUES (?,?,?,0)", h(tok), email, time.time() + LINK_MINUTES * 60)
        link = f"{base}/login/{tok}?next={urllib.parse.quote(nxt, safe='/')}"
        threading.Thread(target=mail.send, daemon=True, args=(
            mail_host, mail_port, sender, email, "Your sign-in link for cosmoslab recipes",
            (f"Open this link to sign in to cosmoslab recipes:\n\n{link}\n\n"
             f"It works once, for {LINK_MINUTES} minutes. If you didn't ask for it, ignore this email.\n"))).start()
        return page(request, "login.html", next=nxt, sent=email)

    @app.get("/login/{tok}", response_class=HTMLResponse)
    def login_confirm(request: Request, tok: str, next: str = "/"):
        # A button, not an automatic sign-in: mail scanners open links, and must not use them up.
        return page(request, "login_confirm.html", tok=tok, next=safe_next(next))

    @app.post("/login/{tok}")
    def login_finish(request: Request, tok: str, next: str = Form("/")):
        if not same_origin(request):
            return bad_request()
        r = None if tok.startswith("g:") else db.one("SELECT * FROM login_links WHERE hash=?", h(tok))
        if not r or r["used"] or r["expires"] < time.time() or not EMAIL.fullmatch(r["email"] or ""):
            return page(request, "login.html", 400, next="/", error="That link has expired or was already used. Ask for a new one.")
        db.run("UPDATE login_links SET used=1 WHERE hash=?", h(tok))
        return start_session(r["email"], next)

    def start_session(email: str, next: str) -> Response:
        uid = user_for(email)
        if db.one("SELECT banned FROM users WHERE id=?", uid)["banned"]:
            return PlainTextResponse("This account can't sign in.", status_code=403)
        s = secrets.token_urlsafe(32)
        db.run("INSERT INTO sessions VALUES (?,?,?)", h(s), uid, time.time() + SESSION_DAYS * 86400)
        has_name = db.one("SELECT name FROM users WHERE id=?", uid)["name"]
        nxt = safe_next(next)
        resp = RedirectResponse(nxt if has_name else f"/me?next={nxt}", status_code=303)
        resp.set_cookie("s", s, max_age=SESSION_DAYS * 86400, httponly=True, secure=secure, samesite="lax")
        return resp

    # ---- sign in with Google (OpenID Connect, code flow with PKCE; only the email is used)
    @app.get("/auth/google")
    def google_start(request: Request, next: str = "/"):
        if not (g_id and g_secret):
            return page(request, "404.html", 404)
        if not db.allow("google-ip", ip(request), 30, 3600):
            return PlainTextResponse("Too many sign-in attempts. Try again later.", status_code=429)
        state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        nxt = safe_next(next)
        db.run("INSERT INTO login_links VALUES (?,?,?,0)", h("g:" + state), json.dumps({"v": verifier, "next": nxt}),
               time.time() + 600)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        q = urllib.parse.urlencode({"client_id": g_id, "redirect_uri": f"{base}/auth/google/callback",
                                    "response_type": "code", "scope": "openid email", "state": state,
                                    "code_challenge": challenge, "code_challenge_method": "S256",
                                    "prompt": "select_account"})
        resp = RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{q}", status_code=303)
        resp.set_cookie("gs", state, max_age=600, httponly=True, secure=secure, samesite="lax")
        return resp

    @app.get("/auth/google/callback")
    def google_done(request: Request, state: str = "", code: str = "", error: str = ""):
        fail = page(request, "login.html", 400, next="/", error="Google sign-in didn't finish. Try again.")
        if error or not code or not state or request.cookies.get("gs") != state:
            return fail
        row = db.one("SELECT * FROM login_links WHERE hash=?", h("g:" + state))
        if not row or row["used"] or row["expires"] < time.time():
            return fail
        db.run("UPDATE login_links SET used=1 WHERE hash=?", h("g:" + state))
        st = json.loads(row["email"])
        body = urllib.parse.urlencode({"code": code, "client_id": g_id, "client_secret": g_secret,
                                       "redirect_uri": f"{base}/auth/google/callback",
                                       "grant_type": "authorization_code", "code_verifier": st["v"]}).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(google_token_url, data=body), timeout=15) as r:
                tok = json.load(r)
            # The ID token came straight from Google's token endpoint over TLS with our client secret,
            # so its claims are trusted without a signature check (OpenID Connect Core 3.1.3.7).
            payload = tok["id_token"].split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        except (OSError, KeyError, ValueError, IndexError) as ex:
            log.warning("google token exchange failed: %s", ex)
            return fail
        if (claims.get("aud") != g_id or claims.get("iss") not in ("https://accounts.google.com", "accounts.google.com")
                or not claims.get("email_verified") or claims.get("exp", 0) < time.time() or not claims.get("email")):
            return fail
        resp = start_session(claims["email"].strip().lower(), st["next"])
        resp.delete_cookie("gs")
        return resp

    @app.post("/logout")
    def logout(request: Request):
        if not same_origin(request):
            return bad_request()
        if tok := request.cookies.get("s"):
            db.run("DELETE FROM sessions WHERE hash=?", h(tok))
        resp = RedirectResponse("/", status_code=303)
        resp.delete_cookie("s")
        return resp

    @app.get("/me", response_class=HTMLResponse)
    def me_page(request: Request, next: str = "/"):
        u = me(request)
        if not u:
            return to_login(request)
        return me_render(request, u, next=next)

    def me_render(request: Request, u, status: int = 200, **ctx) -> HTMLResponse:
        mine = [load(r) for r in db.q("SELECT r.*, ? AS author FROM recipes r WHERE user_id=? AND deleted=0 "
                                      "ORDER BY created DESC", u["name"], u["id"])]
        tokens = db.q("SELECT label, created, last_used FROM api_tokens WHERE user_id=? ORDER BY created", u["id"])
        ctx.setdefault("next", "/")
        return page(request, "me.html", status, mine=mine, tokens=tokens, **ctx)

    @app.post("/me", response_class=HTMLResponse)
    def me_save(request: Request, name: str = Form(""), next: str = Form("/")):
        if not same_origin(request):
            return bad_request()
        u = me(request)
        if not u:
            return to_login(request)
        name = " ".join(name.split())
        err = None
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._'-]{1,29}", name):
            err = "Display name: 2 to 30 letters, numbers, spaces, dots, dashes."
        elif db.one("SELECT 1 FROM users WHERE name=? AND id<>?", name, u["id"]):
            err = "That name is taken."
        elif name.lower() in {"cosmoslab", "admin", "moderator"} and not is_owner(u):
            err = "That name is reserved."
        if err:
            return me_render(request, u, 400, next=next, error=err, name_value=name)
        db.run("UPDATE users SET name=? WHERE id=?", name, u["id"])
        nxt = safe_next(next)
        return RedirectResponse(nxt, status_code=303)

    # ---- posting and editing
    def need_name(request: Request):
        u = me(request)
        if not u:
            return None, to_login(request)
        if not u["name"]:
            return None, RedirectResponse(f"/me?next={request.url.path}", status_code=303)
        return u, None

    @app.get("/new", response_class=HTMLResponse)
    def new_form(request: Request):
        _, redirect = need_name(request)
        if redirect:
            return redirect
        return page(request, "edit.html", r={}, form={}, errors=[], action="/new")

    @app.post("/new", response_class=HTMLResponse)
    async def new_save(request: Request):
        if not same_origin(request):
            return bad_request()
        u, redirect = need_name(request)
        if redirect:
            return redirect
        f = await request.form()
        form = {k: f.get(k, "") for k in ("name", "description", "servings", "minutes", "ingredients", "steps", "notes")}
        form["tags"] = f.getlist("tags")
        slug, errors = create_recipe(u, form)
        if errors:
            return page(request, "edit.html", 400, r={}, form=form, errors=errors, action="/new")
        return RedirectResponse(f"/{slug}", status_code=303)

    @app.get("/{slug}/edit", response_class=HTMLResponse)
    def edit_form(request: Request, slug: str):
        u, redirect = need_name(request)
        if redirect:
            return redirect
        r = get_recipe(slug, request)
        if not r or (r["user_id"] != u["id"] and not is_owner(u)):
            return page(request, "404.html", 404)
        form = {"name": r["name"], "description": r["description"], "servings": r["servings"],
                "minutes": r["minutes"] or "", "ingredients": "\n".join(r["ingredients"]),
                "steps": "\n".join(r["steps"]), "notes": "\n".join(r["notes"]), "tags": r["tags"]}
        return page(request, "edit.html", r=r, form=form, errors=[], action=f"/{slug}/edit")

    @app.post("/{slug}/edit", response_class=HTMLResponse)
    async def edit_save(request: Request, slug: str):
        if not same_origin(request):
            return bad_request()
        u, redirect = need_name(request)
        if redirect:
            return redirect
        old = get_recipe(slug, request)
        if not old or (old["user_id"] != u["id"] and not is_owner(u)):
            return page(request, "404.html", 404)
        f = await request.form()
        form = {k: f.get(k, "") for k in ("name", "description", "servings", "minutes", "ingredients", "steps", "notes")}
        form["tags"] = f.getlist("tags")
        r, errors = validate(form)
        if errors:
            return page(request, "edit.html", 400, r=old, form=form, errors=errors, action=f"/{slug}/edit")
        db.run("UPDATE recipes SET name=?,description=?,servings=?,minutes=?,ingredients=?,steps=?,notes=?,tags=?,"
               "updated=? WHERE id=?", r["name"], r["description"], r["servings"], r["minutes"],
               json.dumps(r["ingredients"]), json.dumps(r["steps"]), json.dumps(r["notes"]), json.dumps(r["tags"]),
               time.time(), old["id"])
        return RedirectResponse(f"/{slug}", status_code=303)

    @app.post("/{slug}/delete")
    def delete(request: Request, slug: str):
        if not same_origin(request):
            return bad_request()
        u = me(request)
        r = get_recipe(slug, request)
        if not u or not r or (r["user_id"] != u["id"] and not is_owner(u)):
            return page(request, "404.html", 404)
        db.run("UPDATE recipes SET deleted=1 WHERE id=?", r["id"])
        return RedirectResponse("/me" if r["user_id"] == u["id"] else "/admin", status_code=303)

    # ---- votes and reports
    @app.post("/{slug}/vote")
    def vote(request: Request, slug: str):
        if not same_origin(request):
            return bad_request()
        u = me(request)
        if not u:
            return RedirectResponse(f"/login?next=/{slug}", status_code=303)
        r = get_recipe(slug, request)
        if not r:
            return page(request, "404.html", 404)
        voted = db.one("SELECT 1 FROM votes WHERE user_id=? AND recipe_id=?", u["id"], r["id"])
        set_vote(u, r, not voted)
        back = request.headers.get("referer", "")
        dest = urlparse(back)
        go = (dest.path or "/") + (f"?{dest.query}" if dest.query else "") if dest.netloc == urlparse(base).netloc else f"/{slug}"
        return RedirectResponse(go + f"#r-{slug}" if go.split("?")[0] == "/" else go, status_code=303)

    @app.post("/{slug}/report", response_class=HTMLResponse)
    def report(request: Request, slug: str, reason: str = Form("")):
        if not same_origin(request):
            return bad_request()
        u = me(request)
        if not u:
            return RedirectResponse(f"/login?next=/{slug}", status_code=303)
        r = get_recipe(slug, request)
        if not r or reason not in REASONS:
            return page(request, "404.html", 404)
        if not db.one("SELECT 1 FROM reports WHERE user_id=? AND recipe_id=?", u["id"], r["id"]):
            db.run("INSERT INTO reports VALUES (?,?,?,?)", u["id"], r["id"], reason, time.time())
            n = db.one("SELECT COUNT(*) AS n FROM reports WHERE recipe_id=?", r["id"])["n"]
            if n >= HIDE_AT_REPORTS and not r["hidden"]:
                db.run("UPDATE recipes SET hidden=1 WHERE id=?", r["id"])
            notify(f"Recipe reported ({REASONS[reason]}): {r['name']}",
                   f"{u['name']} reported {base}/{slug} ({n} report(s){', now hidden' if n >= HIDE_AT_REPORTS else ''}).\n"
                   f"Review: {base}/admin\n")
        return page(request, "recipe.html", r=r, voted=set(), reported=True, jsonld=jsonld(r))

    # ---- owner moderation
    @app.get("/admin", response_class=HTMLResponse)
    def admin(request: Request):
        u = me(request)
        if not is_owner(u):
            return page(request, "404.html", 404)
        rows = db.q("SELECT r.*, u.name AS author, COUNT(p.user_id) AS reports, GROUP_CONCAT(p.reason) AS why "
                    "FROM recipes r JOIN users u ON u.id=r.user_id LEFT JOIN reports p ON p.recipe_id=r.id "
                    "WHERE r.deleted=0 GROUP BY r.id HAVING reports>0 OR r.hidden=1 ORDER BY r.hidden DESC, reports DESC")
        recent = db.q("SELECT r.*, u.name AS author FROM recipes r JOIN users u ON u.id=r.user_id "
                      "WHERE r.deleted=0 ORDER BY r.created DESC LIMIT 30")
        return page(request, "admin.html", flagged=[dict(x) for x in rows], recent=[dict(x) for x in recent])

    @app.post("/admin/{slug}/{action}")
    def admin_act(request: Request, slug: str, action: str):
        if not same_origin(request) or not is_owner(me(request)):
            return bad_request()
        r = db.one("SELECT * FROM recipes WHERE slug=?", slug)
        if not r:
            return page(request, "404.html", 404)
        if action == "restore":
            db.tx([("UPDATE recipes SET hidden=0 WHERE id=?", r["id"]), ("DELETE FROM reports WHERE recipe_id=?", r["id"])])
        elif action == "hide":
            db.run("UPDATE recipes SET hidden=1 WHERE id=?", r["id"])
        elif action == "delete":
            db.run("UPDATE recipes SET deleted=1 WHERE id=?", r["id"])
        elif action == "ban":
            db.tx([("UPDATE users SET banned=1 WHERE id=?", r["user_id"]),
                   ("UPDATE recipes SET hidden=1 WHERE user_id=?", r["user_id"]),
                   ("DELETE FROM sessions WHERE user_id=?", r["user_id"])])
        return RedirectResponse("/admin", status_code=303)

    # ---- personal API tokens (made on /me, shown once)
    @app.post("/me/tokens", response_class=HTMLResponse)
    def token_new(request: Request, label: str = Form("")):
        if not same_origin(request):
            return bad_request()
        u = me(request)
        if not u or not u["name"]:
            return to_login(request)
        if db.one("SELECT COUNT(*) AS n FROM api_tokens WHERE user_id=?", u["id"])["n"] >= 5:
            return me_render(request, u, error="You can have up to 5 tokens. Revoke one first.")
        tok = "cr_" + secrets.token_urlsafe(32)
        db.run("INSERT INTO api_tokens VALUES (?,?,?,?,NULL)", h(tok), u["id"], " ".join(label.split())[:40] or "token", time.time())
        return me_render(request, u, new_token=tok)

    @app.post("/me/tokens/{n}/revoke")
    def token_revoke(request: Request, n: int):
        if not same_origin(request):
            return bad_request()
        u = me(request)
        if not u:
            return to_login(request)
        rows = db.q("SELECT hash FROM api_tokens WHERE user_id=? ORDER BY created", u["id"])
        if 0 <= n < len(rows):
            db.run("DELETE FROM api_tokens WHERE hash=?", rows[n]["hash"])
        return RedirectResponse("/me", status_code=303)

    # ---- public JSON API (reads open to all; writes need a personal token: Authorization: Bearer cr_...)
    api_err = lambda status, msg: JSONResponse({"error": msg}, status_code=status)

    def api_limit(request: Request) -> bool:
        return db.allow("api", ip(request), 600, 3600)

    @app.get("/api/recipes", tags=["recipes"], summary="Search or list recipes")
    def api_list(request: Request, q: str = "", tag: str = "", sort: str = "top", limit: int = 20, offset: int = 0):
        """Recipes ranked by votes (`sort=top`) or newest first (`sort=new`). `q` matches name, description and
        ingredients; `tag` is one of /api/tags. Returns summaries; fetch one recipe for ingredients and steps."""
        if not api_limit(request):
            return api_err(429, "Too many requests. Try again later.")
        rows = search(q, tag, "new" if sort == "new" else "top", max(1, min(limit, 100)), offset)
        return {"recipes": [summary(r) for r in rows], "count": len(rows)}

    @app.get("/api/recipes/{slug}", tags=["recipes"], summary="One recipe with ingredients and steps")
    def api_get(request: Request, slug: str):
        if not api_limit(request):
            return api_err(429, "Too many requests. Try again later.")
        r = get_recipe(slug, request)
        return public(r) if r else api_err(404, "No such recipe.")

    @app.get("/api/tags", tags=["recipes"], summary="The fixed list of tags")
    def api_tags():
        return {"tags": TAGS}

    @app.get("/api/format", tags=["recipes"], summary="The recipe format and its limits")
    def api_format():
        return {"fields": {"name": f"text, 3-{LIMITS['name']} chars", "description": f"one line, 10-{LIMITS['description']} chars",
                           "servings": "integer 1-24", "minutes": "integer 1-1440, optional",
                           "ingredients": f"list of 2-{MAX['ingredients']} lines, each <= {LIMITS['ingredient']} chars",
                           "steps": f"list of 1-{MAX['steps']} lines, each <= {LIMITS['step']} chars",
                           "notes": f"list of 0-{MAX['notes']} lines, each <= {LIMITS['note']} chars",
                           "tags": f"up to {MAX['tags']} of /api/tags"},
                "rules": ["No links or web addresses anywhere.", "No stories: ingredients and steps only.",
                          "Up to 5 new recipes per person per day."]}

    def form_from_json(d: dict) -> dict:
        def lines(v):
            return "\n".join(str(x) for x in v) if isinstance(v, list) else str(v or "")
        return {"name": str(d.get("name") or ""), "description": str(d.get("description") or ""),
                "servings": str(d.get("servings") or ""), "minutes": str(d.get("minutes") or ""),
                "ingredients": lines(d.get("ingredients")), "steps": lines(d.get("steps")),
                "notes": lines(d.get("notes")), "tags": [str(t) for t in (d.get("tags") or [])]}

    @app.post("/api/recipes", tags=["recipes"], summary="Add a recipe (needs a personal token)", status_code=201)
    async def api_add(request: Request):
        u = token_user(request.headers.get("authorization"))
        if not u:
            return api_err(401, f"Send Authorization: Bearer <token>. Make a token at {base}/me.")
        try:
            body = await request.json()
        except ValueError:
            return api_err(400, "Send a JSON body.")
        slug, errors = create_recipe(u, form_from_json(body if isinstance(body, dict) else {}))
        if errors:
            return JSONResponse({"error": "Recipe not accepted.", "problems": errors}, status_code=422)
        return JSONResponse(public(get_recipe(slug, request)), status_code=201)

    @app.post("/api/recipes/{slug}/vote", tags=["recipes"], summary="Upvote (or `{\"up\": false}` to take it back)")
    async def api_vote(request: Request, slug: str):
        u = token_user(request.headers.get("authorization"))
        if not u:
            return api_err(401, f"Send Authorization: Bearer <token>. Make a token at {base}/me.")
        r = get_recipe(slug, request)
        if not r:
            return api_err(404, "No such recipe.")
        try:
            up = bool((await request.json()).get("up", True))
        except (ValueError, AttributeError):
            up = True
        set_vote(u, r, up)
        return public(get_recipe(slug, request))

    # ---- MCP server (Streamable HTTP at /mcp): the same reads and writes for AI assistants
    mcp = MCPServer(name="cosmoslab-recipes", title="cosmoslab recipes", version="1.0.0", website_url=base,
                    instructions=("Community recipes, ranked by votes. Recipes are a fixed format: ingredients and steps, "
                                  "no stories or links. Search first, then get_recipe for the full recipe. Adding or "
                                  f"voting needs the user's personal token from {base}/me, sent as an Authorization: Bearer header."))

    # Hints that tell an assistant which tools only read and which change something people can see
    reads = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
    publishes = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)
    votes = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True)

    def mcp_user(ctx: Context):
        u = token_user((ctx.headers or {}).get("authorization"))
        if not u:
            raise ToolError(f"This needs the user's personal token from {base}/me, configured as an Authorization: Bearer header.")
        return u

    @mcp.tool(annotations=reads)
    def search_recipes(query: str = "", tag: str = "", sort: Literal["top", "new"] = "top", limit: int = 10) -> dict:
        """Search community recipes by name, description or ingredient. Top = most upvoted first; new = newest first.
        `tag` must be one of list_tags(). Returns summaries with a slug for get_recipe."""
        rows = search(query, tag, sort, max(1, min(limit, 50)))
        return {"recipes": [summary(r) for r in rows]}

    @mcp.tool(name="get_recipe", annotations=reads)
    def mcp_get_recipe(slug: str) -> dict:
        """The full recipe: ingredients, steps, notes, servings, minutes, votes and its web page."""
        r = db.one("SELECT r.*, u.name AS author FROM recipes r JOIN users u ON u.id=r.user_id "
                   "WHERE r.slug=? AND r.deleted=0 AND r.hidden=0", slug)
        if not r:
            raise ToolError("No such recipe. Use search_recipes to find a slug.")
        return public(load(r))

    @mcp.tool(annotations=reads)
    def list_tags() -> dict:
        """The fixed tags recipes can carry (up to 4 each)."""
        return {"tags": TAGS}

    @mcp.tool(annotations=publishes)
    def add_recipe(name: str, description: str, servings: int, ingredients: list[str], steps: list[str], ctx: Context,
                   minutes: int | None = None, notes: list[str] | None = None, tags: list[str] | None = None) -> dict:
        """Publish a recipe under the token owner's name. Tight format only: name (<=80), one-line description
        (<=160), servings 1-24, optional total minutes, 2-40 ingredient lines with amounts, 1-20 step lines,
        up to 3 short notes, up to 4 tags from list_tags(). No links, no stories. Needs the user's token."""
        u = mcp_user(ctx)
        slug, errors = create_recipe(u, form_from_json({"name": name, "description": description, "servings": servings,
                                                        "minutes": minutes, "ingredients": ingredients, "steps": steps,
                                                        "notes": notes or [], "tags": tags or []}))
        if errors:
            raise ToolError("Recipe not accepted: " + " ".join(errors))
        return {"published": True, "slug": slug, "url": f"{base}/{slug}"}

    @mcp.tool(annotations=votes)
    def upvote_recipe(slug: str, ctx: Context, up: bool = True) -> dict:
        """Upvote a recipe for the token owner (up=false takes the vote back). One vote per person."""
        u = mcp_user(ctx)
        r = db.one("SELECT r.*, u.name AS author FROM recipes r JOIN users u ON u.id=r.user_id "
                   "WHERE r.slug=? AND r.deleted=0 AND r.hidden=0", slug)
        if not r:
            raise ToolError("No such recipe.")
        set_vote(u, load(r), up)
        return {"slug": slug, "votes": db.one("SELECT votes FROM recipes WHERE slug=?", slug)["votes"]}

    hosts = [urlparse(base).netloc, "127.0.0.1:8972", "localhost:8972"]
    mcp_app = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True,
                                      transport_security=TransportSecuritySettings(
                                          enable_dns_rebinding_protection=True, allowed_hosts=hosts,
                                          allowed_origins=[base, "https://claude.ai", "https://chatgpt.com"]))
    for route in mcp_app.routes:
        app.router.routes.insert(0, route)
    app.state.mcp = mcp

    def api_schema():
        if not app.openapi_schema:
            from fastapi.openapi.utils import get_openapi
            sch = get_openapi(title=app.title, version=app.version, description=app.description, routes=app.routes)
            sch["paths"] = {k: v for k, v in sch["paths"].items() if k.startswith("/api/")}
            sch["servers"] = [{"url": base}]
            app.openapi_schema = sch
        return app.openapi_schema
    app.openapi = api_schema

    # ---- discovery: llms.txt, feed, OpenAPI docs
    @app.get("/llms.txt", response_class=PlainTextResponse)
    def llms():
        return (f"# cosmoslab recipes\n\n> Community recipes ranked by votes. Fixed format: ingredients and steps, no stories, no ads.\n\n"
                f"## Use it\n- [Top recipes]({base}/): most upvoted first\n- [New recipes]({base}/?sort=new)\n"
                f"- [JSON API]({base}/api/docs): GET {base}/api/recipes?q=&tag=&sort=top|new, GET {base}/api/recipes/<slug>\n"
                f"- [MCP server]({base}/mcp): Streamable HTTP; tools search_recipes, get_recipe, list_tags, add_recipe, upvote_recipe\n"
                f"- [Recipe format]({base}/api/format)\n- [Feed]({base}/feed.xml)\n\n"
                "## Writing\nAdding and voting need a personal token from /me (sign in by email link or Google), "
                "sent as `Authorization: Bearer cr_...`. Up to 5 new recipes per person per day.\n")

    @app.get("/feed.xml")
    def feed():
        from xml.sax.saxutils import escape
        rows = search("", "", "new", 30)
        items = "".join(f"<item><title>{escape(r['name'])}</title><link>{r['url']}</link><guid>{r['url']}</guid>"
                        f"<description>{escape(r['description'])}</description>"
                        f"<pubDate>{dt.datetime.fromtimestamp(r['created'], dt.UTC).strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate></item>"
                        for r in rows)
        xml = (f'<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel><title>cosmoslab recipes: new</title>'
               f"<link>{base}/</link><description>Newest community recipes</description>{items}</channel></rss>\n")
        return Response(xml, media_type="application/rss+xml")

    # ---- recipe page (last: it catches every other one-segment path)
    @app.get("/{slug}", response_class=HTMLResponse)
    def recipe_page(request: Request, slug: str):
        r = get_recipe(slug, request)
        if not r:
            return page(request, "404.html", 404)
        u = me(request)
        voted = {r["id"]} if u and db.one("SELECT 1 FROM votes WHERE user_id=? AND recipe_id=?", u["id"], r["id"]) else set()
        return page(request, "recipe.html", r=r, voted=voted, jsonld=jsonld(r))

    def jsonld(r: dict) -> str:
        d = {"@context": "https://schema.org", "@type": "Recipe", "name": r["name"], "description": r["description"],
             "author": {"@type": "Person", "name": r["author"] or "cosmoslab"},
             "datePublished": dt.datetime.fromtimestamp(r["created"], dt.UTC).date().isoformat(),
             "recipeYield": f"{r['servings']} servings", "recipeIngredient": r["ingredients"],
             "recipeInstructions": [{"@type": "HowToStep", "text": s, "url": f"{r['url']}#step-{i}"}
                                    for i, s in enumerate(r["steps"], 1)],
             "keywords": ", ".join(r["tags"]), "url": r["url"]}
        if r["minutes"]:
            d["totalTime"] = f"PT{r['minutes']}M"
        return json.dumps(d, ensure_ascii=False).replace("</", "<\\/")

    return app


app = create_app() if os.environ.get("RECIPES_NO_APP") != "1" else None
