import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse

COOKIE = "rsvp_session"
SESSION_SECONDS = 7 * 24 * 3600
PBKDF2_ROUNDS = 240_000
MAX_FAILS, LOCK_SECONDS = 5, 300
WRONG = "Wrong credentials"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Routes Sarvam (not a person) calls. Each one checks its own token.
PUBLIC_PATHS = {
    "/login", "/register", "/logout",
    "/api/sarvam/webhook", "/api/sarvam/inbound-context", "/api/sarvam/inbound-webhook",
    "/api/sarvam/call-instructions", "/api/sarvam/contact-context",
}

_lock = threading.Lock()
_fails = {}


def _data_dir():
    return Path(os.getenv("RSVP_DATA_DIR", "").strip() or (Path(__file__).resolve().parent / "data"))


def _users_file():
    return _data_dir() / "users.json"


def _load_users():
    try:
        return json.loads(_users_file().read_text(encoding="utf-8")).get("users", [])
    except (OSError, ValueError):
        return []


def _save_users(users):
    path = _users_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"users": users}, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _secret():
    env = os.getenv("SESSION_SECRET", "").strip()
    if env:
        return env.encode()
    path = _data_dir() / "session.key"
    try:
        return path.read_text().strip().encode()
    except OSError:
        path.parent.mkdir(parents=True, exist_ok=True)
        key = secrets.token_hex(32)
        path.write_text(key)
        return key.encode()


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)
    return f"pbkdf2${PBKDF2_ROUNDS}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password, stored):
    try:
        _, rounds, salt, digest = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), base64.b64decode(salt), int(rounds))
        return hmac.compare_digest(calc, base64.b64decode(digest))
    except Exception:
        return False


_DUMMY_HASH = hash_password("not-a-real-password")


def phone_digits(text):
    return re.sub(r"\D", "", str(text or ""))


def same_phone(a, b):
    a, b = phone_digits(a), phone_digits(b)
    if not a or not b:
        return False
    return a[-10:] == b[-10:] if len(a) >= 10 and len(b) >= 10 else a == b


def find_user(identifier):
    identifier = str(identifier or "").strip()
    for user in _load_users():
        if "@" in identifier:
            if user.get("email") and user["email"] == identifier.lower():
                return user
        elif same_phone(user.get("phone"), identifier):
            return user
    return None


def make_cookie(uid):
    payload = base64.urlsafe_b64encode(json.dumps({"u": uid, "e": int(time.time()) + SESSION_SECONDS}).encode()).decode()
    sig = hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def current_user(request):
    raw = request.cookies.get(COOKIE, "")
    try:
        payload, sig = raw.rsplit(".", 1)
        good = hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, good):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload.encode()))
        if data["e"] < time.time():
            return None
        return next((u for u in _load_users() if u["id"] == data["u"]), None)
    except Exception:
        return None


def _locked(identifier):
    now = time.time()
    with _lock:
        recent = [t for t in _fails.get(identifier, []) if now - t < LOCK_SECONDS]
        _fails[identifier] = recent
        return len(recent) >= MAX_FAILS


def _note_fail(identifier):
    with _lock:
        _fails.setdefault(identifier, []).append(time.time())


def _is_https(request):
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").lower().startswith("https")


def _set_cookie(response, request, uid):
    response.set_cookie(COOKIE, make_cookie(uid), max_age=SESSION_SECONDS, httponly=True, samesite="lax",
                        secure=_is_https(request), path="/")


def registration_open():
    # Open to everyone by default. Put ALLOW_REGISTRATION=false in .env to close it.
    return os.getenv("ALLOW_REGISTRATION", "").strip().lower() not in {"0", "false", "no"}


def validate_registration(email, phone, password, confirm):
    """Returns (error, cleaned_email, cleaned_phone)."""
    email = str(email or "").strip().lower()
    phone = str(phone or "").strip()
    if not email and not phone:
        return "Enter at least one of Email or Phone number.", "", ""
    if email and (len(email) > 254 or not EMAIL_RE.match(email)):
        return "That email address does not look right.", "", ""
    if phone and not 7 <= len(phone_digits(phone)) <= 15:
        return "That phone number does not look right (7 to 15 digits).", "", ""
    if len(password or "") < 8:
        return "Password must be at least 8 characters.", "", ""
    if len(password) > 128:
        return "Password is too long (128 characters at most).", "", ""
    if password != confirm:
        return "Password and Confirm Password do not match.", "", ""
    return "", email, phone


def register_auth(app, templates):
    def page(request, name, status=200, **ctx):
        return templates.TemplateResponse(request=request, name=name, context=ctx, status_code=status)

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        if os.getenv("RSVP_AUTH_DISABLED", "").strip() == "1" or request.url.path in PUBLIC_PATHS:
            return await call_next(request)
        if current_user(request):
            return await call_next(request)
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": "Not logged in"}, status_code=401)
        return RedirectResponse("/login", status_code=303)

    @app.get("/login")
    async def login_page(request: Request):
        if current_user(request):
            return RedirectResponse("/", status_code=303)
        return page(request, "login.html", error="", identifier="", can_register=True)

    @app.post("/login")
    async def login_submit(request: Request):
        form = await request.form()
        identifier = str(form.get("identifier", "")).strip()[:254]
        password = str(form.get("password", ""))[:256]
        key = identifier.lower()
        if _locked(key):
            return page(request, "login.html", 429, error="Too many wrong attempts. Try again in a few minutes.",
                        identifier=identifier, can_register=True)
        user = find_user(identifier)
        ok = verify_password(password, user["password_hash"] if user else _DUMMY_HASH) and bool(user)
        if not ok:
            _note_fail(key)
            return page(request, "login.html", 401, error=WRONG, identifier=identifier, can_register=True)
        with _lock:
            _fails.pop(key, None)
        response = RedirectResponse("/", status_code=303)
        _set_cookie(response, request, user["id"])
        return response

    @app.get("/register")
    async def register_page(request: Request):
        if current_user(request):
            return RedirectResponse("/", status_code=303)
        return page(request, "register.html", error="", email="", phone="", open=registration_open())

    @app.post("/register")
    async def register_submit(request: Request):
        form = await request.form()
        email, phone = str(form.get("email", "")), str(form.get("phone", ""))
        if not registration_open():
            return page(request, "register.html", 403, error="Registration is closed. Ask the site owner for an account.",
                        email=email, phone=phone, open=False)
        error, email_c, phone_c = validate_registration(email, phone, str(form.get("password", "")),
                                                        str(form.get("confirm_password", "")))
        if error:
            return page(request, "register.html", 400, error=error, email=email, phone=phone, open=True)
        with _lock:
            users = _load_users()
            for u in users:
                if (email_c and u.get("email") == email_c) or (phone_c and same_phone(u.get("phone"), phone_c)):
                    return page(request, "register.html", 409, error="An account with this email or phone number already exists.",
                                email=email, phone=phone, open=True)
            user = {"id": secrets.token_hex(8), "email": email_c, "phone": phone_c,
                    "password_hash": hash_password(str(form.get("password", ""))),
                    "created": time.strftime("%Y-%m-%d %H:%M:%S")}
            users.append(user)
            _save_users(users)
        response = RedirectResponse("/", status_code=303)
        _set_cookie(response, request, user["id"])
        return response

    @app.post("/logout")
    async def logout():
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, path="/")
        return response