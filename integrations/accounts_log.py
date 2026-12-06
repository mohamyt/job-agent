"""
Logs application accounts and stores reusable credentials in a local encrypted
vault. The agent never invents passwords for account creation.
"""
import csv
import base64
import ctypes
import json
import os
import tempfile
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

# Credential vault: {hostname: {email, password}}. Windows DPAPI binds the
# encrypted file to the current Windows user; the old JSON filename is retained
# only as a one-time migration source.
_ACCOUNTS_JSON = Path(__file__).resolve().parent.parent / "data" / "accounts.json"
_ACCOUNTS_VAULT = _ACCOUNTS_JSON.with_suffix(_ACCOUNTS_JSON.suffix + ".dpapi")
_VAULT_PREFIX = b"JOBAGENT-DPAPI-1\n"


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi_transform(payload: bytes, *, protect: bool) -> bytes:
    """Encrypt or decrypt bytes for the current Windows user via DPAPI."""
    if os.name != "nt":
        raise RuntimeError("The credential vault requires Windows DPAPI on this platform.")

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob), wintypes.LPCWSTR, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.POINTER(wintypes.LPWSTR),
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    source_buffer = ctypes.create_string_buffer(payload)
    source = _DataBlob(len(payload), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = _DataBlob()
    description = wintypes.LPWSTR()
    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(source), "Job Agent site credentials", None, None, None, 0,
            ctypes.byref(output),
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(source), ctypes.byref(description), None, None, None, 0,
            ctypes.byref(output),
        )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        if output.pbData:
            kernel32.LocalFree(output.pbData)
        if description:
            kernel32.LocalFree(description)


def _write_vault(accounts: dict) -> None:
    """Atomically write credentials encrypted for this Windows user."""
    _ACCOUNTS_VAULT.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(accounts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    encrypted = _VAULT_PREFIX + base64.b64encode(_dpapi_transform(serialized, protect=True))
    fd, temporary_name = tempfile.mkstemp(prefix="accounts-", suffix=".tmp", dir=_ACCOUNTS_VAULT.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, _ACCOUNTS_VAULT)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _hostname(url: str) -> str:
    try:
        url = url.strip()
        if url and "://" not in url:
            url = "https://" + url
        host = urlparse(url).netloc.lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return url


def _load_json() -> dict:
    if _ACCOUNTS_VAULT.exists():
        try:
            data = _ACCOUNTS_VAULT.read_bytes()
            if not data.startswith(_VAULT_PREFIX):
                raise ValueError("Unknown credential vault format")
            encrypted = base64.b64decode(data[len(_VAULT_PREFIX):], validate=True)
            return json.loads(_dpapi_transform(encrypted, protect=False).decode("utf-8"))
        except Exception as exc:
            # Fail closed. Never fall back to plaintext after an encrypted-vault
            # error, since that could silently use stale or tampered credentials.
            raise RuntimeError(f"Could not open the encrypted site-credential vault: {exc}") from exc
    if _ACCOUNTS_JSON.exists():
        try:
            accounts = json.loads(_ACCOUNTS_JSON.read_text(encoding="utf-8"))
            _write_vault(accounts)
            _ACCOUNTS_JSON.unlink()
            return accounts
        except Exception as exc:
            raise RuntimeError(f"Could not migrate the legacy site-credential file: {exc}") from exc
    return {}


def _save_json(accounts: dict) -> None:
    _write_vault(accounts)
    # If a legacy copy exists, remove it only after the encrypted replacement
    # is safely written. Subsequent reads use the DPAPI vault exclusively.
    if _ACCOUNTS_JSON.exists():
        _ACCOUNTS_JSON.unlink()


def save_account_json(site_url: str, email: str, password: str) -> None:
    """Write credentials to JSON store (keyed by hostname)."""
    host = _hostname(site_url)
    if not host:
        return
    accounts = _load_json()
    accounts[host] = {"email": email, "password": password}
    _save_json(accounts)


def remove_account_for_domain(domain: str) -> bool:
    """Remove credentials for one exact hostname. Passwords are never returned."""
    host = _hostname(domain)
    if not host:
        return False
    accounts = _load_json()
    if host not in accounts:
        return False
    del accounts[host]
    _save_json(accounts)
    return True


def list_account_domains() -> list[tuple[str, str]]:
    """List stored hostnames and emails without exposing passwords."""
    accounts = _load_json()
    return sorted(
        (host, str(value.get("email", "")))
        for host, value in accounts.items()
        if isinstance(value, dict)
    )


def get_account_for_hostname(current_url: str) -> tuple[str, str] | None:
    """
    O(1) lookup: return (email, password) for the domain of current_url,
    or None if no saved account exists.  Also matches parent domains
    (e.g. 'siemens.com' stored → matches 'jobs.siemens.com').
    """
    host = _hostname(current_url)
    if not host:
        return None
    accounts = _load_json()
    if host in accounts:
        creds = accounts[host]
        return creds["email"], creds["password"]
    for domain, creds in accounts.items():
        if host == domain or host.endswith(f".{domain}"):
            return creds["email"], creds["password"]
    return None


def log_account(
    log_path: Path,
    company: str,
    job_title: str,
    url: str,
    email: str,
    password: str,
) -> None:
    """Append one account entry to the accounts CSV and update the JSON store."""
    log_path.parent.mkdir(exist_ok=True)
    sanitize_legacy_account_log(log_path)
    write_header = not log_path.exists() or log_path.stat().st_size == 0
    with open(log_path, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(["Date", "Company", "Job Title", "URL", "Email/Username"])
        writer.writerow([
            datetime.now().strftime("%Y-%m-%d %H:%M"),
            company,
            job_title,
            url,
            email,
        ])
    save_account_json(url, email, password)


def sanitize_legacy_account_log(log_path: Path) -> None:
    """Move legacy CSV passwords into the local vault, then remove that column."""
    if not log_path.exists() or log_path.stat().st_size == 0:
        return
    try:
        with open(log_path, newline="", encoding="utf-8") as stream:
            reader = csv.DictReader(stream)
            fields = reader.fieldnames or []
            rows = list(reader)
        password_fields = [field for field in fields if field.strip().casefold() == "password"]
        if not password_fields:
            return
        for row in rows:
            url = row.get("URL", "").strip()
            email = row.get("Email/Username", "").strip()
            password = next((row.get(field, "").strip() for field in password_fields if row.get(field, "").strip()), "")
            host = _hostname(url)
            existing = _load_json().get(host)
            if url and email and password and not existing:
                save_account_json(url, email, password)
        clean_fields = [field for field in fields if field not in password_fields]
        temporary = log_path.with_suffix(log_path.suffix + ".tmp")
        with open(temporary, "w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=clean_fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temporary, log_path)
    except (OSError, csv.Error):
        # Keep the original intact when migration cannot be completed safely.
        return


def get_account_for_domain(log_path: Path, current_url: str) -> tuple[str, str] | None:
    """
    Return (email, password) of the most recently created account whose stored URL
    shares the same domain as current_url, or None if no match is found.
    """
    if not log_path.exists():
        return None
    try:
        def _domain(u: str) -> str:
            host = urlparse(u).netloc.lower()
            return host[4:] if host.startswith("www.") else host

        current_domain = _domain(current_url)
        if not current_domain:
            return None

        with open(log_path, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))

        for row in reversed(rows):  # newest first
            stored_domain = _domain(row.get("URL", ""))
            if stored_domain and stored_domain == current_domain:
                email = row.get("Email/Username", "").strip()
                password = row.get("Password", "").strip()
                if email and password:
                    return email, password
    except Exception:
        pass
    return None
