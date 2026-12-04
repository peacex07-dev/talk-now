"""Talk Now - support forum with user accounts (Flask + SQLite locally / Postgres via DATABASE_URL)."""
import os, re, sqlite3, secrets, random, logging
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from flask import Flask, g, request, session, redirect, url_for, render_template_string, abort
from werkzeug.security import generate_password_hash, check_password_hash

DB = os.environ.get("TALKNOW_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "talknow.db"))
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
IS_PG = bool(DATABASE_URL)
ON_RENDER = bool(os.environ.get("RENDER"))
if IS_PG:
    import psycopg2
    IntegrityError = psycopg2.IntegrityError
else:
    IntegrityError = sqlite3.IntegrityError
LIKE = "ILIKE" if IS_PG else "LIKE"      # SQLite LIKE is already case-insensitive

SEVERITIES = ["heavy", "mid", "light"]
CATEGORIES = ["soul", "spirit", "body"]
LABEL = {"light": "Light", "mid": "Medium", "heavy": "Heavy"}
def norm_area(a):
    a = " ".join(re.sub(r"[^\w\s\-\.',]", "", a or "").split())[:60]
    return a.title()

app = Flask(__name__)
_key = os.environ.get("SECRET_KEY")
if not _key:
    if ON_RENDER:
        logging.warning("SECRET_KEY is not set: using a random key, so sign-ins will not survive a restart. Set SECRET_KEY on Render.")
        _key = secrets.token_hex(32)
    else:
        _key = "talknow-local-dev-key-not-for-production"
app.secret_key = _key
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=ON_RENDER,
                  PERMANENT_SESSION_LIFETIME=timedelta(days=30))
if ON_RENDER:   # Render terminates TLS in front of us: trust one proxy hop for client IP / scheme
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

# ---------- DB: thin helper so SQLite and Postgres share one code path ----------
# SQL is written with ? placeholders; rows support row[0] and row["col"].
class Row(tuple):
    def __new__(cls, vals, keys):
        r = tuple.__new__(cls, vals); r._keys = keys; return r
    def __getitem__(self, k):
        return tuple.__getitem__(self, self._keys.index(k) if isinstance(k, str) else k)
    def keys(self): return list(self._keys)

class Cur:
    def __init__(self, cur): self.cur = cur
    def _wrap(self, r, keys): return None if r is None else Row(r, keys)
    def fetchone(self):
        return self._wrap(self.cur.fetchone(), [d[0] for d in self.cur.description])
    def fetchall(self):
        keys = [d[0] for d in self.cur.description]; return [Row(r, keys) for r in self.cur.fetchall()]
    def __iter__(self): return iter(self.fetchall())

class Conn:
    def __init__(self, raw): self.raw = raw
    def execute(self, sql, args=()):
        if IS_PG:
            cur = self.raw.cursor(); cur.execute(sql.replace("?", "%s") if args else sql, tuple(args) or None)
        else:
            cur = self.raw.execute(sql, tuple(args))
        return Cur(cur)
    def insert(self, sql, args=()):
        """INSERT into a table with an integer `id` key; returns the new id."""
        if IS_PG: return self.execute(sql + " RETURNING id", args).fetchone()[0]
        return self.execute(sql, args).cur.lastrowid
    def commit(self): self.raw.commit()
    def rollback(self): self.raw.rollback()
    def close(self): self.raw.close()

def connect():
    if IS_PG: return Conn(psycopg2.connect(DATABASE_URL, connect_timeout=10))
    return Conn(sqlite3.connect(DB, timeout=10))

def db():
    if "db" not in g: g.db = connect()
    return g.db

@app.teardown_appcontext
def close(_):
    d = g.pop("db", None)
    if d: d.close()

PK = "SERIAL PRIMARY KEY" if IS_PG else "INTEGER PRIMARY KEY"
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS users(id {PK}, handle TEXT UNIQUE, total_strikes INTEGER DEFAULT 0,
  cycle_strikes INTEGER DEFAULT 0, last_ban_days INTEGER DEFAULT 0, ban_until TEXT, created TEXT,
  username TEXT, password_hash TEXT);
CREATE TABLE IF NOT EXISTS posts(id {PK}, user_id INTEGER, severity TEXT, category TEXT,
  title TEXT, body TEXT, sample INTEGER DEFAULT 0, created TEXT, area TEXT);
CREATE TABLE IF NOT EXISTS replies(id {PK}, post_id INTEGER, parent_id INTEGER, user_id INTEGER,
  body TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS ratings(user_id INTEGER, reply_id INTEGER, stars INTEGER, rated_at TEXT,
  PRIMARY KEY(user_id, reply_id));
CREATE TABLE IF NOT EXISTS events(id {PK}, user_id INTEGER, reply_id INTEGER, kind TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS views(user_id INTEGER, post_id INTEGER, first_view TEXT, last_view TEXT, visit_id TEXT,
  PRIMARY KEY(user_id, post_id));
CREATE TABLE IF NOT EXISTS login_attempts(id {PK}, key TEXT, created TEXT);
"""
INDEXES = ["CREATE UNIQUE INDEX IF NOT EXISTS users_username_uq ON users(username)",
           "CREATE UNIQUE INDEX IF NOT EXISTS users_handle_lc_uq ON users(lower(handle))",
           "CREATE INDEX IF NOT EXISTS posts_user_ix ON posts(user_id)",
           "CREATE INDEX IF NOT EXISTS replies_user_ix ON replies(user_id)",
           "CREATE INDEX IF NOT EXISTS replies_post_ix ON replies(post_id)",
           "CREATE INDEX IF NOT EXISTS attempts_key_ix ON login_attempts(key)"]

def _add_missing_columns(conn):
    """Upgrade a pre-accounts SQLite file (Postgres starts fresh, but IF NOT EXISTS makes this safe there too)."""
    for col in ("username", "password_hash"):
        if IS_PG: conn.execute(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {col} TEXT")
        elif col not in [r[1] for r in conn.execute("PRAGMA table_info(users)")]:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT")

def init_db(conn):
    """Create tables and seed samples. Idempotent; a Postgres advisory lock keeps concurrent workers from racing."""
    if IS_PG: conn.execute("SELECT pg_advisory_lock(727274)")
    try:
        for stmt in SCHEMA.split(";"):
            if stmt.strip(): conn.execute(stmt)
        _add_missing_columns(conn)
        for stmt in INDEXES: conn.execute(stmt)
        conn.commit()
        seed(conn)
    finally:
        if IS_PG: conn.execute("SELECT pg_advisory_unlock(727274)"); conn.commit()

def seed(conn):
    """Sample content owned by a login-less 'TalkNow-Sample' user. Each item is only inserted if missing."""
    now = datetime.now().isoformat(timespec="seconds")
    conn.execute("INSERT INTO users(handle,created) VALUES('TalkNow-Sample',?) ON CONFLICT DO NOTHING", (now,))
    uid = conn.execute("SELECT id FROM users WHERE handle='TalkNow-Sample'").fetchone()[0]
    def post_(sev, cat, title, body, area=None):
        r = conn.execute("SELECT id FROM posts WHERE sample=1 AND severity=? AND title=? AND COALESCE(area,'')=?",
                         (sev, title, area or "")).fetchone()
        if r: return r[0]
        return conn.insert("INSERT INTO posts(user_id,severity,category,title,body,sample,created,area) VALUES(?,?,?,?,?,1,?,?)",
                           (uid, sev, cat, title, body, now, area))
    def reply_(pid, body):
        if not conn.execute("SELECT 1 FROM replies WHERE post_id=? AND user_id=? AND body=?", (pid, uid, body)).fetchone():
            conn.execute("INSERT INTO replies(post_id,parent_id,user_id,body,created) VALUES(?,NULL,?,?,?)", (pid, uid, body, now))
    post_("mid", "spirit", "Not sure which faith fits me", "I grew up without religion and I'm curious. How did you find your path?")
    post_("light", "body", "Trying to walk more", "Any tips for building a daily walking habit?")
    heavy = post_("heavy", "soul", "Really rough week", "Lost my job and feeling low. Just need to talk.")
    post_("mid", "soul", "Marriage feels distant", "We barely talk lately. How do you reconnect?")
    breakfast = post_("", "", "Best breakfast in Lafayette?", "Looking for a good local spot for boudin and coffee.", "Lafayette")
    post_("", "", "Areas to avoid at night downtown?", "New to town, want to stay safe walking around.", "Lafayette")
    reply_(breakfast, "Try a local bakery early, the boudin goes fast.")
    reply_(heavy, "Sorry you're going through this. You're not alone here.")
    post_("quick", "quick", "How do I fall asleep faster?", "Mind races at night.")
    post_("quick", "quick", "Good first book for learning to cook?", "")
    conn.commit()

# ---------- Moderation ----------
BAD_WORDS = ["fuck","shit","bitch","bastard","asshole","cunt","dick","idiot","stupid","loser","moron",
             "retard","kill yourself","kys","worthless","ugly","shut up","hate you","dumb","pathetic","slut","whore"]
def moderate(text):
    """Return (flagged: bool, reason: str). OpenAI if OPENAI_API_KEY set, else local list."""
    key = os.environ.get("OPENAI_API_KEY")
    if key:
        try:
            import requests
            r = requests.post("https://api.openai.com/v1/moderations",
                headers={"Authorization": f"Bearer {key}"},
                json={"model": "omni-moderation-latest", "input": text}, timeout=10)
            res = r.json()["results"][0]
            if res["flagged"]:
                cats = [k for k, v in res["categories"].items() if v]
                # Don't punish people for disclosing self-harm feelings; only for harming others.
                if cats and all(c.startswith("self-harm") and "instructions" not in c for c in cats):
                    return False, ""
                return True, ", ".join(cats)
            return False, ""
        except Exception as e:
            app.logger.warning("OpenAI moderation failed, using local fallback: %s", e)
    low = text.lower()
    for w in BAD_WORDS:
        if re.search(r"\b" + re.escape(w) + r"\b", low):
            return True, f"disrespectful language ('{w}')"
    return False, ""

# ---------- Strike ladder ----------
def apply_strike(conn, user_id, now=None):
    """Record an offense. Returns dict(action='warn1'|'warn2'|'ban', days, ban_until)."""
    now = now or datetime.now()
    u = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    cycle = u["cycle_strikes"] + 1
    last = u["last_ban_days"]
    threshold = 3 if last == 0 else 2   # first cycle: warn, warn, ban; later: warn, ban
    if cycle >= threshold:
        days = 3 if last == 0 else last * 2
        until = (now + timedelta(days=days)).isoformat(timespec="seconds")
        conn.execute("UPDATE users SET total_strikes=total_strikes+1, cycle_strikes=0, last_ban_days=?, ban_until=? WHERE id=?",
                     (days, until, user_id))
        conn.commit(); return {"action": "ban", "days": days, "ban_until": until}
    conn.execute("UPDATE users SET total_strikes=total_strikes+1, cycle_strikes=? WHERE id=?", (cycle, user_id))
    conn.commit()
    return {"action": "warn2" if (last == 0 and cycle == 2) else "warn1", "days": 0, "ban_until": None}

def ban_until(u, now=None):
    if u["ban_until"] and datetime.fromisoformat(u["ban_until"]) > (now or datetime.now()):
        return u["ban_until"]
    return None

# ---------- Ranking ----------
W_EARLY_RATING = 1.0       # weight of a star rating given soon after the answer was posted
W_LATE_RATING = 3.0        # weight of a star rating given >= LATE_AFTER_H after the answer was posted
W_REVISIT = 1.5            # someone came back to the answer later
W_FOLLOWUP_REPLY = 2.0     # someone replied to the answer
LATE_AFTER_H = 24          # hours after posting when a rating counts as "later"
EARLY_DECAY_H = 24         # early-rating influence halves after this many hours of thread age
REVISIT_GAP_MIN = 30       # min gap between views (same visit) for a revisit to count

def _ts(x): return datetime.fromisoformat(x)

def rank_score(conn, reply_id, now=None):
    """score = W_EARLY*sum(early s)*decay + W_LATE*sum(late s) + W_REVISIT*revisits + W_FOLLOWUP*followup_replies
    where s = (stars-3)/2 in [-1,1], decay = 1/(1+age_h/EARLY_DECAY_H)."""
    now = now or datetime.now()
    r = conn.execute("SELECT created FROM replies WHERE id=?", (reply_id,)).fetchone()
    posted = _ts(r[0]); age_h = max(0, (now - posted).total_seconds() / 3600)
    early = late = 0.0
    for stars, at in conn.execute("SELECT stars, rated_at FROM ratings WHERE reply_id=?", (reply_id,)):
        if _ts(at) > now: continue
        v = (stars - 3) / 2
        if (_ts(at) - posted).total_seconds() / 3600 >= LATE_AFTER_H: late += v
        else: early += v
    ev = dict(conn.execute("SELECT kind, COUNT(*) FROM events WHERE reply_id=? AND created<=? GROUP BY kind",
                           (reply_id, now.isoformat(timespec="seconds"))).fetchall())
    decay = 1 / (1 + age_h / EARLY_DECAY_H)
    return round(W_EARLY_RATING * early * decay + W_LATE_RATING * late
                 + W_REVISIT * ev.get("revisit", 0) + W_FOLLOWUP_REPLY * ev.get("reply", 0), 2)

def rate(conn, user_id, reply_id, stars, now=None):
    now = (now or datetime.now()).isoformat(timespec="seconds")
    conn.execute("INSERT INTO ratings VALUES(?,?,?,?) ON CONFLICT(user_id,reply_id) DO UPDATE SET stars=excluded.stars, rated_at=excluded.rated_at",
                 (user_id, reply_id, stars, now)); conn.commit()

def record_view(conn, user_id, post_id, visit_id, now=None):
    """Log 'revisit' events for answers (by others) the user saw before, if gap>=REVISIT_GAP_MIN or new visit.
    Refreshes within the gap in the same visit log nothing. Returns number of events logged."""
    now = now or datetime.now(); n = now.isoformat(timespec="seconds")
    v = conn.execute("SELECT * FROM views WHERE user_id=? AND post_id=?", (user_id, post_id)).fetchone()
    if not v:
        conn.execute("INSERT INTO views VALUES(?,?,?,?,?)", (user_id, post_id, n, n, visit_id)); conn.commit(); return 0
    logged = 0
    if (now - _ts(v[3])).total_seconds() >= REVISIT_GAP_MIN * 60 or v[4] != visit_id:
        for (rid,) in conn.execute("SELECT id FROM replies WHERE post_id=? AND user_id!=? AND created<=?",
                                   (post_id, user_id, v[3])).fetchall():
            conn.execute("INSERT INTO events(user_id,reply_id,kind,created) VALUES(?,?,'revisit',?)", (user_id, rid, n)); logged += 1
    conn.execute("UPDATE views SET last_view=?, visit_id=? WHERE user_id=? AND post_id=?", (n, visit_id, user_id, post_id))
    conn.commit(); return logged

# ---------- Accounts & public nicknames ----------
ADJ = ["Calm","Brave","Kind","Quiet","Bright","Gentle","Steady","Hopeful","Warm","Patient"]
NOUN = ["River","Oak","Sparrow","Harbor","Lantern","Meadow","Stone","Willow","Comet","Ember"]
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,30}$")
NICK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{1,23}$")
MIN_PW, MAX_PW = 8, 128
LOGIN_FAILS_PER_USER, LOGIN_FAILS_PER_IP, LOGIN_WINDOW_MIN = 5, 20, 15
SIGNUPS_PER_IP_PER_DAY = 5

def nick_taken(conn, nick):
    return conn.execute("SELECT 1 FROM users WHERE lower(handle)=?", (nick.lower(),)).fetchone() is not None

def random_nickname(conn):
    for _ in range(100):
        h = f"{random.choice(ADJ)}{random.choice(NOUN)}{random.randint(100,999)}"
        if not nick_taken(conn, h): return h
    return f"{random.choice(ADJ)}{random.choice(NOUN)}{secrets.randbelow(10**6)}"

def create_user(conn, username, password, nickname=None):
    """Create an account. Returns (user_id, None) or (None, error message). Username is stored lower-case."""
    username = (username or "").strip()
    nickname = (nickname or "").strip()
    if not USERNAME_RE.match(username): return None, "Username must be 3-30 letters, numbers, dots, dashes or underscores."
    if not (MIN_PW <= len(password or "") <= MAX_PW): return None, f"Password must be {MIN_PW}-{MAX_PW} characters."
    if (password or "").lower() == username.lower(): return None, "Password can't be the same as your username."
    if nickname:
        if not NICK_RE.match(nickname): return None, "Nickname must be 2-24 characters: letters, numbers, spaces, dots, dashes or underscores."
        if nickname.lower() == username.lower(): return None, "For your privacy, your nickname must be different from your username."
        if moderate(nickname)[0]: return None, "Please pick a kinder nickname."
        if nick_taken(conn, nickname): return None, "That nickname is already taken."
    if conn.execute("SELECT 1 FROM users WHERE username=?", (username.lower(),)).fetchone(): return None, "That username is already taken."
    for _ in range(5):
        nick = nickname or random_nickname(conn)
        try:
            uid = conn.insert("INSERT INTO users(handle,username,password_hash,created) VALUES(?,?,?,?)",
                              (nick, username.lower(), generate_password_hash(password), datetime.now().isoformat(timespec="seconds")))
            conn.commit(); return uid, None
        except IntegrityError:
            conn.rollback()
            if conn.execute("SELECT 1 FROM users WHERE username=?", (username.lower(),)).fetchone(): return None, "That username is already taken."
            if nickname: return None, "That nickname is already taken."
    return None, "Couldn't create the account, please try again."

# ---- login rate limiting (stored in the DB so it holds across workers/restarts) ----
def _cutoff(minutes): return (datetime.now() - timedelta(minutes=minutes)).isoformat(timespec="seconds")
def attempts(conn, key, minutes=LOGIN_WINDOW_MIN):
    return conn.execute("SELECT COUNT(*) FROM login_attempts WHERE key=? AND created>=?", (key, _cutoff(minutes))).fetchone()[0]
def note_attempt(conn, key):
    conn.execute("INSERT INTO login_attempts(key,created) VALUES(?,?)", (key, datetime.now().isoformat(timespec="seconds")))
    conn.execute("DELETE FROM login_attempts WHERE created<?", (_cutoff(24 * 60),)); conn.commit()
def login_locked(conn, username_lc, ip):
    return attempts(conn, "u:" + username_lc) >= LOGIN_FAILS_PER_USER or attempts(conn, "ip:" + ip) >= LOGIN_FAILS_PER_IP
def client_ip(): return request.remote_addr or "?"

_DUMMY_HASH = generate_password_hash("not-a-real-password")
def check_login(conn, username, password):
    """Returns user row or None. Always does one hash check so timing doesn't reveal which usernames exist."""
    u = conn.execute("SELECT * FROM users WHERE username=?", ((username or "").strip().lower(),)).fetchone()
    ok = check_password_hash(u["password_hash"] if u and u["password_hash"] else _DUMMY_HASH, password or "")
    return u if (u and u["password_hash"] and ok) else None

def current_user():
    """The signed-in account, or None (guest: read-only)."""
    if "me" in g: return g.me
    g.me = None
    uid = session.get("uid")
    if uid:
        u = db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if u and u["password_hash"]: g.me = u
        else: session.pop("uid", None)
    return g.me

def sign_in(uid):
    session.clear(); session["uid"] = uid; session.permanent = True

def safe_next(n):
    return n if n and n.startswith("/") and not n.startswith("//") and "\\" not in n else "/"

def need_login(msg="Please sign in to do that."):
    session["notice"] = msg
    return redirect("/login?next=" + url_for_quote(request.full_path.rstrip("?") if request.method == "GET" else request.path))

def url_for_quote(p):
    from urllib.parse import quote
    return quote(p, safe="")

@app.before_request
def same_origin_posts():
    o = request.headers.get("Origin")
    if request.method == "POST" and o and urlsplit(o).netloc != request.host: abort(403)

def fmt(ts): return datetime.fromisoformat(ts).strftime("%b %d, %Y %I:%M %p")

MESSAGES = {"warn1": "Warning: your message was blocked because it wasn't respectful ({r}). Please keep Talk Now kind.",
            "warn2": "Don't do it again. Your message was blocked ({r}). Next time you'll be suspended.",
            "ban": "Your message was blocked ({r}). You've been suspended for {d} days, until {u}."}

def handle_text(text):
    """Moderate; return None if ok, else a notice string (strike applied)."""
    flagged, reason = moderate(text)
    if not flagged: return None
    s = apply_strike(db(), current_user()["id"])
    return MESSAGES[s["action"]].format(r=reason, d=s["days"], u=fmt(s["ban_until"]) if s["ban_until"] else "")

# ---------- Templates ----------
BASE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Talk Now</title><style>
body{font-family:system-ui,sans-serif;margin:0;background:#f4f1ec;color:#222}
header{background:#3b5b7a;color:#fff;padding:14px 16px;display:flex;justify-content:space-between;align-items:center}
header a{color:#fff;text-decoration:none;font-weight:700;font-size:1.2em}.me{font-size:.8em;opacity:.85}
main{max-width:640px;margin:auto;padding:16px}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin:10px 0 20px}
.btn{display:block;text-align:center;padding:18px 8px;border-radius:12px;background:#fff;border:2px solid #3b5b7a;color:#3b5b7a;text-decoration:none;font-weight:700;text-transform:capitalize;cursor:pointer;font-size:1em}
.btn.sel,.btn.primary{background:#3b5b7a;color:#fff}.heavy{border-color:#a33;color:#a33}.heavy.sel{background:#a33;color:#fff}
.card{background:#fff;border-radius:12px;padding:14px;margin:10px 0;box-shadow:0 1px 3px #0001}
.card a{color:inherit;text-decoration:none}.meta{font-size:.8em;color:#777}.tag{background:#ffe9a8;padding:1px 6px;border-radius:6px;font-size:.75em}
input,textarea{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #bbb;font-size:1em;margin:6px 0}
textarea{min-height:110px}.notice{background:#fde2e2;border:1px solid #a33;padding:12px;border-radius:10px;margin:10px 0}
.respect{background:#e6f0e6;padding:10px;border-radius:10px;font-size:.9em}.reply{border-left:3px solid #cdd;padding-left:10px;margin:8px 0 8px 6px}
.crisis{margin-top:30px;background:#fff3f3;border:2px solid #a33;padding:14px;border-radius:12px;text-align:center}
.crisis a{color:#a33;font-weight:700}.stars button{background:none;border:0;font-size:1.3em;color:#ccc;cursor:pointer;padding:0 2px}.stars .on{color:#e6a700}
.score{color:#aaa;font-size:.9em}.link{background:none;border:0;color:#fff;cursor:pointer;font:inherit;padding:0;text-decoration:underline}.me form{margin:0}details summary{cursor:pointer;color:#3b5b7a;font-size:.85em}
</style></head><body><header><a href="/">Talk Now</a><span class="me">{% if me %}<a href="/me" style="font-size:1em;font-weight:400">{{ me.handle }}</a> &middot; <a href="/me" style="font-size:1em;font-weight:400">My Activity</a> &middot; <form method="post" action="/logout" style="display:inline"><button class="link">Sign out</button></form>{% else %}<a href="/login" style="font-size:1em;font-weight:400">Sign in</a> &middot; <a href="/signup" style="font-size:1em;font-weight:400">Sign up</a>{% endif %}</span></header><main>
{% if notice %}<div class="notice">{{ notice }}</div>{% endif %}
{% if banned %}<div class="notice"><b>You're suspended</b> until {{ banned }}. You can still read, but can't post or reply.</div>{% endif %}
{{ body|safe }}
{% if severity == 'heavy' %}<div class="crisis">If you're in crisis or thinking about suicide, help is available 24/7.<br>
<a href="tel:988">Call or text 988</a> &middot; <a href="https://988lifeline.org" target="_blank">988lifeline.org</a><br>988 Suicide &amp; Crisis Lifeline</div>{% endif %}
</main></body></html>"""
RESPECT = '<p class="respect">🤝 Gotta be respectful. Messages are checked by AI. Disrespect: warning, then "don\'t do it again", then a suspension.</p>'

def page(body, severity=None, notice=None):
    me = current_user(); b = ban_until(me) if me else None
    return render_template_string(BASE, body=body, me=me, severity=severity, notice=notice or session.pop("notice", None),
                                  banned=fmt(b) if b else None)

def esc(s):
    from markupsafe import escape; return str(escape(s))

# ---------- Routes ----------
@app.route("/")
def home():
    h = ("<h2>Where do you want to talk?</h2>"
         "<a class='card' style='display:block' href='/personal'><b>Personal</b><p class='meta'>Anonymous support for soul, spirit and body, from light to heavy.</p></a>"
         "<a class='card' style='display:block' href='/local'><b>Local Insider</b><p class='meta'>People here are willing to help and give advice about your area, like a good restaurant or a place to avoid.</p></a>"
         "<a class='card' style='display:block' href='/quick'><b>Quick Advice</b><p class='meta'>Ask a quick question, get fast answers from others</p></a>"
         "<p class='meta'>Browse freely. Sign up to post, reply and rate. Other people only ever see your nickname, never your username.</p>")
    return page(h)

@app.route("/personal")
def personal():
    cat = request.args.get("category")
    h = "<h2>What's it about?</h2><div class='grid'>" + "".join(
        f"<a class='btn {'sel' if c==cat else ''}' href='/personal?category={c}'>{c}</a>" for c in CATEGORIES) + "</div>"
    if cat in CATEGORIES:
        h += "<h2>How heavy is it?</h2><div class='grid'>" + "".join(
            f"<a class='btn primary {s}' href='/lane/{s}/{cat}'>{LABEL[s]}</a>" for s in ["light", "mid", "heavy"]) + "</div>"
    h += "<p><a href='/'>&larr; Home</a></p>"
    return page(h)

@app.route("/quick")
def quick():
    rows = db().execute("""SELECT p.*,u.handle,(SELECT COUNT(*) FROM replies r WHERE r.post_id=p.id) n FROM posts p
        JOIN users u ON u.id=p.user_id WHERE p.severity='quick' ORDER BY p.id DESC""").fetchall()
    h = "<h2>Quick Advice</h2><p class='meta'>Ask a quick question, get fast answers from others</p><a class='btn primary' href='/quick/new'>+ New Question</a>"
    for p in rows:
        h += (f"<div class='card'><a href='/post/{p['id']}'><b>{esc(p['title'])}</b> {'<span class=tag>sample</span>' if p['sample'] else ''}"
              f"{'<p>' + esc(p['body'][:140]) + '</p>' if p['body'] else ''}<div class='meta'>{esc(p['handle'])} · {fmt(p['created'])} · {p['n']} answers</div></a></div>")
    if not rows: h += "<p class='meta'>No questions yet. Ask one.</p>"
    return page(h + "<p><a href='/'>&larr; Home</a></p>")

@app.route("/quick/new", methods=["GET", "POST"])
def new_question():
    me = current_user(); notice = None
    if not me: return need_login("Sign in to ask a question.")
    title = request.form.get("title", "").strip()[:200]; body = request.form.get("body", "").strip()[:500]
    if request.method == "POST":
        if ban_until(me): notice = "You're suspended and can't post right now."
        elif not title: notice = "Please write your question."
        else:
            notice = handle_text(title + "\n" + body)
            if not notice:
                pid = db().insert("INSERT INTO posts(user_id,severity,category,title,body,created) VALUES(?,'quick','quick',?,?,?)",
                                   (me["id"], title, body, datetime.now().isoformat(timespec="seconds")))
                db().commit(); return redirect(f"/post/{pid}")
            title = body = ""
    h = (f"<h2>New question</h2>{RESPECT}<form method='post'>"
         f"<input name='title' maxlength='200' placeholder='Your question' value='{esc(title)}' required autofocus>"
         f"<textarea name='body' maxlength='500' style='min-height:60px' placeholder='Short description (optional)'>{esc(body)}</textarea>"
         f"<button class='btn primary' type='submit'>Enter</button></form><p><a href='/quick'>&larr; Back</a></p>")
    return page(h, notice=notice)

@app.route("/local")
def local():
    if request.args.get("area") is not None:
        a = norm_area(request.args["area"])
        if a: return redirect(url_for("area", name=a))
    areas = [r[0] for r in db().execute("SELECT area, COUNT(*) n FROM posts WHERE area IS NOT NULL AND area!='' GROUP BY area ORDER BY n DESC LIMIT 30")]
    h = ("<h2>Local Insider</h2><p class='meta'>People here are willing to help and give advice about your area, like a good restaurant or a place to avoid.</p>"
         "<form method='get'><input name='area' placeholder='Enter your area, e.g. Lafayette' required autofocus>"
         "<button class='btn primary' type='submit'>Go</button></form>")
    if areas: h += "<h3>Areas</h3>" + "".join(f"<a class='btn' style='display:inline-block;margin:4px;padding:8px 14px' href='{url_for('area', name=a)}'>{esc(a)}</a>" for a in areas)
    return page(h + "<p><a href='/'>&larr; Home</a></p>")

SORTS = {"new": ("Newest", "p.id DESC"), "replies": ("Most replies", "n DESC, p.id DESC"),
         "active": ("Recently active", "COALESCE((SELECT MAX(created) FROM replies r WHERE r.post_id=p.id), p.created) DESC")}

@app.route("/local/<name>")
def area(name):
    a = norm_area(name)
    if a != name: return redirect(url_for("area", name=a, **request.args))
    q = request.args.get("q", "").strip(); sort = request.args.get("sort", "new")
    if sort not in SORTS: sort = "new"
    sql = """SELECT p.*,u.handle,(SELECT COUNT(*) FROM replies r WHERE r.post_id=p.id) n FROM posts p
             JOIN users u ON u.id=p.user_id WHERE p.area=?"""
    args = [a]
    if q:
        like = f"%{q}%"
        sql += f" AND (p.title {LIKE} ? OR p.body {LIKE} ? OR EXISTS(SELECT 1 FROM replies r WHERE r.post_id=p.id AND r.body {LIKE} ?))"
        args += [like, like, like]
    rows = db().execute(sql + " ORDER BY " + SORTS[sort][1], args).fetchall()
    u = url_for("area", name=a)
    h = (f"<h2>Local Insider › {esc(a)}</h2><a class='btn primary' href='{u}/new'>+ New Thread</a>"
         f"<form method='get' style='margin-top:10px'><input name='q' value='{esc(q)}' placeholder='Search threads and replies in {esc(a)}'>"
         f"<input type='hidden' name='sort' value='{sort}'><button class='btn' type='submit'>Search</button></form><p class='meta'>Sort: "
         + " · ".join(f"<b>{lbl}</b>" if k == sort else f"<a href='{u}?sort={k}&q={esc(q)}'>{lbl}</a>" for k, (lbl, _) in SORTS.items()) + "</p>")
    for p in rows:
        h += (f"<div class='card'><a href='/post/{p['id']}'><b>{esc(p['title'])}</b> {'<span class=tag>sample</span>' if p['sample'] else ''}"
              f"<p>{esc(p['body'][:140])}</p><div class='meta'>{esc(p['handle'])} · {fmt(p['created'])} · {p['n']} replies</div></a></div>")
    if not rows: h += f"<p class='meta'>{'No threads match your search.' if q else 'No threads yet. Start one.'}</p>"
    return page(h + "<p><a href='/local'>&larr; Areas</a></p>")

@app.route("/local/<name>/new", methods=["GET", "POST"])
def new_thread(name):
    a = norm_area(name)
    if not a: abort(404)
    me = current_user(); notice = None
    if not me: return need_login("Sign in to start a thread.")
    title = request.form.get("title", "").strip(); body = request.form.get("body", "").strip()
    if request.method == "POST":
        if ban_until(me): notice = "You're suspended and can't post right now."
        elif not title: notice = "Please add a title."
        else:
            notice = handle_text(title + "\n" + body)
            if not notice:
                pid = db().insert("INSERT INTO posts(user_id,severity,category,title,body,created,area) VALUES(?,'','',?,?,?,?)",
                                   (me["id"], title, body, datetime.now().isoformat(timespec="seconds"), a))
                db().commit(); return redirect(f"/post/{pid}")
            title = body = ""
    h = (f"<h2>New thread · {esc(a)}</h2>{RESPECT}<form method='post'>"
         f"<input name='title' placeholder='Title, e.g. Best coffee near downtown?' value='{esc(title)}' required autofocus>"
         f"<textarea name='body' placeholder='Description (optional)'>{esc(body)}</textarea>"
         f"<button class='btn primary' type='submit'>Enter</button></form><p><a href='{url_for('area', name=a)}'>&larr; Back</a></p>")
    return page(h, notice=notice)

def check_lane(s, c):
    if s not in SEVERITIES or c not in CATEGORIES: abort(404)

@app.route("/lane/<s>/<c>")
def lane(s, c):
    check_lane(s, c)
    rows = db().execute("""SELECT p.*,u.handle,(SELECT COUNT(*) FROM replies r WHERE r.post_id=p.id) n FROM posts p
        JOIN users u ON u.id=p.user_id WHERE severity=? AND category=? ORDER BY p.id DESC""", (s, c)).fetchall()
    h = f"<h2 style='text-transform:capitalize'>{c} &rsaquo; {LABEL[s]}</h2><a class='btn primary' href='/lane/{s}/{c}/new'>+ New Post</a>"
    for p in rows:
        h += (f"<div class='card'><a href='/post/{p['id']}'><b>{esc(p['title'])}</b> {'<span class=tag>sample</span>' if p['sample'] else ''}"
              f"<p>{esc(p['body'][:140])}</p><div class='meta'>{esc(p['handle'])} · {fmt(p['created'])} · {p['n']} replies</div></a></div>")
    if not rows: h += "<p class='meta'>No posts yet. Be the first.</p>"
    h += "<p><a href='/personal?category={c}'>&larr; Back</a></p>"
    return page(h, severity=s)

@app.route("/lane/<s>/<c>/new", methods=["GET", "POST"])
def new_post(s, c):
    check_lane(s, c); me = current_user(); notice = None
    if not me: return need_login("Sign in to write a post.")
    title = request.form.get("title", "").strip(); body = request.form.get("body", "").strip()
    if request.method == "POST":
        if ban_until(me): notice = "You're suspended and can't post right now."
        elif not title: notice = "Please add a title."
        else:
            notice = handle_text(title + "\n" + body)
            if not notice:
                pid = db().insert("INSERT INTO posts(user_id,severity,category,title,body,created) VALUES(?,?,?,?,?,?)",
                                   (me["id"], s, c, title, body, datetime.now().isoformat(timespec="seconds")))
                db().commit(); return redirect(f"/post/{pid}")
            title = body = ""
    h = (f"<h2 style='text-transform:capitalize'>New post · {c} › {LABEL[s]}</h2>{RESPECT}<form method='post'>"
         f"<input name='title' placeholder='What is on your mind?' value='{esc(title)}' required autofocus>"
         f"<textarea name='body' placeholder='Description (optional)'>{esc(body)}</textarea>"
         f"<button class='btn primary' type='submit'>Enter</button></form><p><a href='/lane/{s}/{c}'>&larr; Back</a></p>")
    return page(h, severity=s, notice=notice)

@app.route("/post/<int:pid>", methods=["GET", "POST"])
def post(pid):
    conn = db(); me = current_user()
    p = conn.execute("SELECT p.*,u.handle FROM posts p JOIN users u ON u.id=p.user_id WHERE p.id=?", (pid,)).fetchone()
    if not p: abort(404)
    if request.method == "POST":
        if not me: return need_login("Sign in to reply.")
        text = request.form.get("body", "").strip(); parent = request.form.get("parent_id") or None
        if parent:
            try:
                parent = int(parent)
                if not conn.execute("SELECT 1 FROM replies WHERE id=? AND post_id=?", (parent, pid)).fetchone(): parent = None
            except ValueError: parent = None
        if ban_until(me): session["notice"] = "You're suspended and can't reply right now."
        elif text:
            n = handle_text(text)
            if n: session["notice"] = n
            else:
                n_ = datetime.now().isoformat(timespec="seconds")
                conn.execute("INSERT INTO replies(post_id,parent_id,user_id,body,created) VALUES(?,?,?,?,?)",
                             (pid, parent, me["id"], text, n_))
                if parent:
                    pr = conn.execute("SELECT user_id FROM replies WHERE id=?", (parent,)).fetchone()
                    if pr and pr[0] != me["id"]:
                        conn.execute("INSERT INTO events(user_id,reply_id,kind,created) VALUES(?,?,'reply',?)", (me["id"], parent, n_))
                conn.commit()
        return redirect(f"/post/{pid}")
    if me: record_view(conn, me["id"], pid, request.cookies.get("tn_visit") or g.get("new_visit", ""))
    reps = conn.execute("SELECT r.*,u.handle FROM replies r JOIN users u ON u.id=r.user_id WHERE post_id=? ORDER BY r.id", (pid,)).fetchall()
    kids = {}
    mine = dict(conn.execute("SELECT reply_id, stars FROM ratings WHERE user_id=?", (me["id"],)).fetchall()) if me else {}
    score = {r["id"]: rank_score(conn, r["id"]) for r in reps}
    for r in sorted(reps, key=lambda r: -score[r["id"]]): kids.setdefault(r["parent_id"], []).append(r)
    def stars(r):
        if not me or r["user_id"] == me["id"]: return ""
        cur = mine.get(r["id"], 0)
        return (f"<form method='post' action='/rate/{r['id']}' class='stars'>" + "".join(
            f"<button name='stars' value='{i}' class='{'on' if i<=cur else ''}' title='{i} star'>★</button>" for i in range(1,6)) + "</form>")
    def form(parent=""):
        if not me: return ""
        return (f"<form method='post'><input type='hidden' name='parent_id' value='{parent}'>"
                f"<textarea name='body' placeholder='Write a kind reply...' required style='min-height:60px'></textarea>"
                f"<button class='btn primary' type='submit'>Reply</button></form>")
    def tree(parent):
        out = ""
        for r in kids.get(parent, []):
            out += (f"<div class='reply'><div class='meta'>{esc(r['handle'])} · {fmt(r['created'])} <span class='score'>· rank {score[r['id']]}</span></div><div>{esc(r['body'])}</div>{stars(r)}"
                    f"{'<details><summary>Reply</summary>' + form(r['id']) + '</details>' if me else ''}{tree(r['id'])}</div>")
        return out
    back = ("<a href='/quick'>&larr; Quick Advice</a>" if p["severity"] == "quick" else
            f"<a href='{url_for('area', name=p['area'])}'>&larr; Local Insider › {esc(p['area'])}</a>" if p["area"]
            else f"<a href='/lane/{p['severity']}/{p['category']}'>&larr; {p['category']} › {LABEL.get(p['severity'], '')}</a>")
    h = (f"<p>{back}</p>"
         f"<div class='card'><h2>{esc(p['title'])} {'<span class=tag>sample</span>' if p['sample'] else ''}</h2>"
         f"<p>{esc(p['body'])}</p><div class='meta'>{esc(p['handle'])} · {fmt(p['created'])}</div></div>"
         f"<h3>Replies</h3>{tree(None) or '<p class=meta>No replies yet.</p>'}<h3>Add a reply</h3>" + (RESPECT + form() if me else
         f"<p class='card'><a href='/login?next=/post/{pid}'><b>Sign in</b></a> or <a href='/signup?next=/post/{pid}'><b>sign up</b></a> to reply and rate answers. You can keep reading without an account.</p>"))
    return page(h, severity=p["severity"])

@app.route("/rate/<int:rid>", methods=["POST"])
def rate_reply(rid):
    conn = db(); me = current_user()
    r = conn.execute("SELECT post_id, user_id FROM replies WHERE id=?", (rid,)).fetchone()
    if not r: abort(404)
    if not me: return need_login("Sign in to rate answers.")
    try: st = int(request.form.get("stars", 0))
    except ValueError: st = 0
    if 1 <= st <= 5 and r[1] != me["id"]: rate(conn, me["id"], rid, st)
    return redirect(f"/post/{r[0]}")

@app.before_request
def visit_cookie():
    if not request.cookies.get("tn_visit"): g.new_visit = secrets.token_hex(8)

@app.after_request
def set_visit(resp):
    if g.get("new_visit"): resp.set_cookie("tn_visit", g.new_visit, httponly=True, samesite="Lax", secure=ON_RENDER)  # browser-session cookie
    return resp

# ---------- Auth pages ----------
def auth_form(kind, error="", username="", nickname="", nxt=""):
    signup = kind == "signup"
    h = (f"<h2>{'Create your account' if signup else 'Sign in'}</h2>"
         + (f"<div class='notice'>{esc(error)}</div>" if error else "")
         + "<form method='post' autocomplete='on'>"
         f"<input type='hidden' name='next' value='{esc(nxt)}'>"
         f"<input name='username' placeholder='Username (private, used to sign in)' value='{esc(username)}' required autofocus autocomplete='username' maxlength='30'>"
         + (f"<input name='nickname' placeholder='Public nickname (optional, leave blank for a random one)' value='{esc(nickname)}' maxlength='24'>"
            "<p class='meta'>Your nickname is the only name other people see. Your username is never shown.</p>" if signup else "")
         + f"<input name='password' type='password' placeholder='Password{' (8+ characters)' if signup else ''}' required autocomplete='{'new-password' if signup else 'current-password'}' maxlength='{MAX_PW}'>"
         + (f"<input name='password2' type='password' placeholder='Repeat password' required autocomplete='new-password' maxlength='{MAX_PW}'>" if signup else "")
         + f"<button class='btn primary' type='submit'>{'Sign up' if signup else 'Sign in'}</button></form>"
         + (f"<p class='meta'>Already have an account? <a href='/login?next={esc(url_for_quote(nxt))}'>Sign in</a></p>" if signup else
            f"<p class='meta'>New here? <a href='/signup?next={esc(url_for_quote(nxt))}'>Create an account</a></p>")
         + "<p><a href='/'>&larr; Home</a></p>")
    return page(h)

@app.route("/signup", methods=["GET", "POST"])
def signup():
    nxt = safe_next(request.values.get("next", ""))
    if current_user(): return redirect(nxt)
    if request.method == "GET": return auth_form("signup", nxt=nxt)
    conn = db(); f = request.form
    if attempts(conn, "signup:" + client_ip(), 24 * 60) >= SIGNUPS_PER_IP_PER_DAY:
        return auth_form("signup", "Too many accounts were created from this network today. Please try again tomorrow.", nxt=nxt), 429
    if f.get("password") != f.get("password2"):
        return auth_form("signup", "The two passwords don't match.", f.get("username", ""), f.get("nickname", ""), nxt)
    uid, err = create_user(conn, f.get("username"), f.get("password", ""), f.get("nickname"))
    if err: return auth_form("signup", err, f.get("username", ""), f.get("nickname", ""), nxt)
    note_attempt(conn, "signup:" + client_ip())
    sign_in(uid); session["notice"] = "Welcome to Talk Now! You're signed in."
    return redirect(nxt)

@app.route("/login", methods=["GET", "POST"])
def login():
    nxt = safe_next(request.values.get("next", ""))
    if current_user(): return redirect(nxt)
    if request.method == "GET": return auth_form("login", nxt=nxt)
    conn = db(); username = (request.form.get("username") or "").strip(); ulc = username.lower()
    if login_locked(conn, ulc, client_ip()):
        return auth_form("login", f"Too many failed attempts. Please wait {LOGIN_WINDOW_MIN} minutes and try again.", username, nxt=nxt), 429
    u = check_login(conn, username, request.form.get("password", ""))
    if not u:
        note_attempt(conn, "u:" + ulc); note_attempt(conn, "ip:" + client_ip())
        return auth_form("login", "Wrong username or password.", username, nxt=nxt), 401
    conn.execute("DELETE FROM login_attempts WHERE key=?", ("u:" + ulc,)); conn.commit()
    sign_in(u["id"])
    return redirect(nxt)

@app.route("/logout", methods=["POST"])
def logout():
    session.clear(); return redirect("/")

# ---------- My Activity ----------
def section_of(p):
    if p["severity"] == "quick": return "Quick Advice"
    return "Local Insider" if p["area"] else "Personal"

def where_label(p):
    if p["severity"] == "quick": return "Quick Advice"
    if p["area"]: return f"Local Insider › {p['area']}"
    return f"Personal › {p['category']} › {LABEL.get(p['severity'], '')}"

@app.route("/me")
def my_activity():
    me = current_user()
    if not me: return need_login("Sign in to see your activity.")
    conn = db()
    posts = conn.execute("""SELECT p.*,(SELECT COUNT(*) FROM replies r WHERE r.post_id=p.id) n FROM posts p
                            WHERE p.user_id=? ORDER BY p.id DESC""", (me["id"],)).fetchall()
    reps = conn.execute("""SELECT r.*,p.title,p.severity,p.category,p.area FROM replies r JOIN posts p ON p.id=r.post_id
                           WHERE r.user_id=? ORDER BY r.id DESC""", (me["id"],)).fetchall()
    b = ban_until(me)
    h = (f"<h2>My Activity</h2><div class='card'><b>{esc(me['handle'])}</b> <span class='meta'>(your public nickname)</span>"
         f"<div class='meta'>Signed in as <b>{esc(me['username'])}</b> (private) · Strikes: {me['total_strikes']}"
         f"{' · Suspended until ' + esc(fmt(b)) if b else ''}</div></div>")
    for sec in ("Personal", "Local Insider", "Quick Advice"):
        sp = [p for p in posts if section_of(p) == sec]; sr = [r for r in reps if section_of(r) == sec]
        h += f"<h3>{sec}</h3>"
        noun = {"Personal": "Posts", "Local Insider": "Threads", "Quick Advice": "Questions"}[sec]
        h += f"<p class='meta'><b>My {noun.lower()}</b> ({len(sp)})</p>"
        for p in sp:
            h += (f"<div class='card'><a href='/post/{p['id']}'><b>{esc(p['title'])}</b>"
                  f"<div class='meta'>{esc(where_label(p))} · {fmt(p['created'])} · {p['n']} replies</div></a></div>")
        if not sp: h += "<p class='meta'>None yet.</p>"
        h += f"<p class='meta'><b>My replies</b> ({len(sr)})</p>"
        for r in sr:
            h += (f"<div class='card'><a href='/post/{r['post_id']}'><div>{esc(r['body'][:200])}</div>"
                  f"<div class='meta'>on “{esc(r['title'])}” · {esc(where_label(r))} · {fmt(r['created'])}</div></a></div>")
        if not sr: h += "<p class='meta'>None yet.</p>"
    return page(h + "<p><a href='/'>&larr; Home</a></p>")

with app.app_context():
    _c = connect()
    try: init_db(_c)
    finally: _c.close()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5050)))
