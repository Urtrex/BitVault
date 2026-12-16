"""Windows Credential Manager support for storing the TMDB API key securely."""

from __future__ import annotations

import os
from ctypes import (Structure, POINTER, byref, c_char, c_void_p, cast,
                    string_at, windll)
from ctypes.wintypes import DWORD, FILETIME, LPWSTR

TARGET_PREFIX = "BitVault"


class _Credential(Structure):
    _fields_ = [
        ("Flags", DWORD),
        ("Type", DWORD),
        ("TargetName", LPWSTR),
        ("Comment", LPWSTR),
        ("LastWritten", FILETIME),
        ("CredentialBlobSize", DWORD),
        ("CredentialBlob", c_void_p),
        ("Persist", DWORD),
        ("AttributeCount", DWORD),
        ("Attributes", c_void_p),
        ("TargetAlias", LPWSTR),
        ("UserName", LPWSTR),
    ]


class _CredentialPtr(Structure):
    _fields_ = [("credential", POINTER(_Credential))]


def available() -> bool:
    return os.name == "nt"


def _target(name: str) -> str:
    return f"{TARGET_PREFIX}:{name}"


def save_secret(name: str, value: str) -> bool:
    if not available() or not value:
        return False
    try:
        blob = value.encode("utf-16-le")
        buf = (c_char * len(blob)).from_buffer_copy(blob)
        adv = windll.advapi32
        adv.CredWriteW.argtypes = [POINTER(_Credential), DWORD]
        adv.CredWriteW.restype = DWORD
        cred = _Credential()
        cred.Flags = 0
        cred.Type = 1  # CRED_TYPE_GENERIC
        cred.TargetName = _target(name)
        cred.Comment = "BitVault local secret"
        cred.CredentialBlobSize = len(blob)
        cred.CredentialBlob = cast(buf, c_void_p)
        cred.Persist = 2  # CRED_PERSIST_LOCAL_MACHINE
        return bool(adv.CredWriteW(byref(cred), 0))
    except Exception:  # noqa: BLE001
        return False


def load_secret(name: str) -> str:
    if not available():
        return ""
    try:
        adv = windll.advapi32
        adv.CredReadW.argtypes = [LPWSTR, DWORD, DWORD, POINTER(_CredentialPtr)]
        adv.CredReadW.restype = DWORD
        adv.CredFree.argtypes = [c_void_p]
        adv.CredFree.restype = None
        ptr = _CredentialPtr()
        if not adv.CredReadW(_target(name), 1, 0, byref(ptr)):
            return ""
        try:
            cred = ptr.credential.contents
            size = int(cred.CredentialBlobSize)
            raw = string_at(cred.CredentialBlob, size)
            return raw.decode("utf-16-le", errors="ignore").strip()
        finally:
            adv.CredFree(ptr.credential)
    except Exception:  # noqa: BLE001
        return ""


def delete_secret(name: str) -> bool:
    if not available():
        return False
    try:
        adv = windll.advapi32
        adv.CredDeleteW.argtypes = [LPWSTR, DWORD, DWORD]
        adv.CredDeleteW.restype = DWORD
        return bool(adv.CredDeleteW(_target(name), 1, 0))
    except Exception:  # noqa: BLE001
        return False
