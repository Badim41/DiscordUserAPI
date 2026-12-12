import base64
import copy
import json
import os
import re
import time
import uuid
from typing import Any, Dict, Optional

import httpx

try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession
    _HAS_CURL_CFFI = True
except ImportError:
    CurlAsyncSession = None
    _HAS_CURL_CFFI = False

DEFAULT_BUILD_NUMBER = 684317
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36"
)

_BUILD_NUMBER_CACHE: Dict[str, Any] = {"value": None, "ts": 0.0}
_BUILD_CACHE_TTL = 6 * 3600


class ClientDevice:
    web = {
        "os": "Windows",
        "browser": "Chrome",
        "device": "",
        "system_locale": "ru-RU",
        "has_client_mods": False,
        "browser_user_agent": DEFAULT_USER_AGENT,
        "browser_version": "144.0.0.0",
        "os_version": "10",
        "referrer": "",
        "referring_domain": "",
        "referrer_current": "",
        "referring_domain_current": "",
        "release_channel": "stable",
        "client_build_number": DEFAULT_BUILD_NUMBER,
        "client_event_source": None,
        "client_app_state": "focused",
    }
    windows = {
        "os": "Windows",
        "browser": "Chrome",
        "device": "",
        "system_locale": "ru-RU",
        "has_client_mods": False,
        "browser_user_agent": DEFAULT_USER_AGENT,
        "browser_version": "144.0.0.0",
        "os_version": "10",
        "referrer": "",
        "referring_domain": "",
        "referrer_current": "",
        "referring_domain_current": "",
        "release_channel": "stable",
        "client_build_number": DEFAULT_BUILD_NUMBER,
        "client_event_source": None,
        "client_app_state": "focused",
    }
    macos = {
        "os": "Mac OS X",
        "browser": "Discord Client",
        "release_channel": "stable",
        "client_version": "1.0.9253",
        "os_version": "24.4.0",
        "os_arch": "arm64",
        "app_arch": "arm64",
        "system_locale": "ru-RU",
        "has_client_mods": False,
        "browser_user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) discord/1.0.9253 Chrome/134.0.6998.205 Electron/35.3.0 Safari/537.36",
        "browser_version": "35.3.0",
        "client_build_number": DEFAULT_BUILD_NUMBER,
        "native_build_number": None,
        "client_event_source": None,
        "client_app_state": "focused",
    }
    linux = {
        "os": "Linux",
        "browser": "Discord Client",
        "release_channel": "stable",
        "client_version": "0.0.120",
        "os_version": "6.8.0-60-generic",
        "os_arch": "x64",
        "app_arch": "x64",
        "system_locale": "ru-RU",
        "has_client_mods": False,
        "browser_user_agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) discord/0.0.120 Chrome/134.0.6998.205 Electron/35.3.0 Safari/537.36",
        "browser_version": "35.3.0",
        "window_manager": "Hyprland,unknown",
        "distro": "Ubuntu 24.04.2 LTS",
        "client_build_number": DEFAULT_BUILD_NUMBER,
        "native_build_number": None,
        "client_event_source": None,
        "client_app_state": "focused",
    }
    android = {
        "os": "Android",
        "browser": "Discord Android",
        "device": "Pixel 8",
        "system_locale": "ru-RU",
        "client_version": "321.15 - rn",
        "release_channel": "googleRelease",
        "device_vendor_id": "a1234567-b89c-1234-d567-890123456789",
        "browser_user_agent": "",
        "browser_version": "",
        "os_version": "35",
        "client_build_number": 321015,
        "client_event_source": None,
        "design_id": 2,
    }
    ios = {
        "os": "iOS",
        "browser": "Discord iOS",
        "device": "iPhone17,3",
        "system_locale": "ru-RU",
        "client_version": "321.0",
        "release_channel": "stable",
        "device_vendor_id": "AFF0710F-CEC0-4671-B2CF-0A03D72B5FD0",
        "browser_user_agent": "",
        "browser_version": "",
        "os_version": "26.3",
        "client_build_number": 96963,
        "client_event_source": None,
        "design_id": 2,
    }


def generate_launch_signature() -> str:
    raw = bytearray(os.urandom(16))
    raw[6] = (raw[6] & 0x0F) | 0x40
    raw[8] = (raw[8] & 0x3F) | 0x80
    mod_bit_masks = (
        (1, 0x80),
        (2, 0x10),
        (3, 0x10),
        (4, 0x08),
        (5, 0x10),
        (6, 0x08),
        (8, 0x20),
        (9, 0x81),
        (11, 0x40),
        (12, 0x01),
        (14, 0x08),
    )
    for byte_idx, mask in mod_bit_masks:
        raw[byte_idx] &= ~mask
    return str(uuid.UUID(bytes=bytes(raw)))


def encode_super_properties(properties: Dict[str, Any]) -> str:
    raw_json = json.dumps(properties, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.b64encode(raw_json).decode("utf-8")


def decode_super_properties(encoded: str) -> Optional[Dict[str, Any]]:
    if not encoded or not isinstance(encoded, str):
        return None
    try:
        padded = encoded.strip()
        padding = len(padded) % 4
        if padding:
            padded += "=" * (4 - padding)
        raw = base64.b64decode(padded.encode("utf-8"))
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def get_header_ci(headers: Dict[str, str], name: str) -> Optional[str]:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def set_header_ci(headers: Dict[str, str], name: str, value: str) -> None:
    target = name.lower()
    for key in list(headers.keys()):
        if key.lower() == target:
            headers[key] = value
            return
    headers[name] = value


def extract_chrome_version(user_agent: Optional[str]) -> Optional[str]:
    if not user_agent:
        return None
    match = re.search(r"(?:Chrome|Chromium|Edg)/(\d+\.\d+\.\d+\.\d+)", user_agent)
    if match:
        return match.group(1)
    match_short = re.search(r"(?:Chrome|Chromium|Edg)/(\d+(?:\.\d+)*)", user_agent)
    return match_short.group(1) if match_short else None


def extract_chrome_major(sec_ch_ua: Optional[str]) -> Optional[str]:
    if not sec_ch_ua:
        return None
    match = re.search(r'"(?:Google Chrome|Chromium|Microsoft Edge)";v="(\d+)"', sec_ch_ua)
    return match.group(1) if match else None


async def fetch_latest_build_number(
    proxy_uri: Optional[str] = None,
    user_agent: Optional[str] = None,
    timeout: float = 10.0,
) -> Optional[int]:
    now = time.time()
    cached = _BUILD_NUMBER_CACHE.get("value")
    if cached and (now - _BUILD_NUMBER_CACHE.get("ts", 0.0)) < _BUILD_CACHE_TTL:
        return int(cached)

    ua = user_agent or DEFAULT_USER_AGENT
    req_headers = {"User-Agent": ua, "Accept": "text/html,application/javascript,*/*"}

    async def _fetch_text(url: str) -> Optional[str]:
        if _HAS_CURL_CFFI and CurlAsyncSession is not None:
            proxies = {"http": proxy_uri, "https": proxy_uri} if proxy_uri else None
            async with CurlAsyncSession(impersonate="chrome", proxies=proxies, timeout=timeout) as session:
                resp = await session.get(url, headers=req_headers)
                return resp.text if resp.status_code == 200 else None
        proxies = {"http://": proxy_uri, "https://": proxy_uri} if proxy_uri else None
        async with httpx.AsyncClient(http2=True, proxies=proxies, timeout=timeout, follow_redirects=True) as session:
            resp = await session.get(url, headers=req_headers)
            return resp.text if resp.status_code == 200 else None

    try:
        html = await _fetch_text("https://discord.com/login")
        if not html:
            return cached
        web_assets = re.findall(r'src="(/assets/web\.[^"]+\.js)"', html)
        all_assets = re.findall(r'src="(/assets/[^"]+\.js)"', html)
        candidates = []
        for path in web_assets + list(reversed(all_assets)):
            if path not in candidates:
                candidates.append(path)
        for asset_path in candidates[:5]:
            js_text = await _fetch_text(f"https://discord.com{asset_path}")
            if not js_text:
                continue
            match = re.search(r'buildNumber\W+(\d{5,7})', js_text) or re.search(
                r'"build_number"\s*:\s*"?(\d{5,7})"?', js_text
            )
            if match:
                build_num = int(match.group(1))
                _BUILD_NUMBER_CACHE["value"] = build_num
                _BUILD_NUMBER_CACHE["ts"] = now
                return build_num
    except Exception:
        pass
    return cached


def sync_device_properties(
    base_device: Dict[str, Any],
    headers: Dict[str, str],
    build_number: Optional[int] = None,
    client_launch_id: Optional[str] = None,
    launch_signature: Optional[str] = None,
    client_heartbeat_session_id: Optional[str] = None,
) -> Dict[str, Any]:
    raw_sp = get_header_ci(headers, "x-super-properties")
    decoded_sp = decode_super_properties(raw_sp) if raw_sp else None
    if decoded_sp is not None:
        return copy.deepcopy(decoded_sp)

    props = copy.deepcopy(base_device)
    ua = get_header_ci(headers, "user-agent")
    locale_hdr = get_header_ci(headers, "x-discord-locale")
    accept_lang = get_header_ci(headers, "accept-language")

    if locale_hdr:
        props["system_locale"] = locale_hdr.split(",")[0].strip()
    elif accept_lang:
        first_lang = accept_lang.split(",")[0].split(";")[0].strip()
        if first_lang:
            props["system_locale"] = first_lang

    browser_name = props.get("browser", "")
    if browser_name == "Chrome" and ua:
        props["browser_user_agent"] = ua
        chrome_ver = extract_chrome_version(ua)
        if chrome_ver:
            props["browser_version"] = chrome_ver
        props.setdefault("has_client_mods", False)
        props.setdefault("client_app_state", "focused")
        if build_number and build_number > 0:
            props["client_build_number"] = int(build_number)
    elif browser_name == "Discord Client":
        props.setdefault("has_client_mods", False)
        props.setdefault("client_app_state", "focused")
        if build_number and build_number > 0:
            props["client_build_number"] = int(build_number)
    elif browser_name == "Discord Android":
        if props.get("device_vendor_id") == "a1234567-b89c-1234-d567-890123456789":
            props["device_vendor_id"] = str(uuid.uuid4())
    elif browser_name == "Discord iOS":
        if props.get("device_vendor_id") == "AFF0710F-CEC0-4671-B2CF-0A03D72B5FD0":
            props["device_vendor_id"] = str(uuid.uuid4()).upper()

    if client_launch_id and not props.get("client_launch_id"):
        props["client_launch_id"] = client_launch_id
    if launch_signature and not props.get("launch_signature"):
        props["launch_signature"] = launch_signature
    if client_heartbeat_session_id and not props.get("client_heartbeat_session_id"):
        props["client_heartbeat_session_id"] = client_heartbeat_session_id

    return props
