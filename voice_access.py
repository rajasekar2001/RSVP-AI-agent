"""Account settings and permissions for the main FastAPI application."""
import json
import os
import threading
import auth
from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse
from jinja2 import ChoiceLoader, DictLoader

_lock = threading.RLock()


def _settings_path():
    return auth._data_dir() / "vaani_preferences.json"


def _load_users():
    path = _settings_path()
    prefs = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    return [dict(id=u["id"], email=u.get("email"), phone=u.get("phone"),
                 **prefs.get(u["id"], {})) for u in auth._load_users()]


def _save_users(users):
    path = _settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    data = {u["id"]: {k:u[k] for k in ("role","theme","density") if k in u} for u in users}
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def install(app, templates, public_state):
    register_settings(app, templates, public_state)

    @app.middleware("http")
    async def permissions(request: Request, call_next):
        path = request.url.path
        if path in auth.PUBLIC_PATHS or path.startswith("/static/"):
            return await call_next(request)
        user = auth.current_user(request)
        if not user:
            if path.startswith("/api/") or request.method != "GET":
                return JSONResponse({"detail":"Login required"}, status_code=401)
            return RedirectResponse("/login", status_code=303)
        member = next((u for u in _load_users() if u["id"] == user["id"]), None)
        if not member:
            return JSONResponse({"detail":"Login required"}, status_code=401)
        role = request.state.role = access_role(member)
        request.state.member = member
        path = path.rstrip("/") or "/"
        if path == "/" and request.method == "GET" and role == "User":
            snapshot = public_state()
            contacts = snapshot.get("contacts", [])
            counts = {"Contacts":len(contacts),
                      "Completed":sum(c.get("status") == "Completed" for c in contacts),
                      "RSVP yes":sum(str(c.get("rsvp")).lower()=="yes" for c in contacts),
                      "RSVP no":sum(str(c.get("rsvp")).lower()=="no" for c in contacts)}
            response = templates.TemplateResponse(request=request, name="index.html",
                context={"state":{"agent":{}, "contacts":[], "knowledge":[], "tests":[]},
                         "voices":[], "default_voices":[], "metrics":counts,
                         "sources":len(snapshot.get("knowledge") or []),
                         "scenarios":len(snapshot.get("tests") or [])})
        else:
            allowed = path in ("/settings/appearance","/settings/roles","/settings/progress")
            if role == "Admin":
                allowed |= path == "/" or (path.startswith("/api/") and path not in ("/api/webhook","/api/reset"))
            if role != "Super Admin" and not allowed:
                return JSONResponse({"detail":"Insufficient permissions"},status_code=403)
            response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    return app


ROLES = ("User", "Admin", "Super Admin")
THEMES = ("Violet", "Teal", "Blue")
DENSITIES = ("Comfortable", "Compact")


def access_role(user):
    role = user.get("role")
    return role if role in ROLES else "User"


def change_role(uid, role, actor=None):
    with _lock:
        users = _load_users()
        if actor is not None:
            if not any(u["id"] == actor and access_role(u) == ROLES[-1] for u in users):
                return "Super Admin required."
            if actor == uid:
                return "Another Super Admin must change your role."
        target = next((u for u in users if u["id"] == uid), None)
        if target is None or role not in ROLES:
            return "Invalid account or role."
        if role != ROLES[-1] and not any(u["id"] != uid and access_role(u) == ROLES[-1] for u in users):
            return "Keep at least one Super Admin."
        target["role"] = role
        _save_users(users)
    return ""


def register_settings(app, templates, public_state):
    @app.get("/settings/{section}")
    async def settings(request: Request, section: str):
        if section not in ("appearance", "roles", "progress"):
            return JSONResponse({"detail":"Unknown section"}, status_code=404)
        contacts = public_state().get("contacts") or []
        progress = {"completed": sum(c.get("status") == "Completed" for c in contacts), "total": len(contacts)}
        if section == "progress":
            return JSONResponse(progress, headers={"Cache-Control":"private, no-store"})
        me = request.state.member
        team = []
        if section == "roles" and access_role(me) == ROLES[-1]:
            team = [dict(id=u["id"], account=u.get("email") or u.get("phone"), role=access_role(u)) for u in _load_users()]
        return templates.TemplateResponse(request=request, name="settings.html",
            context=dict(progress=progress, section=section, team=team, roles=ROLES, themes=THEMES, densities=DENSITIES))

    @app.post("/settings/{section}")
    async def update_settings(request: Request, section: str):
        if request.headers.get("x-vaani-settings") != "1" or request.headers.get("sec-fetch-site","same-origin") != "same-origin":
            return JSONResponse({"detail":"Use the settings page."},status_code=403)
        me = request.state.member
        try:
            data = await request.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return JSONResponse({"detail":"Invalid settings."}, status_code=400)
        if section == "roles":
            error = change_role(data.get("id"), data.get("role"), me["id"])
            if error:
                return JSONResponse({"detail":error},status_code=403)
        elif section == "appearance" and data.get("theme") in THEMES and data.get("density") in DENSITIES:
            with _lock:
                users = _load_users()
                target = next((u for u in users if u["id"] == me["id"]), None)
                if not target:
                    return JSONResponse({"detail":"Account unavailable."},status_code=401)
                target.update(theme=data["theme"],density=data["density"])
                _save_users(users)
        else:
            return JSONResponse({"detail":"Invalid settings."},status_code=400)
        return {"ok":True}


if __name__ == "__main__":
    import argparse
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    parser = argparse.ArgumentParser(description="Grant Super Admin from the server console")
    parser.add_argument("--super-admin", required=True, help="Exact registered email or phone")
    args = parser.parse_args()
    account = args.super_admin.strip().lower()
    matches = [u for u in _load_users() if account and account in (u.get("email"),u.get("phone"))]
    if len(matches) != 1:
        raise SystemExit("No unique match. Check the registered email or exact phone and RSVP_DATA_DIR.")
    result = change_role(matches[0]["id"], ROLES[-1])
    if result:
        raise SystemExit(result)
    print("Super Admin assigned.")
