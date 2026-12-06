"""Create and restore password-encrypted Job Agent profile bundles.

Bundles contain local configuration, candidate documents, browser sessions,
application state, and credentials. They are intended for private backup and
must never be committed to source control.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import getpass
import hashlib
import io
import json
import os
import secrets
import shutil
import struct
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path, PurePosixPath

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(__file__).resolve().parent
MAGIC = b"JOBAGENT-PROFILE\x00\x01"
SALT_SIZE = 16
NONCE_PREFIX_SIZE = 8
CHUNK_SIZE = 1024 * 1024
MAX_ENCRYPTED_CHUNK = CHUNK_SIZE + 16
MAX_MANIFEST_SIZE = 32 * 1024 * 1024
DPAPI_PREFIXES = {
    "data/accounts.json.dpapi": (b"JOBAGENT-DPAPI-1\n", True),
    "data/gmail_token_cache.dpapi": (b"JOBAGENT-GMAIL-TOKEN-1\n", True),
    "data/outlook_token_cache.dpapi": (b"JOBAGENT-OUTLOOK-TOKEN-1\n", True),
}
PROFILE_DIRECTORIES = (
    "application_documents",
    "certificates",
    "cv",
    "data",
    "logs",
    "sessions",
    "applied",
    "screenshots",
    "work",
    ".claude",
)
PROFILE_ROOT_FILES = {
    ".env",
    "profile_extra.json",
    "user_confirmed_profile.json",
    "search_urls.csv",
    "my matches.txt",
    "debug.log",
    "gmail_oauth_client.json",
    "token.json",
    "readme.txt",
    "test_email.py",
}


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    if len(passphrase) < 12:
        raise ValueError("Use a passphrase with at least 12 characters.")
    return hashlib.scrypt(
        passphrase.encode("utf-8"), salt=salt, n=2**15, r=8, p=1,
        dklen=32, maxmem=128 * 1024 * 1024,
    )


def _profile_files() -> list[Path]:
    paths: set[Path] = set()
    for relative in PROFILE_ROOT_FILES:
        candidate = ROOT / relative
        if candidate.is_file() and not candidate.is_symlink():
            paths.add(candidate)

    for pattern in (".env.*", "*credentials*.json", "*-node-*.json", "*oauth*.json"):
        for candidate in ROOT.glob(pattern):
            if candidate.name == ".env.example":
                continue
            if candidate.is_file() and not candidate.is_symlink():
                paths.add(candidate)

    for directory in PROFILE_DIRECTORIES:
        base = ROOT / directory
        if not base.is_dir() or base.is_symlink():
            continue
        for candidate in base.rglob("*"):
            if candidate.is_file() and not candidate.is_symlink():
                paths.add(candidate)

    # An encrypted site-account vault supersedes its one-time plaintext migration file.
    if (ROOT / "data/accounts.json.dpapi").is_file():
        paths.discard(ROOT / "data/accounts.json")

    return sorted(paths, key=lambda p: p.relative_to(ROOT).as_posix().casefold())


def _dpapi_unwrap(relative: str, payload: bytes) -> bytes:
    prefix, is_base64 = DPAPI_PREFIXES[relative]
    if prefix:
        if not payload.startswith(prefix):
            raise ValueError(f"Unrecognized encrypted credential format: {relative}")
        payload = payload[len(prefix):]
    if is_base64:
        payload = base64.b64decode(payload, validate=True)
    from integrations.accounts_log import _dpapi_transform

    try:
        return _dpapi_transform(payload, protect=False)
    except Exception as exc:
        raise RuntimeError(
            f"Could not unlock {relative} for export. Run export on the Windows account that created it."
        ) from exc


def _dpapi_wrap(relative: str, payload: bytes) -> bytes:
    prefix, is_base64 = DPAPI_PREFIXES[relative]
    from integrations.accounts_log import _dpapi_transform

    try:
        encrypted = _dpapi_transform(payload, protect=True)
    except Exception as exc:
        raise RuntimeError(
            f"Could not protect {relative} on this computer. Import the profile on Windows."
        ) from exc
    if is_base64:
        encrypted = base64.b64encode(encrypted)
    return prefix + encrypted


class _EncryptingWriter:
    """Stream a gzip tar archive through independently authenticated blocks."""

    def __init__(self, stream, cipher: AESGCM, associated: bytes, nonce_prefix: bytes):
        self.stream = stream
        self.cipher = cipher
        self.associated = associated
        self.nonce_prefix = nonce_prefix
        self.buffer = bytearray()
        self.index = 0
        self.closed = False

    def writable(self):
        return True

    def tell(self):
        return self.index * CHUNK_SIZE + len(self.buffer)

    def write(self, data: bytes) -> int:
        if self.closed:
            raise ValueError("write to closed profile bundle")
        self.buffer.extend(data)
        while len(self.buffer) >= CHUNK_SIZE:
            block = bytes(self.buffer[:CHUNK_SIZE])
            del self.buffer[:CHUNK_SIZE]
            self._write_block(block)
        return len(data)

    def _nonce(self) -> bytes:
        if self.index >= 2**32:
            raise ValueError("Profile bundle exceeds the supported size.")
        return self.nonce_prefix + self.index.to_bytes(4, "big")

    def _write_block(self, block: bytes) -> None:
        aad = self.associated + b"CHUNK" + self.index.to_bytes(4, "big")
        ciphertext = self.cipher.encrypt(self._nonce(), block, aad)
        self.stream.write(struct.pack(">I", len(ciphertext)))
        self.stream.write(ciphertext)
        self.index += 1

    def flush(self) -> None:
        self.stream.flush()

    def finish(self) -> None:
        if self.closed:
            return
        if self.buffer:
            self._write_block(bytes(self.buffer))
            self.buffer.clear()
        aad = self.associated + b"FINAL" + self.index.to_bytes(4, "big")
        final_tag = self.cipher.encrypt(self._nonce(), b"", aad)
        self.stream.write(struct.pack(">I", len(final_tag)))
        self.stream.write(final_tag)
        self.stream.flush()
        self.closed = True


class _DecryptingReader:
    """Expose authenticated plaintext blocks as a readable stream."""

    def __init__(self, stream, cipher: AESGCM, associated: bytes, nonce_prefix: bytes):
        self.stream = stream
        self.cipher = cipher
        self.associated = associated
        self.nonce_prefix = nonce_prefix
        self.index = 0
        self.buffer = bytearray()
        self.complete = False

    def readable(self):
        return True

    def _read_exact(self, count: int) -> bytes:
        chunks = bytearray()
        while len(chunks) < count:
            chunk = self.stream.read(count - len(chunks))
            if not chunk:
                raise ValueError("Profile bundle is incomplete.")
            chunks.extend(chunk)
        return bytes(chunks)

    def _next_block(self) -> None:
        if self.complete:
            return
        record_size = struct.unpack(">I", self._read_exact(4))[0]
        if record_size < 16 or record_size > MAX_ENCRYPTED_CHUNK:
            raise ValueError("Profile bundle has an invalid encrypted block size.")
        ciphertext = self._read_exact(record_size)
        if self.index >= 2**32:
            raise ValueError("Profile bundle contains too many encrypted blocks.")
        nonce = self.nonce_prefix + self.index.to_bytes(4, "big")
        if record_size == 16:
            aad = self.associated + b"FINAL" + self.index.to_bytes(4, "big")
            self.cipher.decrypt(nonce, ciphertext, aad)
            if self.stream.read(1):
                raise ValueError("Profile bundle has unexpected trailing data.")
            self.complete = True
            return
        aad = self.associated + b"CHUNK" + self.index.to_bytes(4, "big")
        self.buffer.extend(self.cipher.decrypt(nonce, ciphertext, aad))
        self.index += 1

    def read(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        if size < 0:
            chunks = [bytes(self.buffer)] if self.buffer else []
            self.buffer.clear()
            while not self.complete:
                self._next_block()
                if self.buffer:
                    chunks.append(bytes(self.buffer))
                    self.buffer.clear()
            return b"".join(chunks)
        while len(self.buffer) < size and not self.complete:
            self._next_block()
        result = bytes(self.buffer[:size])
        del self.buffer[:size]
        return result

    def verify_complete(self) -> None:
        while not self.complete:
            self._next_block()
            self.buffer.clear()


def export_profile(output: Path) -> int:
    files = _profile_files()
    if not files:
        raise RuntimeError("No local profile files were found to export.")

    passphrase = getpass.getpass("Bundle passphrase (12+ characters): ")
    confirmation = getpass.getpass("Confirm bundle passphrase: ")
    if passphrase != confirmation:
        raise ValueError("Passphrases do not match.")
    salt = secrets.token_bytes(SALT_SIZE)
    nonce_prefix = secrets.token_bytes(NONCE_PREFIX_SIZE)
    key = _derive_key(passphrase, salt)
    associated = MAGIC + salt + nonce_prefix
    output = output.expanduser()
    if not output.is_absolute():
        output = ROOT / output
    output.parent.mkdir(parents=True, exist_ok=True)
    manifest_files = []
    dpapi_payloads: dict[str, bytes] = {}
    for path in files:
        relative = path.relative_to(ROOT).as_posix()
        is_dpapi = relative in DPAPI_PREFIXES
        if is_dpapi:
            dpapi_payloads[relative] = _dpapi_unwrap(relative, path.read_bytes())
            size = len(dpapi_payloads[relative])
        else:
            size = path.stat().st_size
        manifest_files.append({"path": relative, "size": size, "dpapi": is_dpapi})
    manifest = json.dumps(
        {"format": 1, "files": manifest_files}, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")

    fd, temporary_name = tempfile.mkstemp(prefix=".profile-export-", suffix=".tmp", dir=output.parent)
    try:
        with os.fdopen(fd, "wb") as destination:
            destination.write(MAGIC + salt + nonce_prefix)
            writer = _EncryptingWriter(destination, AESGCM(key), associated, nonce_prefix)
            with gzip.GzipFile(fileobj=writer, mode="wb", compresslevel=3, mtime=0) as compressed:
                with tarfile.open(fileobj=compressed, mode="w|") as archive:
                    info = tarfile.TarInfo("profile-manifest.json")
                    info.size = len(manifest)
                    info.mtime = 0
                    archive.addfile(info, io.BytesIO(manifest))
                    for path, entry in zip(files, manifest_files):
                        relative = entry["path"]
                        info = tarfile.TarInfo(relative)
                        info.size = entry["size"]
                        info.mtime = 0
                        source = io.BytesIO(dpapi_payloads[relative]) if entry["dpapi"] else path.open("rb")
                        with source:
                            archive.addfile(info, source)
            writer.finish()
            destination.flush()
            os.fsync(destination.fileno())
        os.replace(temporary_name, output)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)
    return len(files)


def _safe_relative(name: str) -> str:
    path = PurePosixPath(name)
    if not name or path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError("Profile bundle contains an unsafe file path.")
    if "\\" in name or ":" in name:
        raise ValueError("Profile bundle contains an unsafe file path.")
    return path.as_posix()


def _is_profile_path(relative: str) -> bool:
    parts = PurePosixPath(relative).parts
    if not parts:
        return False
    if parts[0] in PROFILE_DIRECTORIES:
        return True
    if relative in PROFILE_ROOT_FILES:
        return True
    if parts[0].startswith(".env.") and relative != ".env.example":
        return True
    name = parts[0].casefold()
    return (
        len(parts) == 1
        and name.endswith(".json")
        and ("credentials" in name or "oauth" in name or "-node-" in name)
    )


def _load_bundle(stream, staging: Path, passphrase: str) -> list[str]:
    magic = stream.read(len(MAGIC))
    if magic != MAGIC:
        raise ValueError("This is not a supported Job Agent profile bundle.")
    salt = stream.read(SALT_SIZE)
    nonce_prefix = stream.read(NONCE_PREFIX_SIZE)
    if len(salt) != SALT_SIZE or len(nonce_prefix) != NONCE_PREFIX_SIZE:
        raise ValueError("Profile bundle header is incomplete.")
    key = _derive_key(passphrase, salt)
    associated = MAGIC + salt + nonce_prefix
    reader = _DecryptingReader(stream, AESGCM(key), associated, nonce_prefix)
    extracted: set[str] = set()
    restore_paths: set[str] = set()
    expected: dict[str, dict] = {}
    with tarfile.open(fileobj=reader, mode="r|gz") as archive:
        first = archive.next()
        if first is None or first.name != "profile-manifest.json" or not first.isfile() or first.size > MAX_MANIFEST_SIZE:
            raise ValueError("Profile bundle manifest is missing or invalid.")
        manifest_stream = archive.extractfile(first)
        if manifest_stream is None:
            raise ValueError("Profile bundle manifest cannot be read.")
        manifest = json.load(manifest_stream)
        if manifest.get("format") != 1 or not isinstance(manifest.get("files"), list):
            raise ValueError("Profile bundle uses an unsupported manifest format.")
        for entry in manifest["files"]:
            relative = _safe_relative(str(entry.get("path", "")))
            if not _is_profile_path(relative):
                raise ValueError("Profile bundle manifest includes a path outside the profile-data allowlist.")
            if relative in expected or not isinstance(entry.get("size"), int) or entry["size"] < 0:
                raise ValueError("Profile bundle manifest has a duplicate or invalid file entry.")
            expected[relative] = entry
        has_encrypted_accounts = "data/accounts.json.dpapi" in expected

        member = archive.next()
        while member is not None:
            relative = _safe_relative(member.name)
            if not member.isfile() or relative not in expected or relative in extracted:
                raise ValueError("Profile bundle contains an unexpected, duplicate, or non-file entry.")
            entry = expected[relative]
            if member.size != entry["size"]:
                raise ValueError("A profile file does not match its encrypted manifest size.")
            if bool(entry.get("dpapi")) != (relative in DPAPI_PREFIXES):
                raise ValueError("Profile bundle credential metadata is invalid.")
            source = archive.extractfile(member)
            if source is None:
                raise ValueError("Profile bundle file cannot be read.")
            if relative == "data/accounts.json":
                if member.size > 16 * 1024 * 1024:
                    raise ValueError("Legacy site-account data is unexpectedly large.")
                payload = source.read()
                if has_encrypted_accounts:
                    extracted.add(relative)
                    member = archive.next()
                    continue
                try:
                    json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise ValueError("Legacy site-account data is invalid.") from exc
                destination_relative = "data/accounts.json.dpapi"
                target = staging.joinpath(*PurePosixPath(destination_relative).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(_dpapi_wrap(destination_relative, payload))
                restore_paths.add(destination_relative)
                extracted.add(relative)
                member = archive.next()
                continue
            target = staging.joinpath(*PurePosixPath(relative).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            if entry.get("dpapi"):
                if member.size > 16 * 1024 * 1024:
                    raise ValueError("An encrypted credential payload is unexpectedly large.")
                target.write_bytes(_dpapi_wrap(relative, source.read()))
            else:
                with target.open("wb") as destination:
                    shutil.copyfileobj(source, destination, length=CHUNK_SIZE)
            extracted.add(relative)
            restore_paths.add(relative)
            member = archive.next()
    reader.verify_complete()
    if set(expected) != extracted:
        raise ValueError("Profile bundle is incomplete. No files were restored.")
    return sorted(restore_paths)


def import_profile(source: Path) -> int:
    source = source.expanduser()
    if not source.is_absolute():
        source = ROOT / source
    if not source.is_file():
        raise FileNotFoundError(f"Profile bundle not found: {source}")
    passphrase = getpass.getpass("Bundle passphrase: ")
    staging = Path(tempfile.mkdtemp(prefix="job-agent-profile-restore-"))
    try:
        with source.open("rb") as stream:
            restored = _load_bundle(stream, staging, passphrase)
        print(f"Authenticated profile bundle with {len(restored)} files.")
        answer = input("Restore these files and overwrite matching local files? [y/N] ").strip().casefold()
        if answer not in {"y", "yes"}:
            print("Import cancelled. Existing profile files were not changed.")
            return 0
        for relative in restored:
            staged_file = staging.joinpath(*PurePosixPath(relative).parts)
            target = ROOT.joinpath(*PurePosixPath(relative).parts)
            root_resolved = ROOT.resolve()
            if not target.resolve().is_relative_to(root_resolved):
                raise ValueError("A profile destination resolves outside the project directory.")
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged_file, target)
        print(f"Restored {len(restored)} profile files into {ROOT}.")
        return len(restored)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export or restore an encrypted Job Agent profile bundle.")
    actions = parser.add_subparsers(dest="action", required=True)
    export_parser = actions.add_parser("export", help="create a password-encrypted backup")
    export_parser.add_argument(
        "--output", type=Path,
        default=Path("profile_exports") / f"job-agent-profile-{datetime.now():%Y%m%d-%H%M%S}.japrofile",
        help="output file (defaults to the ignored profile_exports directory)",
    )
    import_parser = actions.add_parser("import", help="restore a password-encrypted backup")
    import_parser.add_argument("bundle", type=Path, help="path to the .japrofile bundle")
    args = parser.parse_args(argv)
    try:
        if args.action == "export":
            count = export_profile(args.output)
            print(f"Encrypted {count} profile files to {args.output}.")
            print("Keep the bundle and its passphrase private. The passphrase is not stored by Job Agent.")
        else:
            import_profile(args.bundle)
        return 0
    except Exception as exc:
        print(f"Profile {args.action} failed: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
