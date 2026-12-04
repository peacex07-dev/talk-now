# Talk Now — web prototype
Mobile-friendly support forum with user accounts and public nicknames. Flask, plain HTML/CSS. SQLite locally, Postgres when `DATABASE_URL` is set.

## Run
    pip install -r requirements.txt
    cd /workspace/talk-now/app
    python3 app.py            # http://localhost:5050
    OPENAI_API_KEY=sk-... python3 app.py   # optional: use OpenAI moderation instead of local word list
Tests: `./run_tests.sh` (SQLite). Against Postgres: `DATABASE_URL=postgresql://... ./run_tests.sh` (use a throwaway database: the tests wipe the `public` schema). Reset local data: delete `talknow.db` (samples are re-seeded; seeding is idempotent).

## Features
- **Accounts**: sign up / sign in / sign out at `/signup`, `/login`, `/logout`. Username (private, unique, case-insensitive, 3-30 chars) + password (8-128 chars), hashed with `werkzeug.security` (scrypt). Signed Flask session cookie (30 days, HttpOnly, SameSite=Lax, Secure on Render).
- **Public nickname**: chosen at signup, or auto-generated in the old style (e.g. KindRiver412) if left blank. Unique case-insensitively, moderated, must differ from the username. Everywhere in the app other people see only the nickname; the username appears only on your own My Activity page.
- **Guests are read-only**: anyone can browse every section without an account; posting, replying and rating require sign-in. (Guest posting was deliberately not kept: strikes and bans attach to accounts, so anonymous posting would bring back the clear-your-cookies ban dodge.)
- **My Activity** (`/me`): your posts / threads / questions and your replies, grouped under Personal, Local Insider and Quick Advice, plus your strike count and any suspension.
- **Strikes and bans live on the account**, so logging out, clearing cookies or switching devices doesn't lift a ban. (Making a brand-new account is still possible; new accounts are limited to 5 per IP per day.)
- **Login rate limiting**: 5 failed attempts per username, or 20 per IP, in 15 minutes locks sign-in for the rest of the window (stored in the DB, so it works across workers). POSTs whose `Origin` header is another site are refused.
- Home: choose **Personal**, **Local Insider** or **Quick Advice**.
- Quick Advice: one feed of short questions (newest first), New Question (question + optional short description, Enter creates); replies, stars, rank, revisits, moderation and strikes as elsewhere. 2 sample questions seeded.
- Personal: pick soul / spirit / body, then Light / Medium / Heavy -> lane of posts + New Post button.
- Local Insider: enter an area (case/whitespace normalized, e.g. "  laFAYette " -> Lafayette) or tap an existing area.
  Area page: threads (sort Newest / Most replies / Recently active), New Thread (title + description, Enter creates),
  and search across thread titles, descriptions and replies in that area. Replies, stars, rank score, revisit tracking,
  anonymity, moderation and strikes work the same as Personal. Sample Lafayette threads are seeded.
- New post: title, description underneath, Enter creates the post. Respect reminder on forms.
- Post page: threaded replies (reply to post or to any reply).
- Heavy screens: 988 Suicide & Crisis Lifeline footer (tel:988, 988lifeline.org).
- Moderation `moderate(text)`: OpenAI omni-moderation if OPENAI_API_KEY set (self-harm disclosures not punished), else local insult/profanity list.
- Strike ladder (flagged content is blocked, strikes are per account): warning, "don't do it again", 3-day ban; after a ban: warning, then ban doubling (6, 12, 24...). Stored on the account in `users` (cycle_strikes, last_ban_days, ban_until). Banned users see the end time and can only read.
- Sample posts tagged "sample".

## Answer ratings & rank score
- Each signed-in user can give any reply (not their own) 1-5 stars; one rating per user per reply, changeable (latest counts).
- Events table logs `reply` (someone replied to an answer) and `revisit` (user reopened a post >= REVISIT_GAP_MIN=30 min
  after last view, or in a new browser session via `tn_visit` cookie; refreshes inside the gap are ignored).
- Replies are sorted by rank score (shown subtly as "rank N").

Formula (constants at top of the Ranking section in app.py), with s = (stars-3)/2 in [-1, 1]:

    decay = 1 / (1 + age_hours / EARLY_DECAY_H)
    score = W_EARLY_RATING   * sum(s of ratings given < LATE_AFTER_H after the answer) * decay
          + W_LATE_RATING    * sum(s of ratings given >= LATE_AFTER_H after the answer)
          + W_REVISIT        * revisit_events
          + W_FOLLOWUP_REPLY * reply_events

Defaults: W_EARLY_RATING=1.0, W_LATE_RATING=3.0, W_REVISIT=1.5, W_FOLLOWUP_REPLY=2.0, LATE_AFTER_H=24, EARLY_DECAY_H=24.
Early stars fade as the thread ages; lasting engagement keeps an answer on top.

## Database
One code path for both databases (thin helper in `app.py`: SQL is written with `?` placeholders; `Conn.insert()` returns the new id). Tables are created on startup (`init_db`) and sample posts are seeded only if missing, so restarts and several gunicorn workers starting at once are safe (a Postgres advisory lock serializes startup). An older pre-accounts `talknow.db` is upgraded in place (adds `username`, `password_hash`); posts from the old cookie-only users stay but nobody can sign in as them.
- `DATABASE_URL` set -> Postgres via `psycopg2-binary`. Not set -> SQLite file `talknow.db` (or `TALKNOW_DB`).

## Deploy on Render (free web service)
Render's free disk is wiped on every restart/deploy, so accounts and posts must live in an outside Postgres. Use a free Neon database (https://neon.tech; Render's own free Postgres expires after 30 days).

Environment variables to set on the Render service:

| Variable | Value |
|---|---|
| `DATABASE_URL` | Neon connection string, e.g. `postgresql://USER:PASSWORD@ep-xxxx.REGION.aws.neon.tech/neondb?sslmode=require` (copy from the Neon dashboard, "Connection string") |
| `SECRET_KEY` | a long random string, e.g. `python3 -c "import secrets; print(secrets.token_hex(32))"`. Keep it stable: changing it signs everyone out. |
| `OPENAI_API_KEY` | optional, stronger AI moderation |

Build command `pip install -r requirements.txt`, start command `gunicorn app:app`. Render sets `RENDER=true` automatically, which turns on secure cookies and the proxy-aware client IP. Without `SECRET_KEY` on Render the app still starts but uses a random key per process, so sign-ins won't persist (a warning is logged).
