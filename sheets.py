"""Google Sheets access for Manikandan Bhaktha Jana Sabha.

One spreadsheet, seven tabs:
  * five TRANSACTION tabs  - headers in row 2, records from row 3
  * "Book Details"         - Book No -> Name lookup, records from row 2
  * "Bus Name list"        - names for the Bus Credit dropdown, from row 2

How it works:
  * SHEETS (below) describes every transaction tab: its title, the form fields, and the
    exact column layout. The website, validation and spreadsheet writes all follow it.
  * Every write is ONE spreadsheets.batchUpdate call, which Google applies all-or-nothing
    (e.g. "delete a row" + "renumber the rows below it").
  * Only cell VALUES are written (fields="userEnteredValue"): formatting is never touched,
    columns we do not manage (Bus Debit "Total amount") are never written, and text is
    stored as literal strings so a typed "=1+1" can never become a formula.
  * The "5 most recent records" are the last 5 filled rows of a tab. Edit/delete requests
    carry the row number AND a fingerprint (token) of what the admin saw; if the row changed
    in the meantime, the request is refused instead of touching the wrong data.
  * A single process-wide lock serialises every spreadsheet operation.
"""

import hashlib
import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import google_auth_httplib2
import httplib2
from google.auth.exceptions import GoogleAuthError
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

log = logging.getLogger("sabha.sheets")

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
FIRST_ROW = 3                 # first record row of the five transaction tabs
RECENT_COUNT = 5
LOCK_TIMEOUT = 40
IST = timezone(timedelta(hours=5, minutes=30))     # Asia/Kolkata (no daylight saving)

# Utility tabs (headers in row 1, data from row 2).  Edit here if your layout differs.
BOOKS_TAB = "Book Details"        # column A = Book No, column B = Name
BUS_NAMES_TAB = "Bus Name list"   # column A = names
LOOKUP_TTL = 30                   # seconds a lookup list is cached on the server

MP_DEBIT_CATEGORIES = ["Food", "Decoration", "Photo and Video", "Others"]
BUS_DEBIT_CATEGORIES = ["Bus", "Van", "Food", "Accomodation", "Irumudi"]


def _field(key, label, type_, **extra):
    return {"key": key, "label": label, "type": type_, **extra}


DESCRIPTION = _field("description", "Description", "textarea", required=False)

# cols = the tab's columns in order, as (key, header). key None = a column we never touch.
# Field types: text, textarea, int, book_no (int + Book Details lookup), select, date.
SHEETS = {
    "mp-credit": {
        "title": "MP Credit", "tone": "credit",
        "cols": [("book_no", "Book No"), ("name", "Name"), ("amount", "Amount"),
                 ("payment_from", "Payment From"), ("description", "Description"),
                 ("timestamp", "Timestamp")],
        "fields": [_field("book_no", "Book No", "book_no"),
                   _field("amount", "Amount", "int"),
                   _field("payment_from", "Payment From", "text"),
                   DESCRIPTION],
    },
    "mp-debit": {
        "title": "MP Debit", "tone": "debit",
        "cols": [("no", "No."), ("category", "Category"), ("purpose", "Purpose"),
                 ("amount", "Amount"), ("description", "Description"), ("timestamp", "Timestamp")],
        "fields": [_field("category", "Category", "select", options=MP_DEBIT_CATEGORIES),
                   _field("purpose", "Purpose", "text"),
                   _field("amount", "Amount", "int"),
                   DESCRIPTION],
    },
    "groceries": {
        "title": "Donated Groceries", "tone": "neutral",
        "cols": [("no", "No."), ("item", "Grocery Item"), ("quantity", "Quantity"),
                 ("donated_by", "Donated By"), ("description", "Description"),
                 ("timestamp", "Timestamp")],
        "fields": [_field("item", "Grocery Item", "text"),
                   _field("quantity", "Quantity", "text"),
                   _field("donated_by", "Donated By", "text"),
                   DESCRIPTION],
    },
    "bus-credit": {
        "title": "Bus Credit", "tone": "credit",
        "cols": [("no", "S.No"), ("name", "Name"), ("payment", "Payment"),
                 ("payment_date", "Payment Date"), ("timestamp", "Timestamp")],
        "fields": [_field("name", "Name", "select", source="bus_names"),
                   _field("payment", "Payment", "int"),
                   _field("payment_date", "Payment Date", "date")],
    },
    "bus-debit": {
        "title": "Bus Debit", "tone": "debit",
        # column F "Total amount" is never written; the Timestamp is in column G
        "cols": [("no", "No."), ("category", "Category"), ("sub_category", "Sub-Category"),
                 ("description", "Description"), ("amount", "Amount"),
                 (None, "Total amount"), ("timestamp", "Timestamp")],
        "fields": [_field("category", "Category", "select", options=BUS_DEBIT_CATEGORIES),
                   _field("sub_category", "Sub-Category", "text"),
                   DESCRIPTION,
                   _field("amount", "Amount", "int")],
    },
}
ORDER = ["mp-credit", "mp-debit", "groceries", "bus-credit", "bus-debit"]

INT_KEYS = {"no", "book_no", "amount", "payment"}
DATE_KEYS = {"payment_date"}


def public(slug):
    """What the browser needs to build the form and the recent-records table."""
    cfg = SHEETS[slug]
    return {
        "slug": slug, "title": cfg["title"], "tone": cfg["tone"],
        "fields": cfg["fields"],
        "columns": [{"key": k, "label": h} for k, h in cfg["cols"] if k is not None],
        "has_serial": cfg["cols"][0][0] == "no",
        "has_books": any(f["type"] == "book_no" for f in cfg["fields"]),
    }


class SheetsError(Exception):
    """An error whose message is safe to show to the administrator."""

    def __init__(self, message, status=500, duplicate=False):
        super().__init__(message)
        self.message = message
        self.status = status
        self.duplicate = duplicate


# --------------------------------------------------------------------------
# Connection
# --------------------------------------------------------------------------
_lock = threading.RLock()
_service = None


@contextmanager
def _locked():
    if not _lock.acquire(timeout=LOCK_TIMEOUT):
        raise SheetsError("The server is busy with another entry. Please try again in a moment.", 503)
    try:
        yield
    finally:
        _lock.release()


def _spreadsheet_id():
    raw = os.environ.get("SPREADSHEET_ID", "").strip()
    if not raw:
        raise SheetsError("The server is missing its spreadsheet configuration.", 500)
    match = re.search(r"/d/([A-Za-z0-9_-]+)", raw)   # allow a pasted full URL
    return match.group(1) if match else raw


def _svc():
    global _service
    if _service is None:
        raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
        path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
        if not raw and not path:
            raise SheetsError("The server is missing its Google credentials.", 500)
        try:
            if raw:
                creds = service_account.Credentials.from_service_account_info(
                    json.loads(raw, strict=False), scopes=SCOPES)
            else:
                creds = service_account.Credentials.from_service_account_file(path, scopes=SCOPES)
            http = google_auth_httplib2.AuthorizedHttp(creds, http=httplib2.Http(timeout=25))
            _service = build("sheets", "v4", http=http, cache_discovery=False)
        except Exception:
            log.exception("Could not load Google credentials")
            raise SheetsError("The Google credentials on the server are invalid.", 500)
    return _service


def _run(request, retries=0):
    """Execute a Google API request and translate failures into SheetsError."""
    try:
        return request.execute(num_retries=retries)
    except HttpError as e:
        status = getattr(e.resp, "status", 500)
        log.error("Google Sheets API error %s: %s", status, e)
        if status == 403:
            raise SheetsError("Google denied access to the spreadsheet. Share it with the service "
                              "account email as an Editor and make sure the Sheets API is enabled.", 502)
        if status == 404:
            raise SheetsError("The spreadsheet was not found. Check the spreadsheet ID and sharing.", 502)
        if status == 429:
            raise SheetsError("Google Sheets is busy right now. Please wait a moment and try again.", 503)
        if status == 400:
            raise SheetsError("Google Sheets rejected the request (is the tab layout as expected?). "
                              "Nothing was changed.", 502)
        raise SheetsError("Google Sheets had a problem. Nothing was changed; please try again.", 502)
    except GoogleAuthError:
        log.exception("Google authentication failed")
        raise SheetsError("Could not authenticate with Google. Check the service account credentials.", 502)
    except (httplib2.HttpLib2Error, OSError):
        log.exception("Network error talking to Google")
        raise SheetsError("Could not reach Google Sheets. Check the connection and try again.", 503)


def _props():
    """Fresh tab info {title: {id, rows, frozen}}."""
    meta = _run(_svc().spreadsheets().get(
        spreadsheetId=_spreadsheet_id(),
        fields="sheets.properties(sheetId,title,gridProperties(rowCount,frozenRowCount))"), retries=2)
    out = {}
    for s in meta.get("sheets", []):
        p = s["properties"]
        g = p.get("gridProperties", {})
        out[p["title"]] = {"id": p.get("sheetId", 0), "rows": g.get("rowCount", 1000),
                           "frozen": g.get("frozenRowCount", 0)}
    return out


def _tab(props, title):
    if title not in props:
        raise SheetsError(f'The spreadsheet has no tab named exactly "{title}".', 500)
    return props[title]


# --------------------------------------------------------------------------
# Helpers: reading, decoding, writing
# --------------------------------------------------------------------------
def _now_ist():
    return datetime.now(IST).strftime("%d-%m-%Y %H:%M:%S")


def _serial_text(v, with_time):
    """A real Google date/time (days since 1899-12-30) -> 'dd-mm-yyyy [hh:mm:ss]'."""
    d = datetime(1899, 12, 30) + timedelta(seconds=round(float(v) * 86400))
    return d.strftime("%d-%m-%Y %H:%M:%S" if with_time else "%d-%m-%Y")


def _is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_formula(v):
    return isinstance(v, str) and v.startswith("=")


def _last_col(cfg):
    return chr(ord("A") + len(cfg["cols"]) - 1)


def _data_indexes(cfg):
    """Columns the admin fills in (everything except No., Timestamp and untouched columns)."""
    return [i for i, (k, _h) in enumerate(cfg["cols"]) if k not in (None, "no", "timestamp")]


def _occupied(cfg, row):
    return any(str(row[i]).strip() != "" for i in _data_indexes(cfg))


def _read_rows(cfg):
    res = _run(_svc().spreadsheets().values().get(
        spreadsheetId=_spreadsheet_id(), range=f"'{cfg['title']}'!A{FIRST_ROW}:{_last_col(cfg)}",
        valueRenderOption="UNFORMATTED_VALUE"), retries=2)
    n = len(cfg["cols"])
    return [(list(r) + [""] * n)[:n] for r in res.get("values", [])]


def _read_serial_formulas(cfg):
    """Column A as raw formulas/values, to avoid overwriting a formula in the No. column."""
    res = _run(_svc().spreadsheets().values().get(
        spreadsheetId=_spreadsheet_id(), range=f"'{cfg['title']}'!A{FIRST_ROW}:A",
        valueRenderOption="FORMULA"), retries=2)
    return [(r[0] if r else "") for r in res.get("values", [])]


def _decode(cfg, raw):
    out = {}
    for i, (key, _h) in enumerate(cfg["cols"]):
        if key is None:
            continue
        v = raw[i]
        if key == "timestamp" or key in DATE_KEYS:
            v = _serial_text(v, key == "timestamp") if _is_number(v) else str(v)
        elif key in INT_KEYS:
            if isinstance(v, float) and v.is_integer():
                v = int(v)
        else:
            v = str(v)
        out[key] = v
    return out


def _token(cfg, raw):
    """Fingerprint of a row: lets edit/delete detect that the row changed since it was shown."""
    cells = [str(c) for c in raw[:len(cfg["cols"])]]
    return hashlib.sha1(json.dumps(cells, ensure_ascii=False).encode()).hexdigest()[:16]


def _cell(v):
    if v is None or v == "":
        return {}                                    # with fields=userEnteredValue => empties the cell
    if _is_number(v):
        return {"userEnteredValue": {"numberValue": v}}
    return {"userEnteredValue": {"stringValue": str(v)}}   # literal text, never a formula


def _write_requests(sheet_id, row, cfg, cells):
    """cells = {key: value}. One updateCells per run of adjacent columns; others are untouched."""
    reqs, run, start = [], [], None

    def flush():
        nonlocal run, start
        if run:
            reqs.append({"updateCells": {
                "rows": [{"values": run}], "fields": "userEnteredValue",
                "start": {"sheetId": sheet_id, "rowIndex": row - 1, "columnIndex": start}}})
        run, start = [], None

    for i, (key, _h) in enumerate(cfg["cols"]):
        if key is not None and key in cells:
            if start is None:
                start = i
            run.append(_cell(cells[key]))
        else:
            flush()
    flush()
    return reqs


def _renumber_requests(sheet_id, cfg, rows, a_cells, start_row):
    """Rewrite the No. column from start_row down (formulas in column A are left alone)."""
    reqs, seg_start, seg = [], None, []

    def flush():
        nonlocal seg_start, seg
        if seg:
            reqs.append({"updateCells": {"rows": seg, "fields": "userEnteredValue",
                                         "start": {"sheetId": sheet_id, "rowIndex": seg_start - 1,
                                                   "columnIndex": 0}}})
        seg_start, seg = None, []

    for i in range(max(start_row - FIRST_ROW, 0), len(rows)):
        r = FIRST_ROW + i
        a = a_cells[i] if i < len(a_cells) else ""
        if not _occupied(cfg, rows[i]) or _is_formula(a):
            flush()
            continue
        if seg_start is None:
            seg_start = r
        seg.append({"values": [{"userEnteredValue": {"numberValue": r - FIRST_ROW + 1}}]})
    flush()
    return reqs


def _batch(reqs):
    # No automatic retry on writes: a retry after a lost response could duplicate a row.
    return _run(_svc().spreadsheets().batchUpdate(
        spreadsheetId=_spreadsheet_id(), body={"requests": reqs}))


def _check_row(cfg, rows, row, token):
    """The row must be one of the 5 most recent records and unchanged since it was shown."""
    idx = row - FIRST_ROW
    if idx < 0 or idx >= len(rows) or not _occupied(cfg, rows[idx]):
        raise SheetsError("That record could not be found. It may have been removed. Please refresh.", 404)
    occupied = [i for i, r in enumerate(rows) if _occupied(cfg, r)]
    if idx not in occupied[-RECENT_COUNT:]:
        raise SheetsError(f"Only the {RECENT_COUNT} most recent records can be changed.", 403)
    if _token(cfg, rows[idx]) != token:
        raise SheetsError("This record was changed in the spreadsheet after you opened it. "
                          "The list has been refreshed; please try again.", 409)


# --------------------------------------------------------------------------
# Lookup lists (cached briefly; always read under the lock)
# --------------------------------------------------------------------------
_cache = {}


def _cached(name, loader, refresh):
    with _locked():
        hit = _cache.get(name)
        if hit and not refresh and time.time() - hit[0] < LOOKUP_TTL:
            return hit[1]
        data = loader()
        _cache[name] = (time.time(), data)
        return data


def _load_books():
    res = _run(_svc().spreadsheets().values().get(
        spreadsheetId=_spreadsheet_id(), range=f"'{BOOKS_TAB}'!A2:B",
        valueRenderOption="UNFORMATTED_VALUE"), retries=2)
    books, seen = [], set()
    for r in res.get("values", []):
        r = (list(r) + ["", ""])[:2]
        raw_no = r[0]
        if isinstance(raw_no, float) and raw_no.is_integer():
            raw_no = int(raw_no)
        if isinstance(raw_no, str) and raw_no.strip().isdigit():
            raw_no = int(raw_no.strip())
        name = str(r[1]).strip()
        if not isinstance(raw_no, int) or isinstance(raw_no, bool) or not name or raw_no in seen:
            continue
        seen.add(raw_no)
        books.append({"no": raw_no, "name": name})
    return books


def _load_bus_names():
    """Names from the Bus Name list tab (row 1 = header/title, names from row 2).

    The name column is found automatically: a header containing "name" wins; otherwise the
    first column that holds text (so a leading S.No / number column is skipped)."""
    res = _run(_svc().spreadsheets().values().get(
        spreadsheetId=_spreadsheet_id(), range=f"'{BUS_NAMES_TAB}'!A1:D",
        valueRenderOption="UNFORMATTED_VALUE"), retries=2)
    rows = res.get("values", [])
    header, data = (rows[0] if rows else []), rows[1:]

    def cell(r, i):
        return str(r[i]).strip() if i < len(r) else ""

    def has_text(i):      # at least one non-empty, non-numeric value below the header
        return any(cell(r, i) and not re.fullmatch(r"[\d.,\s]+", cell(r, i)) for r in data)

    col = next((i for i, h in enumerate(header) if "name" in str(h).lower() and has_text(i)), None)
    if col is None:
        col = next((i for i in range(4) if has_text(i)), None)
    names = []
    if col is not None:
        for r in data:
            n = cell(r, col)
            if n and n not in names:
                names.append(n)
    if not names:
        raise SheetsError(f'No names were found in the "{BUS_NAMES_TAB}" tab. Put the names in a column '
                          'below the header row (row 1).', 502)
    return names


def books(refresh=False):
    """List of {"no", "name"} from the Book Details tab."""
    return _cached("books", _load_books, refresh)


def bus_names(refresh=False):
    return _cached("bus_names", _load_bus_names, refresh)


def book_name(no):
    """Name for a Book No, or None. A miss re-reads the tab once, in case it was just edited."""
    for refresh in (False, True):
        for b in books(refresh):
            if b["no"] == no:
                return b["name"]
    return None


# --------------------------------------------------------------------------
# Public operations
# --------------------------------------------------------------------------
_seen_ids = {}      # client_id -> time, guards against the same submission arriving twice


def list_recent(slug):
    """The 5 most recent records, newest first."""
    cfg = SHEETS[slug]
    with _locked():
        rows = _read_rows(cfg)
        occupied = [i for i, r in enumerate(rows) if _occupied(cfg, r)]
        return [{"row": FIRST_ROW + i, "token": _token(cfg, rows[i]), "values": _decode(cfg, rows[i])}
                for i in reversed(occupied[-RECENT_COUNT:])]


def add_record(slug, values, client_id):
    """Append a record in the first free row. `values` holds the cleaned form fields (+ name)."""
    cfg = SHEETS[slug]
    has_serial = cfg["cols"][0][0] == "no"
    with _locked():
        now = time.time()
        for k in [k for k, t in _seen_ids.items() if now - t > 3600]:
            del _seen_ids[k]
        if client_id in _seen_ids:
            raise SheetsError("This entry was already recorded.", 409, duplicate=True)

        tab = _tab(_props(), cfg["title"])
        rows = _read_rows(cfg)
        occupied = [i for i, r in enumerate(rows) if _occupied(cfg, r)]
        idx = (occupied[-1] + 1) if occupied else 0          # next free row, never hardcoded
        row = FIRST_ROW + idx

        cells = dict(values)
        cells["timestamp"] = _now_ist()
        if has_serial:
            a = _read_serial_formulas(cfg)
            if not (idx < len(a) and _is_formula(a[idx])):   # never overwrite a formula
                cells["no"] = idx + 1

        reqs = []
        if row > tab["rows"]:
            reqs.append({"appendDimension": {"sheetId": tab["id"], "dimension": "ROWS",
                                             "length": row - tab["rows"]}})
        reqs += _write_requests(tab["id"], row, cfg, cells)
        _batch(reqs)
        _seen_ids[client_id] = now
    return {"row": row, "no": idx + 1}


def update_record(slug, row, token, values):
    """Edit one of the 5 most recent records. No. and Timestamp are never changed."""
    cfg = SHEETS[slug]
    with _locked():
        tab = _tab(_props(), cfg["title"])
        rows = _read_rows(cfg)
        _check_row(cfg, rows, row, token)
        _batch(_write_requests(tab["id"], row, cfg, values))


def delete_record(slug, row, token):
    """Delete one of the 5 most recent records and renumber the rows below it."""
    cfg = SHEETS[slug]
    has_serial = cfg["cols"][0][0] == "no"
    with _locked():
        tab = _tab(_props(), cfg["title"])
        rows = _read_rows(cfg)
        _check_row(cfg, rows, row, token)
        i = row - FIRST_ROW

        if tab["rows"] - 1 > tab["frozen"]:
            reqs = [{"deleteDimension": {"range": {"sheetId": tab["id"], "dimension": "ROWS",
                                                   "startIndex": row - 1, "endIndex": row}}}]
            if has_serial:
                a = _read_serial_formulas(cfg)
                reqs += _renumber_requests(tab["id"], cfg, rows[:i] + rows[i + 1:],
                                           a[:i] + a[i + 1:], row)
        else:   # tiny grid: Google refuses to delete the last non-frozen row, so just empty it
            reqs = _write_requests(tab["id"], row, cfg,
                                   {k: "" for k, _h in cfg["cols"] if k is not None})
        _batch(reqs)


# --------------------------------------------------------------------------
# `python sheets.py` = quick connection check
# --------------------------------------------------------------------------
if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    logging.basicConfig(level=logging.INFO)
    try:
        props = _props()
        print("Connected to the spreadsheet.")
        for slug in ORDER:
            cfg = SHEETS[slug]
            _tab(props, cfg["title"])
            n = sum(1 for r in _read_rows(cfg) if _occupied(cfg, r))
            print(f'  Tab "{cfg["title"]}": found, {n} record(s)')
        _tab(props, BOOKS_TAB)
        print(f'  Tab "{BOOKS_TAB}": found, {len(books(True))} book(s) read')
        _tab(props, BUS_NAMES_TAB)
        print(f'  Tab "{BUS_NAMES_TAB}": found, {len(bus_names(True))} name(s) read')
    except SheetsError as e:
        print("FAILED:", e.message)