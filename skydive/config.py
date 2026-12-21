import base64
import binascii
import copy
import ctypes
import json
import hashlib
import os
import sys
import tempfile
import uuid
from ctypes import wintypes
from pathlib import Path

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_PROFILE = {
    "id": "default",
    "base_url": DEFAULT_BASE_URL,
    "model": DEFAULT_MODEL,
    "remember_key": os.getenv("WINSKYDIVE_PREVIEW") != "1",
}
DEFAULTS = {
    "base_url": DEFAULT_BASE_URL,
    "model": DEFAULT_MODEL,
    "max_steps": 15,
    "stepwise": False,
    "inline_review": False,
    "controls_only": False,
    "conversation": True,
    "remember_key": os.getenv("WINSKYDIVE_PREVIEW") != "1",
    "active_profile": "default",
    "profiles": [dict(DEFAULT_PROFILE)],
}

_CREDENTIAL_ERRORS = (
    OSError,
    ValueError,
    UnicodeDecodeError,
    json.JSONDecodeError,
    binascii.Error,
)


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def config_dir():
    root = os.environ.get("APPDATA") or str(Path.home())
    return Path(root) / ("WinSkydive-Preview" if os.getenv("WINSKYDIVE_PREVIEW") == "1" else "WinSkydive")


def config_path():
    return config_dir() / "config.json"


def credentials_path():
    return config_dir() / "credentials.json"


def _write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        temporary = handle.name
    os.replace(temporary, path)


def _dpapi_transform(data, protect):
    if sys.platform != "win32":
        raise OSError("API Key 加密保存仅支持 Windows")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    buffer = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DataBlob()
    function = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    function.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR if protect else ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    function.restype = wintypes.BOOL
    description = "WinSkydive API Key" if protect else None
    if not function(ctypes.byref(blob_in), description, None, None, None, 0x01, ctypes.byref(blob_out)):
        action = "加密" if protect else "解密"
        raise OSError(ctypes.get_last_error(), f"Windows 凭据{action}失败")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData) if blob_out.cbData else b""
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def _decrypt_token(token):
    if not isinstance(token, str) or not token:
        return ""
    try:
        return _dpapi_transform(base64.b64decode(token), False).decode("utf-8")
    except _CREDENTIAL_ERRORS:
        return ""


def _normalize_profile_id(profile_id):
    return (profile_id or "default").strip() or "default"


def _load_key_map(path=None):
    path = Path(path) if path else credentials_path()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    keys = {}
    token = raw.get("api_keys_protected")
    if isinstance(token, str) and token:
        decrypted = _decrypt_token(token)
        if decrypted:
            try:
                loaded = json.loads(decrypted)
            except json.JSONDecodeError:
                loaded = None
            if isinstance(loaded, dict):
                for profile_id, api_key in loaded.items():
                    if isinstance(profile_id, str) and isinstance(api_key, str) and api_key:
                        keys[profile_id] = api_key
    legacy = raw.get("api_key_protected")
    if isinstance(legacy, str) and legacy:
        legacy_key = _decrypt_token(legacy)
        if legacy_key:
            keys.setdefault("default", legacy_key)
    return keys


def _save_key_map(keys, path=None):
    path = Path(path) if path else credentials_path()
    if not keys:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    encrypted = _dpapi_transform(json.dumps(keys, ensure_ascii=False).encode("utf-8"), True)
    _write_json(path, {"api_keys_protected": base64.b64encode(encrypted).decode("ascii")})


def save_api_key(api_key, profile_id="default", path=None):
    profile_id = _normalize_profile_id(profile_id)
    api_key = (api_key or "").strip()
    keys = _load_key_map(path)
    if api_key:
        keys[profile_id] = api_key
    else:
        keys.pop(profile_id, None)
    _save_key_map(keys, path)


def load_api_key(profile_id="default", path=None):
    profile_id = _normalize_profile_id(profile_id)
    return _load_key_map(path).get(profile_id, "")


def clear_api_key(profile_id="default", path=None):
    profile_id = _normalize_profile_id(profile_id)
    keys = _load_key_map(path)
    if keys.pop(profile_id, None) is not None:
        _save_key_map(keys, path)


def sanitize(raw):
    result = copy.deepcopy(DEFAULTS)
    if not isinstance(raw, dict):
        return result

    max_steps = raw.get("max_steps")
    if isinstance(max_steps, int) and not isinstance(max_steps, bool):
        result["max_steps"] = max(1, min(50, max_steps))
    for field in ("inline_review", "controls_only"):
        result[field] = raw.get(field) is True
    result["conversation"] = raw.get("conversation", True) is True
    stepwise = raw.get("stepwise")
    if isinstance(stepwise, bool):
        result["stepwise"] = stepwise

    top_base_url = raw.get("base_url")
    if not isinstance(top_base_url, str) or not top_base_url.strip():
        top_base_url = DEFAULTS["base_url"]
    else:
        top_base_url = top_base_url.strip()
    top_model = raw.get("model")
    if not isinstance(top_model, str) or not top_model.strip():
        top_model = DEFAULTS["model"]
    else:
        top_model = top_model.strip()
    top_remember = raw.get("remember_key")
    if not isinstance(top_remember, bool):
        top_remember = DEFAULTS["remember_key"]

    profiles = []
    seen_ids = set()
    raw_profiles = raw.get("profiles")
    if isinstance(raw_profiles, list):
        for item in raw_profiles[:50]:
            if not isinstance(item, dict):
                continue
            base_url = item.get("base_url")
            model = item.get("model")
            if not isinstance(base_url, str) or not base_url.strip():
                continue
            if not isinstance(model, str) or not model.strip():
                continue
            profile_id = item.get("id")
            if not isinstance(profile_id, str) or not profile_id.strip() or profile_id.strip() in seen_ids:
                profile_id = uuid.uuid4().hex
            profile_id = profile_id.strip()
            seen_ids.add(profile_id)
            remember_key = item.get("remember_key")
            if not isinstance(remember_key, bool):
                remember_key = True
            profiles.append({
                "id": profile_id,
                "base_url": base_url.strip(),
                "model": model.strip(),
                "remember_key": remember_key,
            })

    if not profiles:
        profiles.append({
            "id": "default",
            "base_url": top_base_url,
            "model": top_model,
            "remember_key": top_remember,
        })

    active = raw.get("active_profile")
    if not isinstance(active, str) or active.strip() not in {item["id"] for item in profiles}:
        active = profiles[0]["id"]
    else:
        active = active.strip()
    active_profile = next(item for item in profiles if item["id"] == active)
    result["base_url"] = active_profile["base_url"]
    result["model"] = active_profile["model"]
    result["remember_key"] = active_profile["remember_key"]
    result["profiles"] = profiles
    result["active_profile"] = active
    return result


def load_config(path=None):
    path = Path(path) if path else config_path()
    if not path.exists():
        return copy.deepcopy(DEFAULTS)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return copy.deepcopy(DEFAULTS)
    return sanitize(raw)


def save_config(settings, path=None):
    path = Path(path) if path else config_path()
    clean = sanitize(settings)
    _write_json(path, clean)
    return clean

def _sharing_key(endpoint, controls_only):
    # Never persist a URL path that might contain a private identifier.
    scope = "controls" if controls_only else "screen"
    return hashlib.sha256(("v1|" + scope + "|" + endpoint).encode()).hexdigest()


def _sharing_keys():
    try:
        raw = (config_dir() / "sharing.json").read_text(encoding="utf-8")
        saved = json.loads(raw)
    except (FileNotFoundError, ValueError):
        return set()
    # Older builds stored just the most recently approved digest.
    if isinstance(saved, str):
        saved = [saved]
    if not isinstance(saved, list):
        return set()
    return {item for item in saved if isinstance(item, str) and len(item) == 64
            and all(c in "0123456789abcdef" for c in item)}


def sharing_allowed(endpoint, controls_only):
    try:
        return _sharing_key(endpoint, controls_only) in _sharing_keys()
    except OSError:
        return False


def remember_sharing(endpoint, controls_only):
    keys = _sharing_keys()
    keys.add(_sharing_key(endpoint, controls_only))
    _write_json(config_dir() / "sharing.json", sorted(keys))


def forget_sharing(endpoint=None, controls_only=False):
    path = config_dir() / "sharing.json"
    if endpoint is not None:
        keys = _sharing_keys()
        keys.discard(_sharing_key(endpoint, controls_only))
        if keys:
            _write_json(path, sorted(keys))
            return
    path.unlink(missing_ok=True)
