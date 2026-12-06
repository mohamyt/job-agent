"""
Google Sheets singleton client for job match persistence.

Supports two auth modes — set AUTH_MODE in .env:

  AUTH_MODE=oauth  (default)
    1. Google Cloud Console → APIs & Services → Credentials
    2. Create Credentials → OAuth client ID → Desktop app → Download JSON
    3. Set GOOGLE_CREDENTIALS_FILE=path/to/client_secret.json in .env
    4. First run opens a browser tab — click Allow. Token cached to
       GOOGLE_TOKEN_FILE (default: token.json). Subsequent runs are automatic.

  AUTH_MODE=service_account
    1. Create a service account, download its JSON key
    2. Share the sheet with the service-account email (Editor)
    3. Set GOOGLE_CREDENTIALS_FILE=path/to/sa_key.json in .env

Either way also set:
  GSHEET_ID=<spreadsheet ID from the URL>
"""
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import gspread
import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials as OAuthCredentials
from google.oauth2.service_account import Credentials as SACredentials
from google_auth_oauthlib.flow import InstalledAppFlow

logger = logging.getLogger("gsheets")

_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

HEADERS = [
    "manual_apply",
    "automatic_apply",
    "reject_failure",
    "pending action",
    "date_saved", "platform", "title", "company", "location",
    "url", "score", "easy_apply", "posted",
    "german_level", "work_type", "employment_type", "salary",
    "status", "reasoning", "description_snippet",
]

_CHECKBOX_HEADERS = {"manual_apply", "automatic_apply", "reject_failure", "pending_action"}


def _checkbox_value(value) -> bool:
    """Normalize legacy Sheets checkbox text to a real boolean value."""
    if isinstance(value, bool):
        return value
    normalized = str(value or "").strip().casefold()
    if normalized in {"true", "1", "yes"}:
        return True
    if normalized in {"", "false", "0", "no"}:
        return False
    raise ValueError(f"Unexpected value in a checkbox column: {value!r}")


def _checkbox_sheet_requests(sheet_id: int, values: list[list[str]], last_data_row: int) -> list[dict]:
    """Repair A:D values and reapply checkbox UI validation to all job rows."""
    requests: list[dict] = []
    if last_data_row > 1:
        for row_number, row in enumerate(values[1:last_data_row], start=2):
            cells = []
            for column_index in range(4):
                raw = row[column_index] if column_index < len(row) else ""
                cells.append({"userEnteredValue": {"boolValue": _checkbox_value(raw)}})
            requests.append({
                "updateCells": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": row_number - 1,
                        "endRowIndex": row_number,
                        "startColumnIndex": 0,
                        "endColumnIndex": 4,
                    },
                    "rows": [{"values": cells}],
                    "fields": "userEnteredValue",
                }
            })
    # No endRowIndex means the checkbox rule applies to every current and
    # future data row, while leaving the four header cells as text labels.
    requests.append({
        "setDataValidation": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": 1,
                "startColumnIndex": 0,
                "endColumnIndex": 4,
            },
            "rule": {
                "condition": {"type": "BOOLEAN"},
                "strict": True,
                "showCustomUi": True,
            },
        }
    })
    return requests


def _normalize_header(value: str) -> str:
    return "_".join(str(value).strip().lower().split())


def _retry_transient_google_call(operation, *, label: str):
    """Retry brief Sheets outages without letting a scheduled run hang forever."""
    for attempt in range(3):
        try:
            return operation()
        except gspread.exceptions.APIError as exc:
            # gspread sets APIError.code to -1 when Google's 502 HTML error
            # page is not JSON. In that case the HTTP response still carries
            # the authoritative transient status.
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            error_code = exc.code if exc.code >= 0 else status_code
            if error_code is None or (error_code != 429 and error_code < 500):
                raise
            if attempt == 2:
                raise
            delay = attempt + 1
            logger.warning("Google Sheets %s returned HTTP %s; retrying in %ss", label, exc.code, delay)
        except requests.exceptions.RequestException as exc:
            if attempt == 2:
                raise
            delay = attempt + 1
            logger.warning("Google Sheets %s had a network error (%s); retrying in %ss", label, type(exc).__name__, delay)
        time.sleep(delay)

_lock = threading.Lock()
_ws: Optional[gspread.Worksheet] = None
_sheet_headers_cache: list[str] | None = None
_url_rows_cache: dict[str, int] | None = None


def _cache_sheet_index(values: list[list[str]]) -> None:
    """Cache header and URL row positions from an already-fetched sheet read."""
    global _sheet_headers_cache, _url_rows_cache
    if not values:
        _sheet_headers_cache, _url_rows_cache = [], {}
        return
    headers = [_normalize_header(value) for value in values[0]]
    try:
        url_index = headers.index("url")
    except ValueError:
        _sheet_headers_cache, _url_rows_cache = headers, {}
        return
    rows: dict[str, int] = {}
    for row_number, row in enumerate(values[1:], start=2):
        if url_index < len(row):
            url = str(row[url_index] or "").strip()
            if url:
                rows.setdefault(url, row_number)
    _sheet_headers_cache, _url_rows_cache = headers, rows


def _refresh_sheet_index(ws: gspread.Worksheet) -> None:
    values = _retry_transient_google_call(ws.get_all_values, label="sheet row index refresh")
    _cache_sheet_index(values)


def _build_oauth_creds() -> OAuthCredentials:
    creds_file = os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")
    token_file = os.getenv("GOOGLE_TOKEN_FILE", "token.json")

    creds = None
    if os.path.exists(token_file):
        creds = OAuthCredentials.from_authorized_user_file(token_file, _SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(creds_file):
                raise RuntimeError(
                    f"OAuth credentials file not found: {creds_file!r}\n"
                    "Download it from Google Cloud Console → APIs & Services → "
                    "Credentials → OAuth 2.0 Client IDs → Download JSON"
                )
            flow = InstalledAppFlow.from_client_secrets_file(creds_file, _SCOPES)
            creds = flow.run_local_server(port=0)
        with open(token_file, "w") as f:
            f.write(creds.to_json())

    return creds


def _get_worksheet() -> gspread.Worksheet:
    global _ws
    if _ws is not None:
        return _ws

    sheet_id  = os.getenv("GSHEET_ID", "")
    auth_mode = os.getenv("AUTH_MODE", "oauth").lower()

    if not sheet_id:
        raise RuntimeError("GSHEET_ID not set in .env")

    if auth_mode == "service_account":
        creds_file = os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")
        if not os.path.exists(creds_file):
            raise RuntimeError(f"Service account credentials file not found: {creds_file!r}")
        creds = SACredentials.from_service_account_file(creds_file, scopes=_SCOPES)
        client = gspread.authorize(creds)
    else:
        creds = _build_oauth_creds()
        client = gspread.authorize(creds)

    # Google API calls otherwise inherit requests' unbounded default. A stalled
    # read can leave the scheduled controller marked busy indefinitely.
    client.http_client.set_timeout((10, 30))

    sh = _retry_transient_google_call(
        lambda: client.open_by_key(sheet_id), label="spreadsheet connection",
    )
    ws = sh.sheet1

    existing = ws.row_values(1) if ws.row_count > 0 else []
    if not existing:
        ws.append_row(HEADERS, value_input_option="RAW")
    elif existing[0].strip().lower() in ("", "apply", "manual apply"):
        # Column A is the review/approval checkbox; data fields start in B.
        ws.update_cell(1, 1, "manual_apply")
    elif existing[0].strip().lower() == "date_saved":
        # Migrate the original layout: rows had an unlabeled checkbox cell in
        # A, while the header row started in A. Inserting a named column keeps
        # old row data aligned and fixes future status updates.
        ws.insert_cols([["manual_apply"]], col=1, value_input_option="RAW")

    # Keep all checkbox fields together at the beginning of the sheet.
    # Insert only missing columns so this migration is safe to run repeatedly.
    checkbox_headers = HEADERS[:4]
    for index, header in enumerate(checkbox_headers):
        canonical_header = _normalize_header(header)
        existing = [_normalize_header(value) for value in ws.row_values(1)]
        if index >= len(existing) or existing[index] != canonical_header:
            # Preserve any existing named column by moving it into the
            # checkbox block rather than duplicating it.
            if canonical_header in existing:
                old_index = existing.index(canonical_header) + 1
                if old_index > index + 1:
                    # Sheets API dimension indices are zero-based.
                    ws.move_columns(old_index - 1, old_index, index)
            else:
                ws.insert_cols([[header]], col=index + 1, value_input_option="RAW")

    sheet_values = ws.get_all_values()
    _cache_sheet_index(sheet_values)
    # Checkbox cells alone must not make blank sheet rows look like job entries.
    # Job metadata starts in column E, after the four checkbox fields.
    actual_last_row = max(
        (
            row_number
            for row_number, row in enumerate(sheet_values[1:], start=2)
            if any(str(value).strip() for value in row[4:])
        ),
        default=1,
    )
    checkbox_requests = _checkbox_sheet_requests(ws.id, sheet_values, actual_last_row)
    ws.client.batch_update(ws.spreadsheet_id, {"requests": checkbox_requests})
    if actual_last_row > 1:
        for column in "BCD":
            values = ws.get(f"{column}2:{column}{actual_last_row}")
            normalized = [row[0] if row else "" for row in values]
            normalized.extend([""] * (actual_last_row - 1 - len(normalized)))
            if any(not value for value in normalized):
                ws.update(
                    f"{column}2:{column}{actual_last_row}",
                    [[value if value else False] for value in normalized],
                    value_input_option="RAW",
                )
    returned_last_row = len(sheet_values)
    if returned_last_row > actual_last_row:
        # Remove unchecked defaults from blank rows created by an earlier
        # migration attempt; keep data and manual selections untouched.
        ws.batch_clear([f"A{actual_last_row + 1}:D{returned_last_row}"])

    _ws = ws
    return ws


def append_row(row: dict) -> None:
    global _url_rows_cache
    with _lock:
        ws = _get_worksheet()
        raw_headers = [str(value).strip() for value in ws.row_values(1)]
        headers = [_normalize_header(value) for value in raw_headers]
        values = []
        for header in headers:
            if header in _CHECKBOX_HEADERS:
                values.append(False)
            else:
                values.append(row.get(header, ""))
        # append_row() follows any non-empty checkbox cells, which can push
        # matches thousands of rows down. Find the last real job record from
        # the non-checkbox columns, then write directly to the next row.
        sheet_values = ws.get_all_values()
        last_data_row = max(
            (
                row_number
                for row_number, existing_row in enumerate(sheet_values[1:], start=2)
                if any(str(value).strip() for value in existing_row[4:])
            ),
            default=1,
        )
        next_row = last_data_row + 1
        end_column = len(headers)
        ws.update(
            f"A{next_row}:{_column_name(end_column)}{next_row}",
            [values],
            value_input_option="USER_ENTERED",
        )
        try:
            url_index = headers.index("url")
            url = str(values[url_index] or "").strip()
            if url:
                if _url_rows_cache is None:
                    _url_rows_cache = {}
                _url_rows_cache.setdefault(url, next_row)
        except (ValueError, IndexError):
            pass


def sort_matches_latest_first() -> int:
    """Sort populated job rows by date_saved, newest first, preserving whole rows."""
    with _lock:
        ws = _get_worksheet()
        values = _retry_transient_google_call(ws.get_all_values, label="pre-sort job list read")
        if not values:
            _cache_sheet_index(values)
            return 0

        headers = [_normalize_header(value) for value in values[0]]
        try:
            saved_index = headers.index("date_saved")
        except ValueError:
            raise RuntimeError("Cannot sort the job matches sheet: date_saved header is missing")

        last_data_row = max(
            (
                row_number
                for row_number, row in enumerate(values[1:], start=2)
                if any(str(value).strip() for value in row[4:])
            ),
            default=1,
        )
        if last_data_row <= 1:
            _cache_sheet_index(values)
            _retry_transient_google_call(
                lambda: ws.client.batch_update(
                    ws.spreadsheet_id,
                    {"requests": _checkbox_sheet_requests(ws.id, values, last_data_row)},
                ),
                label="restore checkbox columns",
            )
            return 0

        last_data_column = max(len(values[0]), *(len(row) for row in values[1:last_data_row]))
        # Older rows may have date_saved stored as text while newer rows use
        # Sheets date serials. Google sorts numbers and text as separate types,
        # which would put those rows in the wrong order. Normalize date cells
        # to numeric Sheets serials before sorting.
        date_updates = _checkbox_sheet_requests(ws.id, values, last_data_row)
        for row_number, row in enumerate(values[1:last_data_row], start=2):
            raw_date = row[saved_index] if saved_index < len(row) else ""
            if not str(raw_date).strip():
                continue
            try:
                serial = _date_saved_serial(raw_date)
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    f"Cannot sort job matches: invalid date_saved at row {row_number}: {raw_date!r}"
                ) from exc
            date_updates.append({
                "updateCells": {
                    "range": {
                        "sheetId": ws.id,
                        "startRowIndex": row_number - 1,
                        "endRowIndex": row_number,
                        "startColumnIndex": saved_index,
                        "endColumnIndex": saved_index + 1,
                    },
                    "rows": [{"values": [{"userEnteredValue": {"numberValue": serial}}]}],
                    "fields": "userEnteredValue",
                }
            })
        if date_updates:
            date_updates.append({
                "repeatCell": {
                    "range": {
                        "sheetId": ws.id,
                        "startRowIndex": 1,
                        "endRowIndex": last_data_row,
                        "startColumnIndex": saved_index,
                        "endColumnIndex": saved_index + 1,
                    },
                    "cell": {"userEnteredFormat": {"numberFormat": {
                        "type": "DATE_TIME", "pattern": "yyyy-mm-dd hh:mm",
                    }}},
                    "fields": "userEnteredFormat.numberFormat",
                }
            })
        date_updates.append(
            {
                "sortRange": {
                    "range": {
                        "sheetId": ws.id,
                        "startRowIndex": 1,
                        "endRowIndex": last_data_row,
                        "startColumnIndex": 0,
                        "endColumnIndex": last_data_column,
                    },
                    "sortSpecs": [
                        {
                            "dimensionIndex": saved_index,
                            "sortOrder": "DESCENDING",
                        }
                    ],
                }
            }
        )
        _retry_transient_google_call(
            lambda: ws.client.batch_update(
                ws.spreadsheet_id,
                {"requests": date_updates},
            ),
            label="sort matches newest first",
        )
        sorted_values = _retry_transient_google_call(
            ws.get_all_values, label="post-sort job list read",
        )
        _cache_sheet_index(sorted_values)
        return last_data_row - 1


def _date_saved_serial(value) -> float:
    """Convert a date_saved cell value to a Google Sheets date-time serial."""
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%d/%m/%Y %H:%M:%S")
        except ValueError:
            try:
                parsed = datetime.strptime(text, "%d/%m/%Y %H:%M")
            except ValueError:
                # gspread may return an unformatted serial as text.
                return float(text)
    if parsed.tzinfo is not None:
        parsed = parsed.replace(tzinfo=None)
    return (parsed - datetime(1899, 12, 30)).total_seconds() / 86400


def _column_name(column: int) -> str:
    result = ""
    while column:
        column, remainder = divmod(column - 1, 26)
        result = chr(65 + remainder) + result
    return result


def get_all_rows() -> list[dict]:
    with _lock:
        ws = _get_worksheet()
        values = _retry_transient_google_call(
            ws.get_all_values, label="job list read",
        )
        _cache_sheet_index(values)
        if not values:
            return []

        headers = [_normalize_header(value) for value in values[0]]
        url_index = headers.index("url") if "url" in headers else None
        if headers[0].lower() in ("manual_apply", "apply", "manual apply"):
            return [
                {headers[i]: row[i] if i < len(row) else "" for i in range(len(headers))}
                for row in values[1:]
                if url_index is not None and url_index < len(row) and str(row[url_index]).strip()
            ]

        # Backward compatibility with the original layout where column A was
        # an unlabeled checkbox and the match fields began in column B.
        has_checkbox_column = len(headers) > 1 and headers[0] == ""
        if has_checkbox_column:
            headers[0] = "manual_apply"
            return [
                {headers[i]: row[i] if i < len(row) else "" for i in range(len(headers))}
                for row in values[1:]
                if url_index is not None and url_index < len(row) and str(row[url_index]).strip()
            ]

        # Older sheets can have field headers in A while appended rows have a
        # blank checkbox value in A. Detect that one-column offset per row.
        rows = []
        for row in values[1:]:
            offset = 1 if len(row) > len(headers) and (row[0] == "" or row[0].lower() in ("false", "0")) else 0
            record = {headers[i]: row[i + offset] if i + offset < len(row) else "" for i in range(len(headers))}
            record["manual_apply"] = row[0] if offset else ""
            if str(record.get("url", "")).strip():
                rows.append(record)
        return rows


def update_status(url: str, status: str) -> None:
    global _sheet_headers_cache, _url_rows_cache
    with _lock:
        ws = _get_worksheet()
        if _sheet_headers_cache is None or _url_rows_cache is None:
            _refresh_sheet_index(ws)
        headers = _sheet_headers_cache or []
        status_row = (_url_rows_cache or {}).get(str(url or "").strip())
        if status_row is None:
            _refresh_sheet_index(ws)
            headers = _sheet_headers_cache or []
            status_row = (_url_rows_cache or {}).get(str(url or "").strip())
        if status_row is None:
            return
        try:
            status_col = headers.index("status") + 1
            _retry_transient_google_call(
                lambda: ws.update_cell(status_row, status_col, status),
                label="status update",
            )
        except ValueError:
            return


def update_manual_apply(url: str, selected: bool) -> None:
    """Set the review checkbox for the row matching a job URL."""
    with _lock:
        ws = _get_worksheet()
        _update_checkbox(ws, url, "manual_apply", selected)


def _update_checkbox(ws: gspread.Worksheet, url: str, header: str, selected: bool) -> None:
    global _sheet_headers_cache, _url_rows_cache
    if _sheet_headers_cache is None or _url_rows_cache is None:
        _refresh_sheet_index(ws)
    headers = _sheet_headers_cache or []
    row_number = (_url_rows_cache or {}).get(str(url or "").strip())
    if row_number is None:
        _refresh_sheet_index(ws)
        headers = _sheet_headers_cache or []
        row_number = (_url_rows_cache or {}).get(str(url or "").strip())
    if row_number is None:
        return
    try:
        checkbox_col = headers.index(_normalize_header(header)) + 1
        _retry_transient_google_call(
            lambda: ws.update_cell(row_number, checkbox_col, bool(selected)),
            label=f"{header} checkbox update",
        )
    except ValueError:
        return


def update_application_flags(url: str, *, automatic_apply: bool) -> None:
    """Record confirmed automatic application success for a job URL."""
    with _lock:
        ws = _get_worksheet()
        _update_checkbox(ws, url, "automatic_apply", automatic_apply)


def check_connectivity() -> bool:
    try:
        with _lock:
            _get_worksheet()
        return True
    except Exception as exc:
        logger.warning("Google Sheets connectivity check failed: %s", exc)
        return False
