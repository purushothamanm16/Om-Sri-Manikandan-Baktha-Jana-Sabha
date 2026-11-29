"""Manikandan Bhaktha Jana Sabha - FastAPI app: pages, admin login, transaction API."""

import hmac
import logging
import math
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path

import bcrypt
from dotenv import load_dotenv
from fastapi import Body, Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

import sheets

load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("sabha")

BASE_DIR = Path(__file__).resolve().parent


# ---------------------------------------------------------------- configuration
def _required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name} (see .env.example)")
    return value


ADMIN_USERNAME = _required("ADMIN_USERNAME")
ADMIN_PASSWORD_HASH = _required("ADMIN_PASSWORD_HASH").encode()
SECRET_KEY = _required("SECRET_KEY")
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "true").strip().lower() != "false"
SESSION_SECONDS = int(os.environ.get("SESSION_HOURS", "8")) * 3600

if not ADMIN_PASSWORD_HASH.startswith(b"$2"):
    raise RuntimeError("ADMIN_PASSWORD_HASH must be a bcrypt hash. Create one with: python hash_password.py")

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, session_cookie="sabha_session",
                   max_age=SESSION_SECONDS, same_site="lax", https_only=COOKIE_SECURE)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")
try:   # link to the real spreadsheet, shown in the header after login
    templates.env.globals["sheet_url"] = (
        f"https://docs.google.com/spreadsheets/d/{sheets._spreadsheet_id()}/edit")
except sheets.SheetsError:
    templates.env.globals["sheet_url"] = ""


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    if not request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-store"
    return response


# ---------------------------------------------------------------- error handlers
@app.exception_handler(sheets.SheetsError)
async def sheets_error_handler(request: Request, exc: sheets.SheetsError):
    return JSONResponse({"error": exc.message, "duplicate": exc.duplicate}, status_code=exc.status)


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    return JSONResponse({"error": str(exc.detail)}, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    return JSONResponse({"error": "The request was not understood."}, status_code=422)


@app.exception_handler(Exception)
async def unexpected_error_handler(request: Request, exc: Exception):
    log.exception("Unhandled error")
    return JSONResponse({"error": "Something went wrong on the server. Please try again."}, status_code=500)


# ---------------------------------------------------------------- authentication
MAX_FAILS = 5
FAIL_WINDOW = 15 * 60
_failed_logins = {}          # ip -> [timestamps of recent failures]


def _client_ip(request: Request):
    return request.client.host if request.client else "unknown"


def _lockout_seconds(ip):
    now = time.time()
    recent = [t for t in _failed_logins.get(ip, []) if now - t < FAIL_WINDOW]
    if recent:
        _failed_logins[ip] = recent
    else:
        _failed_logins.pop(ip, None)
    if len(recent) >= MAX_FAILS:
        return int(FAIL_WINDOW - (now - recent[0]))
    return 0


def _authed(request: Request):
    s = request.session
    return s.get("user") == ADMIN_USERNAME and time.time() - s.get("t", 0) < SESSION_SECONDS


def require_api(request: Request):
    if not _authed(request):
        raise HTTPException(401, "Your session has expired. Please sign in again.")
    if request.method != "GET" and request.headers.get("x-requested-with") != "fetch":
        raise HTTPException(403, "Request rejected.")


def _login_page(request, error=None, status=200):
    return templates.TemplateResponse(request, "login.html", {"error": error}, status_code=status)


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if _authed(request):
        return RedirectResponse("/", 303)
    error = "Your session has expired. Please sign in again." if request.query_params.get("expired") else None
    return _login_page(request, error)


@app.post("/login", response_class=HTMLResponse)
def login(request: Request, username: str = Form(""), password: str = Form("")):
    ip = _client_ip(request)
    wait = _lockout_seconds(ip)
    if wait:
        minutes = max(1, math.ceil(wait / 60))
        return _login_page(request, f"Too many failed attempts. Please try again in {minutes} minute(s).", 429)

    user_ok = hmac.compare_digest(username.strip().encode(), ADMIN_USERNAME.encode())
    try:   # always check the password so timing does not reveal whether the username was right
        pass_ok = bcrypt.checkpw(password.encode()[:72], ADMIN_PASSWORD_HASH)
    except ValueError:
        log.error("ADMIN_PASSWORD_HASH is not a valid bcrypt hash")
        pass_ok = False

    if user_ok and pass_ok:
        _failed_logins.pop(ip, None)
        request.session.clear()
        request.session.update(user=ADMIN_USERNAME, t=int(time.time()))
        return RedirectResponse("/", 303)

    _failed_logins.setdefault(ip, []).append(time.time())
    return _login_page(request, "Incorrect username or password.", 401)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", 303)




# ---------------------------------------------------------------- pages
@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    """Sheet selection screen."""
    if not _authed(request):
        return RedirectResponse("/login", 303)
    tiles = [{"slug": s, "title": sheets.SHEETS[s]["title"], "tone": sheets.SHEETS[s]["tone"]}
             for s in sheets.ORDER]
    return templates.TemplateResponse(request, "dashboard.html", {"page": "home", "tiles": tiles})


@app.get("/sheet/{slug}", response_class=HTMLResponse)
def sheet_page(request: Request, slug: str):
    if not _authed(request):
        return RedirectResponse("/login", 303)
    if slug not in sheets.SHEETS:
        return RedirectResponse("/", 303)
    return templates.TemplateResponse(request, "sheet.html", {"page": "sheet", "sheet": sheets.public(slug)})


# ---------------------------------------------------------------- validation
def _invalid(message):
    raise HTTPException(422, message)


def _cfg(slug):
    if slug not in sheets.SHEETS:
        raise HTTPException(404, "Unknown sheet.")
    return sheets.SHEETS[slug]


def validate(cfg, payload):
    """Check every form field of this sheet. Returns the cleaned values to write."""
    values = {}
    for f in cfg["fields"]:
        key, label, kind = f["key"], f["label"], f["type"]
        raw = payload.get(key)
        text = "" if raw is None or isinstance(raw, (bool, list, dict)) else str(raw).strip()
        if kind == "textarea":
            text = re.sub(r"[^\S\n]+", " ", text)
            text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text).strip()
        else:
            text = re.sub(r"\s+", " ", text)

        if not text:
            if f.get("required", True):
                _invalid(f"{label} is required.")
            values[key] = ""
            continue

        if kind in ("int", "book_no"):
            if not re.fullmatch(r"\d+", text):
                _invalid(f"{label} must be a whole number (digits only).")
            number = int(text)
            if number <= 0:
                _invalid(f"{label} must be greater than zero.")
            if number >= 10 ** 12:
                _invalid(f"{label} is too large.")
            values[key] = number
        elif kind == "select":
            options = f.get("options")
            if options is None:                                  # filled from the Bus Name list tab
                options = sheets.bus_names()
                if text not in options:
                    options = sheets.bus_names(refresh=True)     # maybe just added to the sheet
            if text not in options:
                _invalid(f"Choose a valid {label} from the list.")
            values[key] = text
        elif kind == "date":
            try:
                day = datetime.strptime(text, "%Y-%m-%d")
            except ValueError:
                _invalid(f"Enter a valid {label}.")
            if not 2000 <= day.year <= 2100:
                _invalid(f"Enter a valid {label}.")
            values[key] = day.strftime("%d-%m-%Y")
        else:
            if len(text) > (500 if kind == "textarea" else 150):
                _invalid(f"{label} is too long.")
            values[key] = text

    book_key = next((f["key"] for f in cfg["fields"] if f["type"] == "book_no"), None)
    if book_key:
        name = sheets.book_name(values[book_key])
        if name is None:
            _invalid(f"ERROR! Book No {values[book_key]} was not found in Book Details.")
        values["name"] = name
    return values


# ---------------------------------------------------------------- API
@app.get("/api/lookups/books")
def api_books(_: None = Depends(require_api)):
    return {"books": sheets.books(refresh=True)}


@app.get("/api/lookups/bus-names")
def api_bus_names(_: None = Depends(require_api)):
    return {"names": sheets.bus_names(refresh=True)}


@app.get("/api/sheets/{slug}/recent")
def api_recent(slug: str, _: None = Depends(require_api)):
    _cfg(slug)
    return {"records": sheets.list_recent(slug)}


@app.post("/api/sheets/{slug}/records")
def api_create(slug: str, payload: dict = Body(...), _: None = Depends(require_api)):
    cfg = _cfg(slug)
    values = validate(cfg, payload)
    try:
        client_id = str(uuid.UUID(str(payload.get("client_id"))))
    except ValueError:
        client_id = str(uuid.uuid4())
    result = sheets.add_record(slug, values, client_id)
    return {"ok": True, **result}


@app.put("/api/sheets/{slug}/records/{row}")
def api_update(slug: str, row: int, payload: dict = Body(...), _: None = Depends(require_api)):
    cfg = _cfg(slug)
    values = validate(cfg, payload)
    sheets.update_record(slug, row, str(payload.get("token") or ""), values)
    return {"ok": True}


@app.delete("/api/sheets/{slug}/records/{row}")
def api_delete(slug: str, row: int, token: str = Query(""), _: None = Depends(require_api)):
    _cfg(slug)
    sheets.delete_record(slug, row, token)
    return {"ok": True}
