"""Windows user-scoped DPAPI protection for OAuth and upload session secrets."""
import base64
import os
from pathlib import Path
import sys


class CredentialError(ValueError):
    pass


def _win32crypt():
    if sys.platform != "win32":
        raise CredentialError("YouTube credential storage requires Windows DPAPI")
    import win32crypt
    return win32crypt


def protect(value: str) -> str:
    encrypted = _win32crypt().CryptProtectData(value.encode("utf-8"), "ClipForge Studio", None, None, None, 0)
    return base64.b64encode(encrypted).decode("ascii")


def unprotect(value: str) -> str:
    try:
        blob = base64.b64decode(value, validate=True)
        return _win32crypt().CryptUnprotectData(blob, None, None, None, 0)[1].decode("utf-8")
    except (ValueError, OSError) as exc:
        raise CredentialError("Protected credential cannot be read by this Windows account") from exc


def write_secret(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".part")
    temporary.write_text(protect(value), encoding="ascii")
    os.replace(temporary, path)


def read_secret(path: Path) -> str:
    try:
        return unprotect(path.read_text(encoding="ascii"))
    except FileNotFoundError as exc:
        raise CredentialError("YouTube account is not connected on this Windows account") from exc
