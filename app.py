"""PayDay: invoices, accounts, reminders, sending, safety, settings. Polish 1 adds an in-app scheduler and a late-reminder guard."""
import base64
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from time import sleep
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo, available_timezones

import psycopg

from flask import Flask, abort, flash, g, redirect, render_template, request, send_file, send_from_directory, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename
from markupsafe import Markup

app = Flask(__name__)
app.config["DB"] = os.environ.get("PAYDAY_DB", os.path.join(app.root_path, "payday.db"))
# With DATABASE_URL (a Postgres address, e.g. from Neon) PayDay keeps its data there; otherwise in the SQLite file above.
DATABASE_URL = os.environ.get("DATABASE_URL", "")
POSTGRES = DATABASE_URL.startswith(("postgres://", "postgresql://"))
DB_ERRORS = (sqlite3.Error, psycopg.Error)
CLI_COMMANDS = {"send-reminders", "backup"}
IS_CLI = __name__ == "__main__" and (sys.argv[1:2] or [""])[0] in CLI_COMMANDS


def _secret_key():
    """Kept next to the database, so it survives restarts and sits in a folder the app can write (/data in Docker)."""
    path = app.config["DB"] + ".key"
    if not os.path.exists(path):
        tmp = f"{path}.{os.getpid()}"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(secrets.token_hex(32))
        try:
            os.link(tmp, path)  # atomic: if two workers start together, the first key wins and both read it
        except FileExistsError:
            pass
        finally:
            os.unlink(tmp)
    with open(path) as f:
        return f.read()


if os.environ.get("SECRET_KEY"):
    app.secret_key = os.environ["SECRET_KEY"]
elif POSTGRES and IS_CLI:
    app.secret_key = secrets.token_hex(32)  # a one-off command signs no cookies
elif POSTGRES:
    # Hosts like Render's free plan wipe their disk on every restart, so a key file would sign everyone out each time.
    raise RuntimeError("With DATABASE_URL set, also set SECRET_KEY to a long random value that never changes.")
else:
    app.secret_key = _secret_key()
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("PAYDAY_HTTPS") == "1"  # set when served over https
# How many proxies in front of PayDay add to X-Forwarded-For, so the sign-in limit sees each visitor's own address.
# Unset, the header is ignored, because on a directly reachable server anyone could forge it to dodge the limit.
# Except on Vercel: there it is 1 by default, as Vercel overwrites the header itself. PAYDAY_PROXIES always wins.
PROXIES = int(os.environ.get("PAYDAY_PROXIES") or (1 if os.environ.get("VERCEL") else 0))
if PROXIES:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=PROXIES, x_proto=0, x_host=0)
# An invoice PDF or photo, capped at 5 MB: a bigger blob fills Neon's small free storage and, after base64
# expansion (about +37%), sits close to Brevo's message limit. Vercel refuses requests over 4.5 MB before the
# app sees them, so there the limit stays smaller and leaves room for the rest of the form.
MAX_MB = 3 if os.environ.get("VERCEL") else 5
MAX_FILE = MAX_MB * 1024 * 1024
app.config["MAX_CONTENT_LENGTH"] = MAX_FILE + 1024 * 1024  # the file plus the rest of the form
log = logging.getLogger("payday.reminders")
log.setLevel(logging.INFO)
if not log.handlers:
    log.addHandler(logging.StreamHandler())


def scrub(text):
    """A log line may keep the operational fact but not a person's address: anything email-shaped is masked."""
    return re.sub(r"[\w.+-]+@[\w.-]+\.\w+", "***", str(text))


# --- database ---------------------------------------------------------------

class Row:
    """A result row that works like sqlite3.Row for both databases: row[0], row["name"], row.name and dict(row)."""
    __slots__ = ("_index", "_values")

    def __init__(self, index, values):
        self._index, self._values = index, values

    def __getitem__(self, key):
        return self._values[key if isinstance(key, int) else self._index[key]]

    def __getattr__(self, name):  # for templates: {{ row.name }}
        try:
            return self._values[self._index[name]]
        except KeyError:
            raise AttributeError(name) from None

    def keys(self):
        return list(self._index)

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)


def _pg_rows(cursor):
    index = {c.name: i for i, c in enumerate(cursor.description or ())}
    return lambda values: Row(index, values)


def pg_sql(sql):
    """PayDay's queries use SQLite's ? placeholders; Postgres wants %s, and a literal % must be doubled."""
    return sql.replace("%", "%%").replace("?", "%s")


class PostgresDB:
    """Just enough of sqlite3's connection API for PayDay's code to run unchanged on Postgres."""

    def __init__(self):
        # No prepared statements: they can fail through a pooled connection address such as Neon's.
        self.conn = psycopg.connect(DATABASE_URL, row_factory=_pg_rows, prepare_threshold=None, connect_timeout=15)

    def execute(self, sql, params=None):
        return self.conn.execute(sql) if params is None else self.conn.execute(pg_sql(sql), params)

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def close(self):
        self.conn.close()


def connect():
    if POSTGRES:
        return PostgresDB()
    # WAL lets readers carry on while a writer commits, and busy_timeout waits a moment instead of failing at once:
    # two gunicorn workers plus the scheduler can otherwise meet as "database is locked". SQLite-only, Postgres
    # has its own locking and does not take these.
    db = sqlite3.connect(app.config["DB"])
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=5000")
    db.execute("PRAGMA foreign_keys = ON")
    return db


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db:
        db.close()


def init_db():
    db = connect()
    try:
        if POSTGRES:
            # The web server and the reminder job can start at the same moment; only one creates the tables.
            db.execute("SELECT pg_advisory_xact_lock(7340251)")
            with open(os.path.join(app.root_path, "schema_pg.sql")) as f:
                db.execute(f.read())
            db.commit()
        else:
            cols = [r[1] for r in db.execute("PRAGMA table_info(login_codes)")]
            if cols and ("id" not in cols or "ip_hash" not in cols):
                db.execute("DROP TABLE IF EXISTS login_codes")  # short-lived codes; recreated below with the new columns
            with open(os.path.join(app.root_path, "schema.sql")) as f:
                db.executescript(f.read())
            for change in ("users ADD COLUMN payment_details TEXT NOT NULL DEFAULT ''",
                           "users ADD COLUMN followup_7 TEXT NOT NULL DEFAULT ''",
                           "users ADD COLUMN followup_14 TEXT NOT NULL DEFAULT ''",
                           "reminders ADD COLUMN followup INTEGER NOT NULL DEFAULT 0",
                           "reminders ADD COLUMN warned INTEGER NOT NULL DEFAULT 0"):
                try:  # databases made before the column
                    db.execute(f"ALTER TABLE {change}")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e):
                        raise
    finally:
        db.close()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def tz_of(user):
    try:
        return ZoneInfo(user["time_zone"] if user else "Asia/Kolkata")
    except Exception:
        return ZoneInfo("UTC")


def user_tz():
    return tz_of(g.get("user"))


def today():
    """Today's date in the signed-in user's time zone."""
    return datetime.now(user_tz()).date().isoformat()


# --- CSRF -------------------------------------------------------------------

@app.before_request
def check_csrf():
    if request.method == "POST":
        sent, kept = request.form.get("_csrf", ""), session.get("csrf", "")
        if not kept or not secrets.compare_digest(sent, kept):
            abort(400)


def csrf_field():
    token = session.setdefault("csrf", secrets.token_hex(16))
    return Markup('<input type="hidden" name="_csrf" value="%s">') % token


app.jinja_env.globals["csrf_field"] = csrf_field
app.jinja_env.globals["max_mb"] = MAX_MB


# The offline page is a static file, so it cannot carry a per-request nonce: allow its one style block by hash.
with open(os.path.join(app.static_folder, "offline.html"), encoding="utf-8") as _f:
    _style = re.search(r"<style>(.*?)</style>", _f.read(), re.S).group(1)
OFFLINE_STYLE = "'sha256-" + base64.b64encode(hashlib.sha256(_style.encode()).digest()).decode() + "'"


@app.before_request
def new_csp_nonce():
    g.csp_nonce = secrets.token_urlsafe(16)


@app.after_request
def security_headers(resp):
    # No other site may frame PayDay (click tricks); forms only post back here.
    # default-src and script-src make an injected script useless: only our nonce runs.
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{getattr(g, 'csp_nonce', secrets.token_urlsafe(16))}'; "
        f"style-src 'self' {OFFLINE_STYLE} https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data:; "
        "frame-ancestors 'none'; form-action 'self'; base-uri 'self'; object-src 'none'"
    )
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    # Signed-in pages must not come back from the browser cache after sign-out.
    if request.endpoint not in ("static", "manifest", "service_worker"):
        resp.headers["Cache-Control"] = "no-store"
    if os.environ.get("PAYDAY_HTTPS") == "1":
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    return resp


# --- installable app ----------------------------------------------------------
# Served from the site root: a service worker only controls pages at or below its own address.

def static_file(filename, **kw):
    """Vercel dates every deployed file the same, so Flask's date-and-size ETag calls a same-size edit unchanged
    and browsers keep the old copy. Tag by content instead."""
    resp = send_from_directory(app.static_folder, filename, conditional=False, etag=False, **kw)
    resp.direct_passthrough = False
    resp.add_etag()
    return resp.make_conditional(request)


app.view_functions["static"] = static_file


@app.get("/manifest.webmanifest")
def manifest():
    return static_file("manifest.webmanifest", mimetype="application/manifest+json", max_age=3600)


@app.get("/sw.js")
def service_worker():
    resp = static_file("sw.js", mimetype="text/javascript")
    resp.headers["Cache-Control"] = "no-cache"  # browsers check for a new version on every visit
    return resp


@app.get("/health")
def health():
    """For an uptime checker: 200 when the app answers and the database is readable."""
    try:
        get_db().execute("SELECT 1 FROM users LIMIT 1").fetchall()
    except DB_ERRORS:
        return {"ok": False}, 503
    return {"ok": True}


TASK_BATCH = 10  # a mail call may take 20 s, and a host such as Vercel stops a request after 300 s


@app.get("/tasks/send-reminders")
def send_reminders_task():
    """For a timer on hosts where no background thread survives (Vercel). Off unless CRON_SECRET is set."""
    secret = os.environ.get("CRON_SECRET")
    if not secret:
        abort(404)
    if not secrets.compare_digest(request.headers.get("Authorization", "").encode(), f"Bearer {secret}".encode()):
        abort(401)
    sent, failed = send_due_reminders(limit=TASK_BATCH)
    send_heads_ups(limit=TASK_BATCH - sent - failed)  # whatever is left of this run's mail calls
    return {"sent": sent, "failed": failed}


# --- accounts ---------------------------------------------------------------

PUBLIC = {"login", "login_code", "signup", "oauth_start", "oauth_callback", "static", "health", "manifest", "service_worker", "send_reminders_task"}
CODE_TTL, CODE_TRIES, CODE_REQUESTS_PER_HOUR = timedelta(minutes=10), 5, 5
OPEN_SIGNUP_CODES_PER_HOUR = 60  # all emails together; keeps one stranger from using up the free email quota
# One connection asking for codes for many known addresses could burn the daily email quota in minutes, so the
# sign-in form also counts attempts per IP address. The per-email limit alone only slows a single mailbox down.
LOGIN_IP_PER_HOUR = 10


def signup_emails():
    """PAYDAY_SIGNUP_EMAILS: who may create an account (comma-separated). Unset: only the very first account."""
    raw = os.environ.get("PAYDAY_SIGNUP_EMAILS")
    return None if raw is None else {e.strip().lower() for e in raw.split(",") if e.strip()}


def signup_open():
    """PAYDAY_SIGNUP_OPEN=1: anyone who proves an email may create an account. Off unless set; beats the invite list."""
    return os.environ.get("PAYDAY_SIGNUP_OPEN") == "1"


def session_fingerprint(token):
    """What the cookie remembers of the account's session token. Replacing the token signs out every session."""
    return hashlib.sha256(token.encode()).hexdigest()[:16]


@app.before_request
def load_user():
    g.user = None
    uid = session.get("uid")
    if uid:
        g.user = get_db().execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        # users.password_hash holds a random session token now that PayDay has no passwords (older rows still hold
        # an old password hash, which works the same way). The cookie carries its fingerprint.
        if not g.user or session.get("pw") != session_fingerprint(g.user["password_hash"]):
            g.user = None
            session.pop("uid", None)
    if g.user is None and request.endpoint not in PUBLIC:
        # Secure by default: every route needs a signed-in user unless listed in PUBLIC.
        if request.endpoint is None:
            return None  # 404s fall through
        target = request.full_path.rstrip("?") if request.method == "GET" else None
        return redirect(url_for("login", next=target))


def safe_next(target):
    """Only follow redirects to a path on this site."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return url_for("invoices")


def sign_in(user_id):
    target = session.get("next")
    session.clear()  # new session on every sign-in, with a fresh CSRF token
    session["uid"] = user_id
    # The Mac app (mac/PayDay.swift) forgets a session cookie when it quits, so it alone gets a dated one (31 days).
    session.permanent = "PayDayApp" in request.headers.get("User-Agent", "")
    session["pw"] = session_fingerprint(get_db().execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()[0])
    return redirect(safe_next(target))


CLOSED = "Sign-up is by invitation. Ask the person who runs this PayDay to add your email."


def public_deployment():
    """True when this instance is clearly reachable by strangers, so first-visitor bootstrap must be off."""
    return bool(os.environ.get("PAYDAY_BASE_URL") or os.environ.get("PAYDAY_HTTPS") == "1")


def may_sign_in(db, email):
    """True for an existing account, or for an email allowed to create one."""
    if db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
        return True
    if signup_open():
        return True
    invited = signup_emails()
    if invited is not None:
        return email in invited
    # Empty instance, no invite list: fine on a laptop, not on a public host,
    # where whoever signs in first would own the instance.
    return not public_deployment() and db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0


def find_or_create_user(db, email, name=""):
    """The account for a proven email, created on first sign-in if allowed. Returns its id, or None if closed."""
    row = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
    if row:
        return row["id"]
    invited = signup_emails()
    if not signup_open() and invited is not None and email not in invited:
        return None
    if POSTGRES:
        db.execute("LOCK TABLE users IN EXCLUSIVE MODE")  # SQLite's single writer gives this for free
    user_id = db.execute("INSERT INTO users (email, password_hash, name, created_at) VALUES (?,?,?,?) RETURNING id",
                         (email, secrets.token_hex(32), name[:100], now())).fetchone()[0]
    # No invite list: only the first account. Counted after the insert, inside the write lock, so two people
    # signing up at once cannot both become "first".
    if invited is None and not signup_open() and db.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 1:
        db.rollback()
        return None
    db.commit()
    return user_id


@app.route("/signup")
def signup():
    return redirect(url_for("login"))  # sign-up and sign-in are one step now


# --- sign-in with Google, Microsoft or Yahoo (OAuth 2 + OpenID Connect) ------
# Each provider is on only when <NAME>_CLIENT_ID and <NAME>_CLIENT_SECRET are set. Callback URL to register with
# each provider: PAYDAY_BASE_URL + /auth/<name>/callback, e.g. https://payday.example.org/auth/google/callback.

PROVIDERS = {
    "google": {"label": "Google", "scope": "openid email profile",
               "auth": "https://accounts.google.com/o/oauth2/v2/auth",
               "token": "https://oauth2.googleapis.com/token",
               "userinfo": "https://openidconnect.googleapis.com/v1/userinfo"},
    # "consumers" = personal Outlook/Hotmail/Live accounts only. Work and school accounts can claim any email
    # address without proving it, so they sign in with an emailed code instead.
    "microsoft": {"label": "Microsoft", "scope": "openid email profile",
                  "auth": "https://login.microsoftonline.com/consumers/oauth2/v2.0/authorize",
                  "token": "https://login.microsoftonline.com/consumers/oauth2/v2.0/token",
                  "userinfo": "https://graph.microsoft.com/oidc/userinfo"},
    "yahoo": {"label": "Yahoo", "scope": "openid email profile",
              "auth": "https://api.login.yahoo.com/oauth2/request_auth",
              "token": "https://api.login.yahoo.com/oauth2/get_token",
              "userinfo": "https://api.login.yahoo.com/openid/v1/userinfo"},
}


class OAuthError(Exception):
    pass


def base_url():
    """The public address, for callback URLs. Never taken from the request in production: a forged Host header
    would send sign-in codes elsewhere. The dev server may fall back to the request."""
    url = os.environ.get("PAYDAY_BASE_URL", "").rstrip("/")
    return url or (request.host_url.rstrip("/") if app.debug else "")


def provider_on(name):
    up = name.upper()
    return bool(os.environ.get(f"{up}_CLIENT_ID") and os.environ.get(f"{up}_CLIENT_SECRET") and base_url())


def callback_url(name):
    return f"{base_url()}/auth/{name}/callback"


def oauth_userinfo(name, code, verifier):
    """Swap the one-time code for an access token, then ask the provider who signed in. Both calls go straight to
    the provider over https, so the answer can be trusted without checking token signatures."""
    p, up = PROVIDERS[name], name.upper()
    form = urllib.parse.urlencode({
        "grant_type": "authorization_code", "code": code, "redirect_uri": callback_url(name),
        "client_id": os.environ[f"{up}_CLIENT_ID"], "client_secret": os.environ[f"{up}_CLIENT_SECRET"],
        "code_verifier": verifier}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(p["token"], data=form, headers={"Accept": "application/json"}), timeout=15) as r:
            token = json.load(r)["access_token"]
        req = urllib.request.Request(p["userinfo"], headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except (OSError, ValueError, KeyError) as e:
        raise OAuthError(f"{type(e).__name__}: {e}") from e


@app.get("/auth/<name>")
def oauth_start(name):
    if name not in PROVIDERS or not provider_on(name):
        abort(404)
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    session["oauth"] = {"name": name, "state": state, "verifier": verifier}
    if request.args.get("next"):
        session["next"] = request.args["next"]
    params = {"client_id": os.environ[f"{name.upper()}_CLIENT_ID"], "response_type": "code",
              "redirect_uri": callback_url(name), "scope": PROVIDERS[name]["scope"], "state": state,
              "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "select_account"}
    return redirect(f"{PROVIDERS[name]['auth']}?{urllib.parse.urlencode(params)}")


@app.get("/auth/<name>/callback")
def oauth_callback(name):
    started = session.pop("oauth", None)  # used once, whatever happens next
    label = PROVIDERS.get(name, {}).get("label", "that provider")
    if (name not in PROVIDERS or not started or started["name"] != name
            or not secrets.compare_digest(request.args.get("state", ""), started["state"])):
        flash("That sign-in link was not valid. Please try again.")
        return redirect(url_for("login"))
    if not request.args.get("code"):
        flash(f"Signing in with {label} was cancelled.")
        return redirect(url_for("login"))
    try:
        info = oauth_userinfo(name, request.args["code"], started["verifier"])
    except OAuthError as e:
        log.warning("sign-in with %s failed: %s", name, scrub(e))
        flash(f"Could not sign in with {label}. Please try again.")
        return redirect(url_for("login"))
    email = str(info.get("email") or "").strip().lower()
    verified = info.get("email_verified") in (True, "true", "True") or name == "microsoft"  # see PROVIDERS note
    if not EMAIL.match(email) or not verified:
        flash(f"{label} did not confirm an email address for that account. Use the emailed code instead.")
        return redirect(url_for("login"))
    user_id = find_or_create_user(get_db(), email, str(info.get("name") or ""))
    if user_id is None:
        flash(CLOSED)
        return redirect(url_for("login"))
    return sign_in(user_id)


# --- sign-in with a code sent by email ----------------------------------------

def code_hash(email, code):
    return hmac.new(app.secret_key.encode(), f"{email}:{code}".encode(), hashlib.sha256).hexdigest()


def dev_codes():
    """Opt-in for local work without email: PAYDAY_DEV_CODES=1 on the dev server shows the code on the page instead of
    emailing it. Never on a real server, which runs without the debug server."""
    return app.debug and os.environ.get("PAYDAY_DEV_CODES") == "1"


def send_code(email, code):
    msg = EmailMessage()
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=sender_domain())
    msg["To"] = email  # always the person signing in, whatever the sending mode
    msg["Subject"] = f"Your PayDay sign-in code: {code}"
    msg.set_content(f"Your PayDay sign-in code is {code}.\n\nIt works once, for the next 10 minutes. "
                    "If you did not ask for it, you can ignore this email.\n")
    smtp_send(msg)


@app.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("invoices"))
    if request.args.get("next"):
        session["next"] = request.args["next"]
    error, email = None, ""
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        db = get_db()
        hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
        # Keyed hash, so the database never holds an address. "ip" is no email, so it cannot collide with a code's hash.
        ip_hash = code_hash("ip", request.remote_addr or "unknown")
        if db.execute("SELECT COUNT(*) FROM login_codes WHERE ip_hash=? AND created_at > ?",
                      (ip_hash, hour_ago)).fetchone()[0] >= LOGIN_IP_PER_HOUR:
            # Always on, whatever PAYDAY_SIGNUP_OPEN says: the limit is on the connection, not on one mailbox.
            error = (f"Too many sign-in codes asked for from this connection: {LOGIN_IP_PER_HOUR} an hour is the "
                     "limit. Wait an hour, then try again.")
        elif not EMAIL.match(email):
            error = "Enter an email address, like name@example.com."
        elif db.execute("SELECT COUNT(*) FROM login_codes WHERE email=? AND created_at > ?",
                        (email, hour_ago)).fetchone()[0] >= CODE_REQUESTS_PER_HOUR:
            error = "Too many codes asked for this email. Wait an hour, then try again."
        elif signup_open() and db.execute("SELECT COUNT(*) FROM login_codes WHERE code_hash IS NOT NULL AND created_at > ?",
                                          (hour_ago,)).fetchone()[0] >= OPEN_SIGNUP_CODES_PER_HOUR:
            error = "PayDay is very busy right now. Try again in a few minutes."
        else:
            db.execute("DELETE FROM login_codes WHERE created_at <= ?", (hour_ago,))  # keeps the table small
            # A request is recorded for every email, so the limit and the next page look the same whether or not
            # the email has an account. Only a person allowed in actually gets a code.
            code = f"{secrets.randbelow(10**6):06d}" if may_sign_in(db, email) else None
            expires = (datetime.now(timezone.utc) + CODE_TTL).isoformat(timespec="seconds")
            db.execute("INSERT INTO login_codes (email, code_hash, created_at, expires_at, ip_hash) VALUES (?,?,?,?,?)",
                       (email, code and code_hash(email, code), now(), expires, ip_hash))
            db.commit()
            if code and not dev_codes():
                try:
                    send_code(email, code)
                except SendError as e:
                    log.error("sign-in code not sent: %s", scrub(e))
                    error = "PayDay could not send the email. Try again in a few minutes."
            if not error:
                session["code_email"] = email
                if code and dev_codes():
                    session["dev_code"] = code
                return redirect(url_for("login_code"))
    providers = [(n, p["label"]) for n, p in PROVIDERS.items() if provider_on(n)]
    return render_template("login.html", email=email, error=error, providers=providers), 400 if error else 200


@app.route("/login/code", methods=["GET", "POST"])
def login_code():
    email = session.get("code_email")
    if not email:
        return redirect(url_for("login"))
    error = None
    if request.method == "POST":
        typed = re.sub(r"\D", "", request.form.get("code", ""))
        db = get_db()
        row = db.execute("SELECT * FROM login_codes WHERE email=? ORDER BY id DESC LIMIT 1", (email,)).fetchone()
        live = (row and row["code_hash"] and not row["used"] and row["attempts"] < CODE_TRIES
                and row["expires_at"] > now())
        if live and hmac.compare_digest(row["code_hash"], code_hash(email, typed)):
            db.execute("UPDATE login_codes SET used=1 WHERE id=?", (row["id"],))
            db.commit()
            user_id = find_or_create_user(db, email)
            if user_id is None:
                error = CLOSED
            else:
                return sign_in(user_id)
        else:
            if live:
                db.execute("UPDATE login_codes SET attempts=attempts+1 WHERE id=?", (row["id"],))
                db.commit()
            left = CODE_TRIES - row["attempts"] - 1 if live else 0
            error = (f"That code is not right. {left} tries left." if left > 0
                     else "That code no longer works. Ask for a new one.")
    return render_template("login_code.html", email=email, error=error,
                           dev_code=session.get("dev_code") if dev_codes() else None), 400 if error else 200


@app.post("/logout")
def logout():
    session.clear()
    flash("Signed out.")
    return redirect(url_for("login"))


# --- formatting -------------------------------------------------------------

@app.template_filter("money")
def money(minor):
    return f"{Decimal(minor) / 100:,.2f}"


@app.template_filter("filesize")
def filesize(n):
    return f"{n / 1024 / 1024:.1f} MB" if n >= 1024 * 1024 else f"{max(1, round(n / 1024))} KB"


@app.template_filter("d")
def fmt_date(iso, fmt="%d %b %Y"):
    return date.fromisoformat(iso).strftime(fmt)


# --- validation (F6) --------------------------------------------------------

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_AMOUNT = 10**13 - 1  # in minor units: 99,999,999,999.99, far inside SQLite's integer range
FIELDS = ("client_name", "client_email", "amount", "currency", "description", "due_date")


# Only these, recognised by their first bytes, never by name or by what the browser claims. SVG and HTML are refused:
# served from PayDay's own address they could run scripts.
FILE_TYPES = ((b"%PDF-", "application/pdf", ".pdf"), (b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
              (b"\xff\xd8\xff", "image/jpeg", ".jpg"))


def parse_file(upload):
    """(file dict or None, error or None) for the invoice form's file field. No file chosen is not an error."""
    if not upload or not upload.filename:
        return None, None
    data = upload.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        return None, f"That file is bigger than {MAX_MB} MB."
    for magic, mime, ext in FILE_TYPES:
        if data.startswith(magic):
            name = re.split(r"[\\/]", upload.filename)[-1]  # last part only, whatever the sender's path style
            base = os.path.splitext(secure_filename(name))[0][:80] or "invoice"
            return {"filename": base + ext, "mime": mime, "data": data}, None
    return None, "Attach a PDF, PNG or JPG file."


def parse_invoice(form):
    """Return (clean values, {field: error message})."""
    v = {k: form.get(k, "").strip() for k in FIELDS}
    errors = {}
    if not v["client_name"]:
        errors["client_name"] = "Enter the client's name."
    if not EMAIL.match(v["client_email"]):
        errors["client_email"] = "Enter an email address, like name@example.com."
    try:
        minor = int((Decimal(v["amount"]) * 100).to_integral_value())
    except (ArithmeticError, ValueError):  # covers bad text, NaN, Infinity and decimal overflow
        minor = 0
    if minor <= 0:
        errors["amount"] = "Enter an amount greater than zero, like 12500 or 12500.50."
    elif minor > MAX_AMOUNT:
        errors["amount"] = "That amount is too large. The most PayDay accepts is 99,999,999,999.99."
    else:
        v["amount"] = minor
    v["currency"] = (v["currency"] or "INR").upper()
    if not re.fullmatch(r"[A-Z]{3}", v["currency"]):
        errors["currency"] = "Use a three-letter currency code, like INR."
    try:
        date.fromisoformat(v["due_date"])
    except ValueError:
        errors["due_date"] = "Choose a due date."
    return v, errors


# --- reminders (Phase 3) ----------------------------------------------------

REMINDER_DAYS = {"before_due": -3, "after_due": 1}  # days relative to the due date
REMINDER_HOUR = 10  # 10:00 in the freelancer's time zone
FOLLOWUP_DAYS = (7, 14)  # later reminders, in days after the due date, while the invoice stays unpaid
FOLLOWUP_GAP = 6  # days: never closer than this to the reminder before, however old the invoice already was


def followup_time(due_date, days, tz, last_sent):
    """10:00 on the follow-up's day, but at least FOLLOWUP_GAP days after the reminder before it went out."""
    earliest = datetime.fromisoformat(last_sent).astimezone(tz).date() + timedelta(days=FOLLOWUP_GAP)
    day = max(date.fromisoformat(due_date) + timedelta(days=days), earliest)
    return datetime.combine(day, time(REMINDER_HOUR), tzinfo=tz).astimezone(timezone.utc).isoformat(timespec="seconds")


def schedule_for(due_date, kind, tz):
    """UTC timestamp for a reminder, or None if that moment has already passed (before-due only)."""
    day = date.fromisoformat(due_date) + timedelta(days=REMINDER_DAYS[kind])
    when = datetime.combine(day, time(REMINDER_HOUR), tzinfo=tz).astimezone(timezone.utc)
    if kind == "before_due" and when <= datetime.now(timezone.utc):
        return None  # never send a "before due" reminder after the fact
    return when.isoformat(timespec="seconds")


def sync_reminders(db, invoice_id, due_date, tz):
    """Make the reminder rows match the invoice's due date. Sent reminders are never touched, and a reminder that
    failed for good stays failed: only the user's own "Send reminder now" retries it."""
    ts = now()
    for kind in REMINDER_DAYS:
        want = schedule_for(due_date, kind, tz)
        row = db.execute("SELECT * FROM reminders WHERE invoice_id=? AND type=?", (invoice_id, kind)).fetchone()
        if row and (row["status"] == "sent" or row["last_error"] == IN_FLIGHT):
            continue  # sent, or may have been sent: never put it back in the queue
        if row and row["status"] == "failed":
            continue  # gave up after MAX_ATTEMPTS: only an explicit "Send reminder now" retries it, never a reschedule
        followup = 0
        if row and row["followup"] and date.fromisoformat(due_date) < datetime.fromisoformat(row["sent_at"]).astimezone(tz).date():
            followup = row["followup"]  # still chasing. A due date moved past the last reminder starts over instead.
            want = followup_time(due_date, followup, tz, row["sent_at"])
        if row is None:
            if want:
                db.execute("INSERT INTO reminders (invoice_id, type, scheduled_for, created_at) VALUES (?,?,?,?)",
                           (invoice_id, kind, want, ts))
                log.info("reminder created: invoice=%s type=%s scheduled_for=%s", invoice_id, kind, want)
        elif want:
            if row["status"] != "pending" or row["scheduled_for"] != want or row["followup"] != followup:
                db.execute("UPDATE reminders SET scheduled_for=?, followup=?, status='pending', attempts=0, last_error=NULL, "
                           "warned=0 WHERE id=?", (want, followup, row["id"]))
                log.info("reminder rescheduled: invoice=%s type=%s scheduled_for=%s", invoice_id, kind, want)
        elif row["status"] == "pending":
            db.execute("UPDATE reminders SET status='cancelled' WHERE id=?", (row["id"],))
            log.info("reminder cancelled (time passed): invoice=%s type=%s", invoice_id, kind)


def cancel_reminders(db, invoice_id):
    """Stop all pending reminders, used when an invoice is paid or archived. A reminder already claimed by a
    sending run is in-flight, not pending: send_due_reminders re-reads the invoice and cancels it there."""
    n = db.execute("UPDATE reminders SET status='cancelled' WHERE invoice_id=? AND status='pending'", (invoice_id,)).rowcount
    if n:
        log.info("reminders cancelled: invoice=%s count=%s", invoice_id, n)


@app.template_filter("local")
def fmt_local(iso, fmt="%d %b %Y, %H:%M"):
    return datetime.fromisoformat(iso).astimezone(user_tz()).strftime(fmt)


# --- sending (Phase 4) ------------------------------------------------------
# Configured by environment variables: SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASSWORD,
# SMTP_FROM (defaults to SMTP_USER), SMTP_SECURITY ("starttls" default, "ssl", or "none").
# Until the product is trusted, every message goes to the account owner's own address,
# never to the client. The intended client address is shown inside the message.

class SendError(Exception):
    pass


def money_text(minor):
    return f"{Decimal(minor) / 100:,.2f}"


TEMPLATE_KINDS = ("before_due", "after_due")
FOLLOWUP_KINDS = tuple(f"followup_{d}" for d in FOLLOWUP_DAYS)
ALL_KINDS = TEMPLATE_KINDS + FOLLOWUP_KINDS
VARIABLES = ("client_name", "amount", "currency", "due_date")
DEFAULT_TEMPLATES = {
    "before_due": ("Hi {client_name},\n\nA friendly reminder that my invoice of {currency} {amount} is due on "
                   "{due_date}.\n\nIf it is already on its way, thank you, and please ignore this note."),
    "after_due": ("Hi {client_name},\n\nMy invoice of {currency} {amount} was due on {due_date} and I have not yet "
                  "seen the payment.\n\nCould you let me know when to expect it? If you have already paid, thank "
                  "you, and please ignore this note."),
    "followup_7": ("Hi {client_name},\n\nI am following up on my invoice of {currency} {amount}, which was due on "
                   "{due_date} and is still unpaid.\n\nPlease send the payment this week, or reply with the date I can "
                   "expect it. If you have already paid, thank you, and please ignore this note."),
    "followup_14": ("Hi {client_name},\n\nThis is my final reminder about my invoice of {currency} {amount}, which was "
                    "due on {due_date} and is now well overdue.\n\nPlease pay within 3 days, or reply today so we can "
                    "agree on a date. If you have already paid, please send me the transaction details."),
}


def fill(body, client_name, amount, currency, due_date):
    """Swap the four {variables} in one pass, so a client named "{amount}" cannot inject text."""
    vals = {"client_name": client_name, "amount": amount, "currency": currency, "due_date": due_date}
    return re.sub(r"\{(\w+)\}", lambda m: vals.get(m.group(1), m.group(0)), body)


def template_body(db, user_id, kind):
    if kind in FOLLOWUP_KINDS:  # on the user's row: the templates table only allows the first two kinds
        row = db.execute(f"SELECT {kind} AS body FROM users WHERE id=?", (user_id,)).fetchone()
    else:
        row = db.execute("SELECT body FROM templates WHERE user_id=? AND type=?", (user_id, kind)).fetchone()
    return (row["body"] if row else "") or DEFAULT_TEMPLATES[kind]


def template_kind(reminder_type, inv, user):
    """Which text a reminder uses. A manual reminder uses whichever fits the invoice right now."""
    if reminder_type != "manual":
        return reminder_type
    today_local = datetime.now(tz_of(user)).date().isoformat()
    return "before_due" if inv["due_date"] >= today_local else "after_due"


def live_mode():
    """Off by default: every email then goes to the account owner only. PAYDAY_SEND_TO_CLIENTS=1 sends to clients."""
    return os.environ.get("PAYDAY_SEND_TO_CLIENTS") == "1"


def sender_domain():
    """Domain of the sending address, for the Message-ID. Mail systems expect it to match the sender's own domain."""
    sender = parseaddr(os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER") or "")[1]
    return sender.rpartition("@")[2] if "@" in sender else "payday.local"  # never None: that would do a slow hostname lookup


OPT_OUT = "If you would rather not get these reminders, reply to this email and let me know."


def with_payment_details(text, details):
    return f"{text}\n\nHow to pay:\n{details}" if details else text


def build_message(user, inv, kind, body=None, attachment=None):
    due = date.fromisoformat(inv["due_date"]).strftime("%d %b %Y")
    amount = money_text(inv["amount"])
    subject = (f"Reminder: invoice of {inv['currency']} {amount} is due on {due}" if kind == "before_due"
               else f"Invoice of {inv['currency']} {amount} was due on {due}")
    subject = {"followup_7": "Following up: ", "followup_14": "Final reminder: "}.get(kind, "") + subject
    text = with_payment_details(fill(body or DEFAULT_TEMPLATES[kind], inv["client_name"], amount, inv["currency"], due),
                                user["payment_details"])
    sign = user["name"] or user["email"]
    msg = EmailMessage()
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=sender_domain())
    if live_mode():
        msg["To"] = inv["client_email"]
        msg["Reply-To"] = user["email"]  # the client's reply goes to the freelancer, not to the sending account
        msg["Subject"] = subject
        msg.set_content(f"{text}\n\nThanks,\n{sign}\n\n--\n{OPT_OUT}\n")
    else:
        msg["To"] = user["email"]  # own address only
        msg["Subject"] = f"[PayDay test] {subject}"
        msg.set_content(f"PayDay test copy. This would be sent to {inv['client_name']} <{inv['client_email']}>. "
                        f"It was sent to you only.\n\n----\n\n{text}\n\nThanks,\n{sign}\n\n--\n{OPT_OUT}\n")
    if attachment:
        maintype, subtype = attachment["mime"].split("/")
        msg.add_attachment(attachment["data"], maintype=maintype, subtype=subtype, filename=attachment["filename"])
    return msg


def brevo_send(msg, sender):
    """Send through Brevo's web API instead of SMTP: plain https, which works on hosts that block email ports.
    Brevo sets its own Message-ID; it accepts no standard headers."""
    name, address = parseaddr(sender)
    text = msg.get_body(("plain",)).get_content()
    payload = {"sender": {"email": address, **({"name": name} if name else {})}, "to": [{"email": msg["To"]}],
               "subject": msg["Subject"], "textContent": text,
               "htmlContent": f'<div style="white-space:pre-wrap">{html.escape(text)}</div>'}
    if msg["Reply-To"]:
        payload["replyTo"] = {"email": msg["Reply-To"]}
    files = [{"content": base64.b64encode(part.get_content()).decode(), "name": part.get_filename()}
             for part in msg.iter_attachments()]
    if files:
        payload["attachment"] = files
    req = urllib.request.Request("https://api.brevo.com/v3/smtp/email", data=json.dumps(payload).encode(),
                                 headers={"api-key": os.environ["BREVO_API_KEY"], "Content-Type": "application/json",
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20):
            pass
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("message", "")
        except ValueError:
            detail = ""
        raise SendError(f"Brevo refused the email ({e.code}): {detail}".rstrip(": ")) from e
    except OSError as e:
        raise SendError(f"{type(e).__name__}: {e}") from e


def smtp_send(msg):
    sender = os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER")
    if os.environ.get("BREVO_API_KEY"):
        if not sender:
            raise SendError("Set SMTP_FROM to the sender address you verified in Brevo.")
        return brevo_send(msg, sender)
    host = os.environ.get("SMTP_HOST")
    if not host:
        raise SendError("SMTP is not configured (set SMTP_HOST).")
    sender = os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER")
    if not sender:
        raise SendError("Set SMTP_FROM or SMTP_USER.")
    msg["From"] = sender
    mode = os.environ.get("SMTP_SECURITY", "starttls").lower()
    port = int(os.environ.get("SMTP_PORT", 465 if mode == "ssl" else 587))
    try:
        cls = smtplib.SMTP_SSL if mode == "ssl" else smtplib.SMTP
        with cls(host, port, timeout=20) as s:
            if mode == "starttls":
                s.starttls()
            if os.environ.get("SMTP_USER"):
                s.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
            s.send_message(msg)
    except (smtplib.SMTPException, OSError) as e:
        raise SendError(f"{type(e).__name__}: {e}") from e


def log_attempt(db, reminder_id, at, to_addr, error):
    """R5: keep one row per send attempt. Committed together with the status change that follows."""
    db.execute("INSERT INTO reminder_attempts (reminder_id, attempted_at, to_address, result, error) VALUES (?,?,?,?,?)",
               (reminder_id, at, to_addr, "failed" if error else "sent", error[:500] if error else None))


IN_FLIGHT = "PayDay stopped while sending this reminder, so it may or may not have gone out."
MAX_ATTEMPTS = 3  # R6: the first try plus two retries
RETRY_DELAY = timedelta(hours=1)
PER_ACCOUNT_DAILY = 20  # reminders and heads-ups one account can cause in 24 hours
ALL_DAILY = 200  # all accounts together: the rest of Brevo's free 300 a day stays for sign-in codes


def take_send_slot(db, user_id, at):
    """Count one reminder email against the last 24 hours. Returns why it may not go now, or None when it may."""
    if POSTGRES:
        # Senders running at once must not all see room for one more. On SQLite the DELETE's write lock does this.
        db.execute("SELECT pg_advisory_xact_lock(7340252)")
    day_ago = (datetime.fromisoformat(at) - timedelta(days=1)).isoformat(timespec="seconds")
    db.execute("DELETE FROM sends WHERE sent_at <= ?", (day_ago,))
    mine, everyone = db.execute("SELECT COUNT(CASE WHEN user_id=? THEN 1 END), COUNT(*) FROM sends", (user_id,)).fetchone()
    why = None
    if mine >= PER_ACCOUNT_DAILY:
        why = f"Daily limit reached: {PER_ACCOUNT_DAILY} reminder and heads-up emails in 24 hours."
    elif everyone >= ALL_DAILY:
        why = "PayDay has reached its email limit for today."
    else:
        db.execute("INSERT INTO sends (user_id, sent_at) VALUES (?,?)", (user_id, at))
    db.commit()
    return why


def send_due_reminders(db=None, at=None, only_id=None, limit=None):
    """Send every pending reminder whose time has come. Returns (sent, failed attempts).

    A failed attempt is retried an hour later until MAX_ATTEMPTS, then marked failed. A reminder over the daily
    limit waits without using an attempt. `at` is for tests; `only_id` sends just that one reminder (used by the
    manual send); `limit` is the most emails to try, leaving the rest for the next run."""
    t = at or now()
    own = db is None
    db = db or connect()
    sent = failed = 0
    try:
        due = db.execute(
            "SELECT r.id, r.type, r.attempts, r.invoice_id, r.followup, i.user_id FROM reminders r "
            "JOIN invoices i ON i.id=r.invoice_id "
            "WHERE r.status='pending' AND i.status='open' AND r.scheduled_for <= ? AND (CAST(? AS BIGINT) IS NULL OR r.id = ?) "
            "ORDER BY r.scheduled_for", (t, only_id, only_id)).fetchall()
        tried, full = 0, set()  # emails tried in this run, and accounts with no room left
        for r in due:
            if limit is not None and tried >= limit:
                break
            if r["user_id"] in full:
                continue  # already pushed back
            # Claim the row first, so two overlapping runs cannot both send it. It is marked failed-in-flight until
            # the outcome is recorded: if the process dies mid-send, it stays on the dashboard and is never resent.
            # scheduled_for: a run that listed this row before another moved it on to its follow-up must not claim it.
            claimed = db.execute("UPDATE reminders SET attempts=attempts+1, status='failed', last_error=? "
                                 "WHERE id=? AND status='pending' AND attempts=? AND scheduled_for <= ?",
                                 (IN_FLIGHT, r["id"], r["attempts"], t)).rowcount
            db.commit()
            if not claimed:
                continue
            inv = db.execute("SELECT * FROM invoices WHERE id=?", (r["invoice_id"],)).fetchone()
            user = db.execute("SELECT * FROM users WHERE id=?", (inv["user_id"],)).fetchone()
            if user and r["type"] == "before_due" and inv["due_date"] < datetime.fromisoformat(t).astimezone(tz_of(user)).date().isoformat():
                # Late (the job was down): "due in 3 days" would be wrong now. The "after" reminder still goes.
                db.execute("UPDATE reminders SET status='cancelled', last_error=? WHERE id=?",
                           ("Not sent: the due date had already passed.", r["id"]))
                db.commit()
                log.warning("reminder skipped, too late: invoice=%s type=%s", r["invoice_id"], r["type"])
                continue
            to_addr = None
            try:
                if not user:
                    raise SendError("Invoice has no owner.")
                why = take_send_slot(db, user["id"], t)
                if why:
                    full.add(user["id"])
                    if r["type"] == "manual" and not r["attempts"]:  # "send now" must not quietly mean "send tomorrow"
                        db.execute("UPDATE reminders SET status='cancelled', attempts=0, last_error=? WHERE id=?",
                                   (why, r["id"]))
                    else:  # give the claim back
                        db.execute("UPDATE reminders SET status='pending', attempts=? WHERE id=?", (r["attempts"], r["id"]))
                    # Push back everything due for this account, so it cannot hold up other people's reminders.
                    later = (datetime.fromisoformat(t) + RETRY_DELAY).isoformat(timespec="seconds")
                    db.execute("UPDATE reminders SET scheduled_for=?, last_error=? WHERE status='pending' AND "
                               "scheduled_for <= ? AND invoice_id IN (SELECT id FROM invoices WHERE user_id=?)",
                               (later, why, t, user["id"]))
                    db.commit()
                    log.warning("reminders held, daily limit: user=%s", user["id"])
                    continue
                tried += 1
                kind = f"followup_{r['followup']}" if r["followup"] else template_kind(r["type"], inv, user)
                attachment = db.execute("SELECT filename, mime, data FROM invoice_files WHERE invoice_id=?",
                                        (inv["id"],)).fetchone()
                msg = build_message(user, inv, kind, template_body(db, user["id"], kind), attachment)
                to_addr = msg["To"]
                # The claim only stops the other runs: the user can still mark this invoice paid or archived in the
                # window up to here. Re-read it and drop the reminder rather than mail about a settled invoice.
                fresh = db.execute("SELECT status FROM invoices WHERE id=?", (r["invoice_id"],)).fetchone()
                if not fresh or fresh["status"] != "open":
                    db.execute("UPDATE reminders SET status='cancelled', last_error=? WHERE id=?",
                               ("Not sent: the invoice is no longer open.", r["id"]))
                    db.commit()
                    log.info("reminder skipped, invoice no longer open: invoice=%s type=%s", r["invoice_id"], r["type"])
                    continue
                smtp_send(msg)
            except Exception as e:  # noqa: BLE001 - any failure must be recorded, never crash the run
                db.rollback()  # Postgres refuses further statements after a failed one; the claim is already committed
                log_attempt(db, r["id"], t, to_addr, str(e))
                tries = r["attempts"] + 1  # the claim above already counted this attempt
                if tries >= MAX_ATTEMPTS:
                    db.execute("UPDATE reminders SET status='failed', last_error=? WHERE id=?", (str(e)[:500], r["id"]))
                    log.error("reminder failed for good: invoice=%s type=%s attempts=%s error=%s",
                              r["invoice_id"], r["type"], tries, scrub(e))
                else:
                    retry_at = (datetime.fromisoformat(t) + RETRY_DELAY).isoformat(timespec="seconds")
                    db.execute("UPDATE reminders SET status='pending', scheduled_for=?, last_error=? WHERE id=?",
                               (retry_at, str(e)[:500], r["id"]))
                    log.warning("reminder failed, retrying at %s: invoice=%s type=%s attempt=%s error=%s",
                                retry_at, r["invoice_id"], r["type"], tries, scrub(e))
                db.commit()
                failed += 1
                continue
            later_days = next((d for d in FOLLOWUP_DAYS if d > r["followup"]), None) if r["type"] == "after_due" else None
            if later_days:  # the same row moves on to the next follow-up, unless the invoice was just settled
                db.execute("UPDATE reminders SET status=CASE WHEN EXISTS (SELECT 1 FROM invoices WHERE id=? AND "
                           "status='open') THEN 'pending' ELSE 'cancelled' END, followup=?, scheduled_for=?, sent_at=?, "
                           "attempts=0, last_error=NULL, warned=0 WHERE id=?",
                           (r["invoice_id"], later_days, followup_time(inv["due_date"], later_days, tz_of(user), t), t, r["id"]))
            else:
                db.execute("UPDATE reminders SET status='sent', sent_at=?, last_error=NULL WHERE id=?", (t, r["id"]))
            log_attempt(db, r["id"], t, to_addr, None)
            db.commit()
            log.info("reminder sent: invoice=%s type=%s outcome=sent", r["invoice_id"], r["type"])
            sent += 1
    finally:
        if own:
            db.close()
    return sent, failed


def heads_up_message(user, coming):
    site = os.environ.get("PAYDAY_BASE_URL", "").rstrip("/")  # not set in the backup timer: the email then has no links
    lines = []
    for r in coming:
        when = datetime.fromisoformat(r["scheduled_for"]).astimezone(tz_of(user)).strftime("%d %b at %H:%M")
        lines.append(f"- {r['client_name']}: {r['currency']} {money_text(r['amount'])}, reminder goes {when}")
        if site:
            lines.append(f"  {site}/invoices/{r['invoice_id']}")
    msg = EmailMessage()
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=sender_domain())
    msg["To"] = user["email"]
    msg["Subject"] = (f"PayDay will remind {' '.join(coming[0]['client_name'].split())} soon" if len(coming) == 1
                      else f"PayDay will send {len(coming)} reminders soon")
    msg.set_content("Already paid? Open PayDay and mark the invoice as paid, and its reminder is cancelled. "
                    "If not, there is nothing to do.\n\n" + "\n".join(lines) + "\n")
    return msg


def send_heads_ups(at=None, limit=None):
    """Tell each account, in one email, which clients PayDay will remind in the next 24 hours, so a paid invoice can be
    marked before its client is chased. Once for each scheduled reminder, never retried. Returns the emails sent."""
    t = at or now()
    until = (datetime.fromisoformat(t) + timedelta(days=1)).isoformat(timespec="seconds")
    sent = 0
    with closing(connect()) as db:
        # A retry or a reminder held by the daily limit is not news, hence attempts and last_error.
        rows = db.execute(
            "SELECT r.id, r.scheduled_for, i.id AS invoice_id, i.user_id, i.client_name, i.currency, i.amount "
            "FROM reminders r JOIN invoices i ON i.id=r.invoice_id WHERE r.status='pending' AND i.status='open' "
            "AND r.type != 'manual' AND r.warned=0 AND r.attempts=0 AND r.last_error IS NULL "
            "AND r.scheduled_for > ? AND r.scheduled_for <= ? ORDER BY r.scheduled_for", (t, until)).fetchall()
        accounts = {}
        for r in rows:
            accounts.setdefault(r["user_id"], []).append(r)
        for user_id, coming in list(accounts.items())[:limit]:
            # Claim before sending, so overlapping runs send one email between them.
            claimed = [r for r in coming
                       if db.execute("UPDATE reminders SET warned=1 WHERE id=? AND warned=0", (r["id"],)).rowcount]
            db.commit()
            if not claimed or take_send_slot(db, user_id, t):
                continue
            user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            try:
                smtp_send(heads_up_message(user, claimed))
                sent += 1
            except Exception as e:  # noqa: BLE001 - a lost heads-up must not stop the run
                log.warning("heads-up failed: user=%s error=%s", user_id, scrub(e))
    return sent


# --- scheduler (Polish 1) ---------------------------------------------------
# With PAYDAY_SCHEDULER=1 every web process sends due reminders every PAYDAY_SEND_EVERY_MINUTES (default 10).
# Several processes can run it at once: each reminder is claimed before sending, so none goes out twice.
# Without it, run `python app.py send-reminders` from cron instead.

def scheduler_loop(interval, rounds=None):
    n = 0
    while rounds is None or n < rounds:
        n += 1
        try:
            send_due_reminders()
            send_heads_ups()
        except Exception:  # noqa: BLE001 - one bad run (database busy, say) must not stop the loop
            log.exception("reminder run failed; trying again next round")
        if rounds is None or n < rounds:
            sleep(interval)


def start_scheduler():
    minutes = max(1, int(os.environ.get("PAYDAY_SEND_EVERY_MINUTES", 10)))
    threading.Thread(target=scheduler_loop, args=(minutes * 60,), daemon=True, name="payday-scheduler").start()
    log.info("scheduler started: sending due reminders every %s minutes", minutes)


# --- routes -----------------------------------------------------------------

def get_invoice(invoice_id):
    # Scoped to the signed-in user; someone else's invoice is a 404, same as a missing one.
    row = get_db().execute("SELECT * FROM invoices WHERE id = ? AND user_id = ?", (invoice_id, g.user["id"])).fetchone()
    if not row:
        abort(404)
    return row


def sum_by_currency(rows):
    totals = {}
    for r in rows:
        totals[r["currency"]] = totals.get(r["currency"], 0) + r["amount"]
    return totals


@app.route("/")
def home():
    return redirect(url_for("dashboard"))


@app.route("/dashboard")
def dashboard():
    db, t = get_db(), today()
    rows = [dict(r) for r in db.execute(
        "SELECT * FROM invoices WHERE user_id = ? AND status = 'open' ORDER BY due_date, id", (g.user["id"],))]
    for r in rows:
        r["days"] = (date.fromisoformat(r["due_date"]) - date.fromisoformat(t)).days
    overdue = [r for r in rows if r["days"] < 0]
    # A reminder that failed on an invoice that is no longer open is moot, so only open invoices count.
    failed = [dict(r) for r in db.execute(
        "SELECT r.type, r.followup, r.attempts, r.last_error, i.id AS invoice_id, i.client_name, i.currency, i.amount "
        "FROM reminders r JOIN invoices i ON i.id = r.invoice_id "
        "WHERE i.user_id = ? AND i.status = 'open' AND r.status = 'failed' ORDER BY r.scheduled_for", (g.user["id"],))]
    # Reminders an hour past their time mean nothing is sending them: the scheduled job is off or failing.
    hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
    late = db.execute(
        "SELECT COUNT(*) FROM reminders r JOIN invoices i ON i.id = r.invoice_id "
        "WHERE i.user_id = ? AND i.status = 'open' AND r.status = 'pending' AND r.scheduled_for < ?",
        (g.user["id"], hour_ago)).fetchone()[0]
    return render_template(
        "dashboard.html", today=t, count=len(rows), overdue=overdue, failed=failed, late=late,
        unpaid_total=sum_by_currency(rows), overdue_total=sum_by_currency(overdue),
    )


@app.route("/invoices")
def invoices():
    tab = request.args.get("tab", "unpaid")
    if tab not in ("unpaid", "paid", "archived"):
        abort(404)
    db, t = get_db(), today()
    status = "open" if tab == "unpaid" else tab
    order = "due_date, id" if tab == "unpaid" else "COALESCE(paid_on, updated_at) DESC"
    rows = [dict(r) for r in db.execute(f"SELECT * FROM invoices WHERE user_id = ? AND status = ? ORDER BY {order}", (g.user["id"], status))]
    for r in rows:
        r["days"] = (date.fromisoformat(r["due_date"]) - date.fromisoformat(t)).days
    overdue = [r for r in rows if r["days"] < 0] if tab == "unpaid" else []
    upcoming = [r for r in rows if r["days"] >= 0] if tab == "unpaid" else rows
    return render_template(
        "invoices.html", tab=tab, today=t, overdue=overdue, upcoming=upcoming,
        unpaid_total=sum_by_currency(rows), overdue_total=sum_by_currency(overdue), count=len(rows),
    )


@app.route("/invoices/new", methods=["GET", "POST"])
@app.route("/invoices/<int:invoice_id>/edit", methods=["GET", "POST"])
def invoice_form(invoice_id=None):
    inv = get_invoice(invoice_id) if invoice_id else None
    if inv and inv["status"] != "open":
        abort(400)  # F2: editable only until paid
    errors = {}
    if request.method == "POST":
        v, errors = parse_invoice(request.form)
        upload, file_error = parse_file(request.files.get("invoice_file"))
        if file_error:
            errors["invoice_file"] = file_error
        elif upload and errors:
            errors["invoice_file"] = "Choose the file again: browsers forget it when a form comes back with a mistake."
        if not errors:
            db, ts = get_db(), now()
            vals = [v[k] for k in FIELDS]
            if inv:
                db.execute(
                    "UPDATE invoices SET client_name=?, client_email=?, amount=?, currency=?, "
                    "description=?, due_date=?, updated_at=? WHERE id=? AND user_id=?", (*vals, ts, invoice_id, g.user["id"]))
            else:
                invoice_id = db.execute(
                    "INSERT INTO invoices (client_name, client_email, amount, currency, description, "
                    "due_date, user_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?) RETURNING id",
                    (*vals, g.user["id"], ts, ts)).fetchone()[0]
            if upload:
                # shortcut: files live inside the database, so backups and deletes just work; move them to disk or
                # object storage once the database passes a few GB.
                db.execute("INSERT INTO invoice_files (invoice_id, filename, mime, size, data, uploaded_at) "
                           "VALUES (?,?,?,?,?,?) ON CONFLICT (invoice_id) DO UPDATE SET filename=excluded.filename, "
                           "mime=excluded.mime, size=excluded.size, data=excluded.data, uploaded_at=excluded.uploaded_at",
                           (invoice_id, upload["filename"], upload["mime"], len(upload["data"]), upload["data"], ts))
            sync_reminders(db, invoice_id, v["due_date"], user_tz())
            db.commit()
            flash("Invoice saved.")
            return redirect(url_for("invoice", invoice_id=invoice_id))
        values = request.form
    elif inv:
        values = {**dict(inv), "amount": f"{Decimal(inv['amount']) / 100:.2f}"}
    else:
        values = {"currency": "INR"}
    has_file = bool(inv and get_db().execute("SELECT 1 FROM invoice_files WHERE invoice_id=?", (invoice_id,)).fetchone())
    return render_template("form.html", inv=inv, v=values, errors=errors, has_file=has_file), 400 if errors else 200


@app.route("/invoices/<int:invoice_id>")
def invoice(invoice_id):
    inv = dict(get_invoice(invoice_id))
    inv["days"] = (date.fromisoformat(inv["due_date"]) - date.fromisoformat(today())).days
    reminders = get_db().execute(
        "SELECT * FROM reminders WHERE invoice_id=? ORDER BY scheduled_for", (invoice_id,)).fetchall()
    attached = get_db().execute("SELECT filename, mime, size FROM invoice_files WHERE invoice_id=?", (invoice_id,)).fetchone()
    history = get_db().execute(
        "SELECT a.*, r.type FROM reminder_attempts a JOIN reminders r ON r.id = a.reminder_id "
        "WHERE r.invoice_id=? ORDER BY a.id DESC", (invoice_id,)).fetchall()
    return render_template("invoice.html", inv=inv, today=today(), reminders=reminders, history=history, now_iso=now(),
                           attached=attached)


@app.get("/invoices/<int:invoice_id>/file")
def invoice_file(invoice_id):
    get_invoice(invoice_id)  # the owner only
    row = get_db().execute("SELECT filename, mime, data FROM invoice_files WHERE invoice_id=?", (invoice_id,)).fetchone()
    if not row:
        abort(404)
    resp = send_file(io.BytesIO(row["data"]), mimetype=row["mime"], download_name=row["filename"])
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@app.post("/invoices/<int:invoice_id>/file/delete")
def remove_invoice_file(invoice_id):
    get_invoice(invoice_id)
    db = get_db()
    db.execute("DELETE FROM invoice_files WHERE invoice_id=?", (invoice_id,))
    db.commit()
    flash("File removed. Reminders go out without it.")
    return redirect(url_for("invoice", invoice_id=invoice_id))


@app.errorhandler(413)
def too_big(_e):
    flash(f"That file is bigger than {MAX_MB} MB. Nothing was saved.")
    return redirect(request.path if request.method == "GET" else request.full_path.rstrip("?"))


@app.post("/invoices/<int:invoice_id>/paid")
def mark_paid(invoice_id):
    inv = get_invoice(invoice_id)
    if inv["status"] != "open":
        abort(400)
    paid_on = request.form.get("paid_on") or today()
    try:
        date.fromisoformat(paid_on)
    except ValueError:
        flash("Choose the date the invoice was paid.")
        return redirect(url_for("invoice", invoice_id=invoice_id))
    db = get_db()
    db.execute("UPDATE invoices SET status='paid', paid_on=?, updated_at=? WHERE id=? AND user_id=?", (paid_on, now(), invoice_id, g.user["id"]))
    cancel_reminders(db, invoice_id)
    db.commit()
    flash("Marked as paid.")
    return redirect(url_for("invoice", invoice_id=invoice_id))


@app.post("/invoices/<int:invoice_id>/archive")
def archive(invoice_id):
    get_invoice(invoice_id)
    db = get_db()
    db.execute("UPDATE invoices SET status='archived', updated_at=? WHERE id=? AND user_id=?", (now(), invoice_id, g.user["id"]))
    cancel_reminders(db, invoice_id)
    db.commit()
    flash("Invoice archived.")
    return redirect(url_for("invoices", tab="archived"))


@app.post("/invoices/<int:invoice_id>/reopen")
def reopen(invoice_id):
    """Undo "paid" or "archived". Cancelled reminders come back; reminders already sent stay sent."""
    inv = get_invoice(invoice_id)
    if inv["status"] == "open":
        abort(400)
    db = get_db()
    db.execute("UPDATE invoices SET status='open', paid_on=NULL, updated_at=? WHERE id=? AND user_id=?",
               (now(), invoice_id, g.user["id"]))
    sync_reminders(db, invoice_id, inv["due_date"], user_tz())
    db.commit()
    flash("Invoice reopened.")
    return redirect(url_for("invoice", invoice_id=invoice_id))


@app.post("/invoices/<int:invoice_id>/delete")
def delete(invoice_id):
    get_invoice(invoice_id)
    db = get_db()
    # F4: an invoice with sent reminders is archived, never deleted.
    # sent_at: a row that has sent once and moved on to a follow-up is pending again, not 'sent'.
    sent = db.execute("SELECT COUNT(*) FROM reminders WHERE invoice_id=? AND (status='sent' OR sent_at IS NOT NULL)",
                      (invoice_id,)).fetchone()[0]
    if sent:
        return archive(invoice_id)
    db.execute("DELETE FROM invoices WHERE id=? AND user_id=?", (invoice_id, g.user["id"]))
    db.commit()
    flash("Invoice deleted.")
    return redirect(url_for("invoices"))


MANUAL_GAP = timedelta(hours=1)


@app.post("/invoices/<int:invoice_id>/remind")
def remind(invoice_id):
    """R7: send a reminder now. Logged and retried like any other."""
    inv = get_invoice(invoice_id)
    if inv["status"] != "open":
        abort(400)
    db, t = get_db(), now()
    hour_ago = (datetime.now(timezone.utc) - MANUAL_GAP).isoformat(timespec="seconds")
    if POSTGRES:
        # Two quick clicks must not both pass the check below; SQLite's single writer gives this for free.
        db.execute("SELECT 1 FROM invoices WHERE id=? FOR UPDATE", (invoice_id,))
    added = db.execute(
        "INSERT INTO reminders (invoice_id, type, scheduled_for, created_at) SELECT ?, 'manual', ?, ? "
        "WHERE NOT EXISTS (SELECT 1 FROM reminders WHERE invoice_id=? AND "
        "((type='manual' AND created_at > ?) OR sent_at > ?)) RETURNING id",
        (invoice_id, t, t, invoice_id, hour_ago, hour_ago)).fetchone()
    db.commit()
    if not added:
        flash("A reminder for this invoice was sent or tried in the last hour. Try again later.")
        return redirect(url_for("invoice", invoice_id=invoice_id))
    rid = added[0]
    send_due_reminders(db, only_id=rid)
    row = db.execute("SELECT status, last_error FROM reminders WHERE id=?", (rid,)).fetchone()
    if row["status"] == "sent":
        flash(f"Reminder sent to {inv['client_email']}." if live_mode()
              else "Reminder sent. While PayDay is in test mode it goes to your own address, not the client's.")
    elif row["status"] == "cancelled":
        flash(f"The reminder did not send. {row['last_error']}")
    else:
        flash(f"The reminder did not send: {row['last_error']} PayDay will try again in an hour.")
    return redirect(url_for("invoice", invoice_id=invoice_id))


@app.context_processor
def inject_mode():
    return {"live_mode": live_mode(), "in_flight": IN_FLIGHT}


SAMPLE = ("Kavya Rao", "48,000.00", "INR", "20 Nov 2026")  # what the settings preview fills in


@app.route("/settings", methods=["GET", "POST"])
def settings():
    db, u = get_db(), g.user
    errors = {}
    if request.method == "POST":
        v = {"name": request.form.get("name", "").strip(), "time_zone": request.form.get("time_zone", "").strip()}
        for kind in (*ALL_KINDS, "payment_details"):
            v[kind] = request.form.get(kind, "").replace("\r\n", "\n").strip()
        if len(v["payment_details"]) > 500:
            errors["payment_details"] = "Keep your payment details under 500 characters."
        if len(v["name"]) > 100:
            errors["name"] = "Keep your name under 100 characters."
        if v["time_zone"] not in available_timezones():
            errors["time_zone"] = "Choose a time zone from the list, like Asia/Kolkata."
        for kind in ALL_KINDS:
            unknown = sorted(set(re.findall(r"\{(\w+)\}", v[kind])) - set(VARIABLES))
            if len(v[kind]) > 2000:
                errors[kind] = "Keep this under 2000 characters."
            elif unknown:
                errors[kind] = (f"{', '.join('{' + n + '}' for n in unknown)} is not a variable. "
                                f"Use {', '.join('{' + n + '}' for n in VARIABLES)}.")
        if not errors:
            db.execute("UPDATE users SET name=?, time_zone=?, payment_details=?, followup_7=?, followup_14=? WHERE id=?",
                       (v["name"], v["time_zone"], v["payment_details"],
                        *("" if v[k] == DEFAULT_TEMPLATES[k] else v[k] for k in FOLLOWUP_KINDS), u["id"]))
            for kind in TEMPLATE_KINDS:
                if not v[kind] or v[kind] == DEFAULT_TEMPLATES[kind]:  # empty means "use the default"
                    db.execute("DELETE FROM templates WHERE user_id=? AND type=?", (u["id"], kind))
                else:
                    db.execute("INSERT INTO templates (user_id, type, body) VALUES (?,?,?) "
                               "ON CONFLICT(user_id, type) DO UPDATE SET body=excluded.body", (u["id"], kind, v[kind]))
            if v["time_zone"] != u["time_zone"]:  # 10:00 means a different moment now
                for inv in db.execute("SELECT id, due_date FROM invoices WHERE user_id=? AND status='open'", (u["id"],)).fetchall():
                    sync_reminders(db, inv["id"], inv["due_date"], ZoneInfo(v["time_zone"]))
            db.commit()
            flash("Settings saved.")
            return redirect(url_for("settings"))
    else:
        v = saved_settings(db, u)
    return render_settings(v, errors)


def saved_settings(db, u):
    return {"name": u["name"], "time_zone": u["time_zone"], "payment_details": u["payment_details"],
            **{k: template_body(db, u["id"], k) for k in ALL_KINDS}}


def render_settings(v, errors):
    shown = {k: v[k] or DEFAULT_TEMPLATES[k] for k in ALL_KINDS}
    previews = {k: with_payment_details(fill(shown[k], *SAMPLE), v["payment_details"]) for k in ALL_KINDS}
    return render_template("settings.html", v=v, errors=errors, previews=previews,
                           zones=sorted(available_timezones()), variables=VARIABLES,
                           live=live_mode()), 400 if errors else 200


@app.post("/settings/sign-out-everywhere")
def sign_out_everywhere():
    db = get_db()
    db.execute("UPDATE users SET password_hash=? WHERE id=?", (secrets.token_hex(32), g.user["id"]))
    db.commit()
    flash("Signed out on every other device.")
    session["next"] = url_for("settings")
    return sign_in(g.user["id"])  # this browser stays signed in


BACKUP_TABLES = ("users", "invoices", "reminders", "reminder_attempts", "templates", "invoice_files")  # parents first


def export_postgres(out):
    """Copy every table from Postgres into the empty SQLite file `out`, in one consistent snapshot."""
    with open(os.path.join(app.root_path, "schema.sql")) as f:
        out.executescript(f.read())
    with closing(connect()) as src:
        src.conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ  # every table as of the same moment
        src.conn.read_only = True
        for table in BACKUP_TABLES:
            rows = src.execute(f"SELECT * FROM {table}").fetchall()
            if rows:
                cols = rows[0].keys()
                out.executemany(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                                [tuple(r) for r in rows])
    out.commit()


def backup(dest):
    """Copy the live database to `dest`, a SQLite file: a consistent snapshot even while the app is writing.
    From Postgres too, so a backup is always one file you can keep, open, or run PayDay on locally."""
    dest = os.path.abspath(dest)
    if os.path.realpath(dest) in (os.path.realpath(app.config["DB"]), os.path.realpath(app.config["DB"] + ".key")):
        raise ValueError("That is the live database (or its key file). Choose another file.")
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), prefix=".payday-backup-")  # same folder: os.replace stays atomic
    os.close(fd)
    try:
        with closing(sqlite3.connect(tmp)) as out:
            if POSTGRES:
                export_postgres(out)
            else:
                with closing(connect()) as src:
                    src.backup(out)
        os.replace(tmp, dest)  # a crash leaves the old backup alone
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


init_db()
# A command-line run is one job; it must not also start the background sender (the Docker image sets PAYDAY_SCHEDULER=1).
if os.environ.get("PAYDAY_SCHEDULER") == "1" and (sys.argv[1:2] or [""])[0] not in CLI_COMMANDS:
    start_scheduler()

if __name__ == "__main__":
    # Strict: no arguments starts the dev server; anything else must be a known command with the right arguments.
    if sys.argv[1:2] == ["backup"] and len(sys.argv) == 3:
        try:
            backup(sys.argv[2])
        except (OSError, ValueError) + DB_ERRORS as e:
            sys.exit(f"Backup failed: {e}")
        print(f"Backed up to {sys.argv[2]}.")
        sys.exit(0)
    if sys.argv[1:] == ["send-reminders"]:
        # Run this every few minutes (cron, launchd, or a loop).
        s, f = send_due_reminders()
        send_heads_ups()
        print(f"sent {s}, failed attempts {f} (retried hourly, up to {MAX_ATTEMPTS} tries each)")
        sys.exit(1 if f else 0)
    if sys.argv[1:]:
        print("usage: app.py [send-reminders | backup FILE]", file=sys.stderr)
        sys.exit(2)
    # The Werkzeug debugger is a remote code execution console: opt in only.
    app.run(
        host=os.environ.get("PAYDAY_HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", 5055)),
        debug=os.environ.get("PAYDAY_DEBUG") == "1",
    )
