"""Account tests: signup, login, wrong password, hashed storage, duplicates, nicknames/anonymity, guests read-only,
My Activity, ban follows the account, rate limiting, idempotent seeding."""
import os, re
import testsupport as T; T.fresh()
import app as A

PW = T.PASSWORD
def text(r): return r.data.decode()
def form(c, path, **kw): return c.post(path, data=kw)

# --- guests: can read, cannot write
g = A.app.test_client()
for path in ("/", "/personal", "/lane/mid/spirit", "/local/Lafayette", "/quick"): assert g.get(path).status_code == 200, path
assert b"Sign in" in g.get("/").data and b"Sign up" in g.get("/").data and b"Sign out" not in g.get("/").data
for path in ("/lane/mid/spirit/new", "/local/Lafayette/new", "/quick/new", "/me"):
    r = g.get(path); assert r.status_code == 302 and "/login" in r.headers["Location"], path
before = A.connect().execute("SELECT COUNT(*) FROM posts").fetchone()[0]
for path, d in (("/lane/mid/spirit/new", {"title": "x"}), ("/quick/new", {"title": "x"}), ("/local/Lafayette/new", {"title": "x"})):
    r = g.post(path, data=d); assert r.status_code == 302 and "/login" in r.headers["Location"], path
assert A.connect().execute("SELECT COUNT(*) FROM posts").fetchone()[0] == before, "guest must not create posts"
sample_pid = A.connect().execute("SELECT id FROM posts WHERE title LIKE 'How do I fall asleep%'").fetchone()[0]
h = g.get(f"/post/{sample_pid}").data; assert b"to reply and rate" in h and b"<textarea" not in h
assert g.post(f"/post/{sample_pid}", data={"body": "hi"}).headers["Location"].startswith("/login")
rid = A.connect().execute("SELECT id FROM replies LIMIT 1").fetchone()[0]
assert g.post(f"/rate/{rid}", data={"stars": "5"}).headers["Location"].startswith("/login")
# guest browsing creates no users
assert A.connect().execute("SELECT COUNT(*) FROM users WHERE password_hash IS NULL").fetchone()[0] == 1  # only the sample user

# --- signup validation
c = A.app.test_client()
def signup(client, **kw):
    d = {"username": "", "nickname": "", "password": PW, "password2": PW}; d.update(kw); return client.post("/signup", data=d)
assert b"3-30" in signup(c, username="ab").data
assert b"3-30" in signup(c, username="bad name!").data
assert b"8-128" in signup(c, username="carol", password="short", password2="short").data
assert b"don&#39;t match" in signup(c, username="carol", password2="different pw 99").data
assert b"different from your username" in signup(c, username="carol", nickname="Carol").data
assert b"kinder nickname" in signup(c, username="carol", nickname="stupid loser").data
assert b"2-24" in signup(c, username="carol", nickname="x").data

# --- signup success, hashed storage, case-insensitive uniqueness
r = signup(c, username="Alice_W", nickname="Lantern Lady"); assert r.status_code == 302
row = A.connect().execute("SELECT * FROM users WHERE username='alice_w'").fetchone()
assert row and row["handle"] == "Lantern Lady" and row["username"] == "alice_w"
assert row["password_hash"] != PW and PW not in row["password_hash"] and row["password_hash"].startswith(("scrypt:", "pbkdf2:"))
assert A.check_password_hash(row["password_hash"], PW)
h = c.get("/").data; assert b"Lantern Lady" in h and b"Sign out" in h and b"alice_w" not in h
d = A.app.test_client()
assert b"already taken" in signup(d, username="ALICE_w").data              # duplicate username, different case
assert b"already taken" in signup(d, username="alice2", nickname="lantern lady").data   # duplicate nickname, any case
assert b"already taken" in signup(d, username="alice2", nickname="TalkNow-Sample").data
assert A.connect().execute("SELECT COUNT(*) FROM users WHERE username IS NOT NULL").fetchone()[0] == 1
# auto-generated nickname in the original style
e = A.app.test_client(); signup(e, username="bob99")
nick = A.connect().execute("SELECT handle FROM users WHERE username='bob99'").fetchone()[0]
assert re.fullmatch(r"[A-Z][a-z]+[A-Z][a-z]+\d{3}", nick), nick

# --- login / wrong password / logout
l = A.app.test_client()
r = l.post("/login", data={"username": "alice_w", "password": "wrong password"}); assert r.status_code == 401 and b"Wrong username or password" in r.data
r = l.post("/login", data={"username": "nobody", "password": PW}); assert r.status_code == 401 and b"Wrong username or password" in r.data  # same message
assert b"Sign in" in l.get("/").data
r = l.post("/login", data={"username": "ALICE_W", "password": PW}); assert r.status_code == 302     # case-insensitive username
assert b"Lantern Lady" in l.get("/").data
assert l.get("/login").status_code == 302                  # already signed in
r = l.post("/logout"); assert r.status_code == 302
assert b"Sign in" in l.get("/").data and l.get("/me").status_code == 302
assert l.post("/login?next=//evil.com", data={"username": "alice_w", "password": PW}).headers["Location"] == "/"   # no open redirect
l.post("/logout")
assert l.post("/login", data={"username": "alice_w", "password": PW, "next": "/quick"}).headers["Location"] == "/quick"
assert A.app.test_client().post("/signup", data={"username": "x1x", "password": PW, "password2": PW},
                                headers={"Origin": "https://evil.example"}).status_code == 403   # cross-site POST refused

# --- others only see the nickname (never the username)
alice = c
r = form(alice, "/quick/new", title="Best way to remove a coffee stain?", body="")
pid = int(r.headers["Location"].rsplit("/", 1)[1])
form(e, f"/post/{pid}", body="Cold water and dish soap", parent_id="")
for client in (g, e):
    h = text(client.get(f"/post/{pid}")); assert "Lantern Lady" in h and "alice_w" not in h and "Alice_W" not in h
    for page in ("/quick", "/lane/mid/spirit", "/local"): assert "alice_w" not in text(client.get(page))
assert "bob99" not in text(g.get(f"/post/{pid}")) and nick in text(g.get(f"/post/{pid}"))

# --- My Activity across all three sections
form(alice, "/lane/heavy/soul/new", title="A heavy one", body="details")
form(alice, "/local/Lafayette/new", title="Best po-boy?", body="")
r = form(alice, "/local/Lafayette/new", title="Parking downtown?", body=""); lp = int(r.headers["Location"].rsplit("/", 1)[1])
form(e, f"/post/{lp}", body="Garage on Jefferson is cheap")
form(alice, f"/post/{sample_pid}", body="Try a fan and a dark room")
form(alice, f"/post/{lp}", body="Thanks!")
h = text(alice.get("/me"))
for needle in ("My Activity", "A heavy one", "Best po-boy?", "Parking downtown?", "Best way to remove a coffee stain?",
               "Try a fan and a dark room", "Thanks!", "Lantern Lady", "alice_w", "Personal › soul › Heavy", "Local Insider › Lafayette", "Quick Advice"):
    assert needle in h, needle
assert "Garage on Jefferson" not in h and "Cold water" not in h        # other people's replies are not mine
assert "How do I fall asleep faster?" in h                             # reply is listed under the question it answered
hb = text(e.get("/me")); assert "A heavy one" not in hb and "Cold water and dish soap" in hb
assert h.index("<h3>Personal</h3>") < h.index("<h3>Local Insider</h3>") < h.index("<h3>Quick Advice</h3>")
assert "Quick Advice" in text(alice.get("/")) and b"988" not in alice.get("/me").data

# --- ratings need an account and still work
rid = int(re.search(rb"/rate/(\d+)", alice.get(f"/post/{pid}").data).group(1))
assert alice.post(f"/rate/{rid}", data={"stars": "5"}).status_code == 302 and b"class='on'" in alice.get(f"/post/{pid}").data

# --- strikes/bans attach to the account: cookie clearing or re-login does not dodge them
f = A.app.test_client(); signup(f, username="rude1", nickname="Rowdy Rob")
assert b"Warning" in form(f, "/quick/new", title="you idiot").data
assert b"again" in form(f, "/quick/new", title="dumb question loser").data
assert b"suspended for 3 days" in form(f, "/quick/new", title="stupid").data
f.post("/logout"); f.delete_cookie("tn_visit"); f.delete_cookie("session")
assert b"Sign in" in f.get("/").data                                           # fresh, cookie-less browser
assert f.post("/login", data={"username": "rude1", "password": PW}).status_code == 302
assert b"suspended" in f.get("/").data
assert b"suspended" in form(f, "/quick/new", title="Is it raining?").data       # still banned after logout/login
form(f, f"/post/{pid}", body="can I reply?", parent_id="")
assert A.connect().execute("SELECT COUNT(*) FROM replies WHERE body='can I reply?'").fetchone()[0] == 0   # banned: no replies either

u = A.connect().execute("SELECT total_strikes, ban_until FROM users WHERE username='rude1'").fetchone(); assert u[0] == 3 and u[1]
assert b"Rowdy Rob" in f.get("/me").data and b"Suspended until" in f.get("/me").data
other = A.connect().execute("SELECT total_strikes FROM users WHERE username='alice_w'").fetchone(); assert other[0] == 0  # others unaffected
assert form(alice, "/quick/new", title="Still fine?").status_code == 302

# --- login rate limiting: 5 wrong passwords lock that username (even the right password) for the window
v = A.app.test_client(); signup(v, username="victim1"); v.post("/logout")
for i in range(5): assert A.app.test_client().post("/login", data={"username": "victim1", "password": f"nope-{i}"}).status_code == 401
r = A.app.test_client().post("/login", data={"username": "victim1", "password": PW}); assert r.status_code == 429 and b"Too many" in r.data
assert A.app.test_client().post("/login", data={"username": "alice_w", "password": PW}).status_code == 302   # other accounts unaffected
conn = A.connect(); conn.execute("DELETE FROM login_attempts WHERE key=?", ("u:victim1",)); conn.commit()
assert A.app.test_client().post("/login", data={"username": "victim1", "password": PW}).status_code == 302   # window clears

# --- signup throttle per IP
conn = A.connect(); n = A.attempts(conn, "signup:127.0.0.1", 24 * 60)
for i in range(A.SIGNUPS_PER_IP_PER_DAY - n): signup(A.app.test_client(), username=f"fill{i}")
r = signup(A.app.test_client(), username="onemore"); assert r.status_code == 429

# --- seeding / init is idempotent (also what happens when Render restarts or several workers start)
conn = A.connect()
cnt = lambda: [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("users", "posts", "replies")]
A.init_db(conn); a1 = cnt(); A.init_db(conn); A.init_db(conn); assert cnt() == a1
assert conn.execute("SELECT COUNT(*) FROM posts WHERE sample=1").fetchone()[0] == 8
assert conn.execute("SELECT COUNT(*) FROM users WHERE handle='TalkNow-Sample'").fetchone()[0] == 1
assert not A.check_login(conn, "TalkNow-Sample", ""), "sample user can't be signed in to"
print("ALL ACCOUNT TESTS PASSED")
