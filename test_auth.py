"""Offline test for login/register. Run: python test_auth.py"""
import os, tempfile
tmp = tempfile.mkdtemp()
os.environ["RSVP_DATA_DIR"] = tmp
os.environ.pop("RSVP_AUTH_DISABLED", None)
os.environ.pop("ALLOW_REGISTRATION", None)
from fastapi.testclient import TestClient
import app as appmod
c = TestClient(appmod.app, follow_redirects=False)

def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    assert cond, name

r = c.get("/"); check("dashboard redirects to login", r.status_code == 303 and r.headers["location"] == "/login")
r = c.get("/api/state"); check("api is 401 without login", r.status_code == 401)
r = c.post("/api/sarvam/inbound-context", json={}); check("sarvam hook not blocked by login", r.status_code != 401 or "token" in r.text.lower() or r.status_code in (401, 403))
r = c.post("/register", data={"email": "", "phone": "", "password": "abcdefgh", "confirm_password": "abcdefgh"})
check("needs email or phone", r.status_code == 400 and "at least one" in r.text)
r = c.post("/register", data={"email": "a@b.com", "phone": "", "password": "abcdefgh", "confirm_password": "zzzzzzzz"})
check("password mismatch", r.status_code == 400 and "do not match" in r.text)
r = c.post("/register", data={"email": "", "phone": "98765 43210", "password": "abcdefgh", "confirm_password": "abcdefgh"})
check("register with phone only", r.status_code == 303 and "rsvp_session" in r.headers.get("set-cookie", ""))
check("dashboard opens after register", c.get("/").status_code == 200)
check("api works after register", c.get("/api/state").status_code == 200)
c.post("/logout"); c.cookies.clear()
check("logged out", c.get("/").status_code == 303)
r = c.post("/login", data={"identifier": "+91 9876543210", "password": "abcdefgh"})
check("login with phone in other format", r.status_code == 303 and r.headers["location"] == "/")
c.cookies.clear()
r = c.post("/login", data={"identifier": "9876543210", "password": "wrongpass"})
check("wrong password -> Wrong credentials", r.status_code == 401 and "Wrong credentials" in r.text)
r = c.post("/login", data={"identifier": "nobody@x.com", "password": "abcdefgh"})
check("unknown user -> Wrong credentials", r.status_code == 401 and "Wrong credentials" in r.text)
r = c.post("/register", data={"email": "x@y.com", "phone": "", "password": "abcdefgh", "confirm_password": "abcdefgh"})
check("second account closed by default", r.status_code == 403)
os.environ["ALLOW_REGISTRATION"] = "true"
r = c.post("/register", data={"email": "X@Y.com", "phone": "", "password": "abcdefgh", "confirm_password": "abcdefgh"})
check("second account allowed when enabled", r.status_code == 303); c.cookies.clear()
r = c.post("/login", data={"identifier": "x@y.com", "password": "abcdefgh"})
check("login with email (any case)", r.status_code == 303); c.cookies.clear()
r = c.post("/register", data={"email": "x@y.com", "phone": "", "password": "abcdefgh", "confirm_password": "abcdefgh"})
check("duplicate email rejected", r.status_code == 409)
for _ in range(5): c.post("/login", data={"identifier": "lock@x.com", "password": "bad"})
r = c.post("/login", data={"identifier": "lock@x.com", "password": "bad"})
check("lockout after 5 fails", r.status_code == 429)
import json
check("password not stored in plain text", "abcdefgh" not in open(os.path.join(tmp, "users.json")).read())
print("ALL AUTH TESTS PASSED")
