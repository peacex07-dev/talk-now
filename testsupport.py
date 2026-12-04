"""Shared test setup. Call fresh() BEFORE `import app`.
Without DATABASE_URL: a temp SQLite file. With DATABASE_URL (a throwaway Postgres!): the public schema is wiped."""
import os, tempfile

def fresh():
    os.environ.pop("OPENAI_API_KEY", None)
    if os.environ.get("DATABASE_URL"):
        import psycopg2
        c = psycopg2.connect(os.environ["DATABASE_URL"]); c.autocommit = True
        c.cursor().execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public"); c.close()
    else:
        os.environ["TALKNOW_DB"] = tempfile.mktemp(suffix=".db")

PASSWORD = "correct horse 1"

def new_client(A, username, nickname="", password=PASSWORD):
    """A test client signed up (and signed in) as `username`."""
    c = A.app.test_client()
    r = c.post("/signup", data={"username": username, "nickname": nickname, "password": password, "password2": password})
    assert r.status_code == 302, r.data
    return c
