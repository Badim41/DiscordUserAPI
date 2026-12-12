import copy
import inspect
import json
import time
import traceback
import urllib.parse
import uuid
import warnings
import zlib
from typing import Any, Dict, List, Optional

import aiofiles
import httpx

from discord_user.types import Emoji
from .connections import ConnectionState, HAS_CURL_CFFI, CurlAsyncSession
from .errors import DiscordRequestError, DiscordUserException, InvalidTokenError
from .global_logger import _log
from .types import SelfUserInfo, Activity
from .types.device import (
    ClientDevice,
    DEFAULT_USER_AGENT,
    decode_super_properties,
    encode_super_properties,
    extract_chrome_major,
    extract_chrome_version,
    fetch_latest_build_number,
    generate_launch_signature,
    get_header_ci,
    set_header_ci,
    sync_device_properties,
)
from .types.event_type import get_event_code
from .types.message import DiscordMessage
from .types.presence import PresenceStatus, Presence
from .types.slash_command import SlashCommand, SlashCommandMessage
from .utils.audio_utils import *
from .utils.mimetype_util import get_mimetype
from .utils.time_util import get_nonce


class Client:
    def __init__(
            self,
            secret_token: Optional[str] = None,
            status=PresenceStatus.ONLINE,
            device=ClientDevice.windows,
            afk=False,
            proxy_uri: str = None,
            cookie: str = None,
            discord_headers: Optional[Dict[str, str]] = None,
            fetch_build_number: bool = True,
            capabilities: int = 1734653,
    ):
        """
        :param secret_token: Секретный ключ аккаунта (может браться из discord_headers['authorization'])
        :param status: Статус (онлайн, офлайн, ...)
        :param device: Устройство (телефон, браузер ...)
        :param proxy_uri: str, SOCKS5/HTTP прокси
        :param cookie: str, строка Cookie (если не передана в discord_headers)
        :param discord_headers: dict, браузерные заголовки для HTTP и WebSocket
        :param fetch_build_number: bool, обновлять ли client_build_number со страницы Discord перед стартом
        :param capabilities: int, битовая маска capabilities для OP 2 IDENTIFY
        """
        if discord_headers is not None:
            self._discord_headers = dict(discord_headers)
        else:
            dev_os = (device or {}).get("os")
            if dev_os == "Android":
                default_ua = f"Discord-Android/{(device or {}).get('client_build_number', 321015)};RNA"
                self._discord_headers = {
                    "accept": "*/*",
                    "accept-language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
                    "user-agent": default_ua,
                }
            elif dev_os == "iOS":
                default_ua = f"Discord/{(device or {}).get('client_build_number', 96963)} CFNetwork/1568.300.101 Darwin/24.2.0"
                self._discord_headers = {
                    "accept": "*/*",
                    "accept-language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
                    "user-agent": default_ua,
                }
            else:
                default_ua = (device or {}).get("browser_user_agent") or DEFAULT_USER_AGENT
                self._discord_headers = {
                    "accept": "*/*",
                    "accept-language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
                    "origin": "https://discord.com",
                    "pragma": "no-cache",
                    "priority": "u=1, i",
                    "user-agent": default_ua,
                }

        auth_in_headers = get_header_ci(self._discord_headers, "authorization")
        if secret_token:
            self._secret_token = secret_token
            set_header_ci(self._discord_headers, "authorization", secret_token)
        elif auth_in_headers:
            self._secret_token = auth_in_headers
        else:
            raise ValueError("Необходимо передать secret_token или заголовок authorization в discord_headers")

        if cookie and not get_header_ci(self._discord_headers, "cookie"):
            set_header_ci(self._discord_headers, "cookie", cookie)

        self._on_start_handler = []
        self._message_handlers = []
        self._slash_command_message_handlers = []
        self._message_update_handlers = []
        self._status_update_handlers = []
        self._event_handlers = {}
        self._super_supplement_handlers = []
        self._session_replace_handlers = []
        self._passive_update_v2_handlers = []
        self._voice_state_handlers = []
        self._connection: ConnectionState = None
        self._status: str = status
        self._activity = []
        self._device = copy.deepcopy(device)
        self._ws_device: Dict[str, Any] = copy.deepcopy(device)
        self._afk: bool = afk
        self._proxy_uri: str = proxy_uri
        self._fetch_build_number: bool = fetch_build_number
        self._capabilities: int = capabilities
        self._init_timestamp: int = int(time.time() * 1000)
        self._client_launch_id: str = str(uuid.uuid4())
        self._client_heartbeat_session_id: str = str(uuid.uuid4())
        self._launch_signature: str = generate_launch_signature()
        self._last_validated_headers_sig: Optional[tuple] = None

        if self._proxy_uri:
            self.proxies = {'http': self._proxy_uri, 'https': self._proxy_uri}
            self._httpx_proxies = {'http://': self._proxy_uri, 'https://': self._proxy_uri}
        else:
            self.proxies = None
            self._httpx_proxies = None

        self.info: SelfUserInfo = None
        self._last_change_activity_time = 0
        self._validate_and_sync_headers(build_number=None)

    def _emit_warning(self, message: str) -> None:
        _log.warning(message)
        warnings.warn(message, UserWarning, stacklevel=3)

    def _validate_and_sync_headers(self, build_number: Optional[int] = None) -> None:
        auth_val = get_header_ci(self._discord_headers, "authorization")
        if auth_val and auth_val != self._secret_token:
            self._secret_token = auth_val
        elif not auth_val and self._secret_token:
            set_header_ci(self._discord_headers, "authorization", self._secret_token)

        sig = tuple(sorted((k.lower(), str(v)) for k, v in self._discord_headers.items()))
        should_warn = sig != self._last_validated_headers_sig
        self._last_validated_headers_sig = sig

        ua = get_header_ci(self._discord_headers, "user-agent")
        origin = get_header_ci(self._discord_headers, "origin")
        accept_lang = get_header_ci(self._discord_headers, "accept-language")
        raw_sp = get_header_ci(self._discord_headers, "x-super-properties")
        locale_hdr = get_header_ci(self._discord_headers, "x-discord-locale")
        tz_hdr = get_header_ci(self._discord_headers, "x-discord-timezone")
        cookie_hdr = get_header_ci(self._discord_headers, "cookie")
        sec_ch_ua = get_header_ci(self._discord_headers, "sec-ch-ua")
        sec_ch_mobile = get_header_ci(self._discord_headers, "sec-ch-ua-mobile")
        sec_ch_platform = get_header_ci(self._discord_headers, "sec-ch-ua-platform")

        is_browser_profile = self._device.get("browser") == "Chrome" or bool(ua and "Chrome/" in ua)
        missing = []

        if not ua:
            missing.append("user-agent")
            fallback_ua = self._device.get("browser_user_agent") or DEFAULT_USER_AGENT
            set_header_ci(self._discord_headers, "user-agent", fallback_ua)
            ua = fallback_ua
        if not accept_lang:
            missing.append("accept-language")
            set_header_ci(self._discord_headers, "accept-language", "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7")
        if not raw_sp:
            missing.append("x-super-properties")
        if not locale_hdr:
            missing.append("x-discord-locale")
            lang_value = get_header_ci(self._discord_headers, "accept-language") or "ru-RU"
            short_locale = lang_value.split(",")[0].split(";")[0].strip().split("-")[0] or "ru"
            set_header_ci(self._discord_headers, "x-discord-locale", short_locale)
        if not tz_hdr:
            missing.append("x-discord-timezone")
        if not cookie_hdr:
            missing.append("cookie")

        if is_browser_profile:
            if not origin:
                missing.append("origin")
                set_header_ci(self._discord_headers, "origin", "https://discord.com")
            if not sec_ch_ua:
                missing.append("sec-ch-ua")
            if not sec_ch_mobile:
                missing.append("sec-ch-ua-mobile")
            if not sec_ch_platform:
                missing.append("sec-ch-ua-platform")

        if should_warn and missing:
            self._emit_warning(
                "В discord_headers отсутствуют рекомендуемые заголовки (это повышает риск сброса сессии / 4004): "
                + ", ".join(missing)
            )

        self._ws_device = sync_device_properties(
            base_device=self._device,
            headers=self._discord_headers,
            build_number=build_number,
            client_launch_id=self._client_launch_id,
            launch_signature=self._launch_signature,
            client_heartbeat_session_id=self._client_heartbeat_session_id,
        )

        if not raw_sp:
            set_header_ci(self._discord_headers, "x-super-properties", encode_super_properties(self._ws_device))
        elif should_warn:
            decoded_sp = decode_super_properties(raw_sp)
            if decoded_sp is None:
                self._emit_warning("Заголовок x-super-properties не является корректным base64-JSON.")
            else:
                sp_build = decoded_sp.get("client_build_number")
                if isinstance(sp_build, int) and sp_build < 550000 and decoded_sp.get("browser") in ("Chrome", "Discord Client"):
                    self._emit_warning(
                        f"client_build_number={sp_build} в x-super-properties выглядит устаревшим — возможен мгновенный отказ 4004."
                    )
                sp_ua = decoded_sp.get("browser_user_agent")
                if sp_ua and ua and sp_ua != ua:
                    self._emit_warning(
                        "user-agent в заголовках не совпадает с browser_user_agent внутри x-super-properties."
                    )

        if should_warn:
            ua_ver = extract_chrome_version(ua)
            ua_major = ua_ver.split(".")[0] if ua_ver else None
            ch_major = extract_chrome_major(sec_ch_ua)
            if ua_major and ch_major and ua_major != ch_major:
                self._emit_warning(
                    f"Несовпадение версий браузера: user-agent Chrome/{ua_major} != sec-ch-ua v=\"{ch_major}\"."
                )
            if self._ws_device.get("os") in ("Android", "iOS") and ua and "Chrome/" in ua:
                self._emit_warning(
                    f"Профиль x-super-properties/device ({self._ws_device.get('os')}) конфликтует с браузерным user-agent ({ua})."
                )

        self._last_validated_headers_sig = tuple(
            sorted((k.lower(), str(v)) for k, v in self._discord_headers.items())
        )

    def _build_ws_headers(self) -> Dict[str, str]:
        ws_headers: Dict[str, str] = {}
        canonical_names = (
            ("pragma", "Pragma"),
            ("cache-control", "Cache-Control"),
            ("user-agent", "User-Agent"),
            ("origin", "Origin"),
            ("accept-language", "Accept-Language"),
        )
        for lower_name, title_name in canonical_names:
            val = get_header_ci(self._discord_headers, lower_name)
            if val:
                ws_headers[title_name] = val

        ws_headers.setdefault("Pragma", "no-cache")
        ws_headers.setdefault("Cache-Control", "no-cache")
        ws_headers.setdefault("Accept-Encoding", "gzip, deflate, br")

        ua = ws_headers.get("User-Agent", "")
        is_browser_ws = self._ws_device.get("browser") in ("Chrome", "Discord Client") or "Chrome/" in ua
        if is_browser_ws:
            ws_headers.setdefault("Origin", "https://discord.com")
        return ws_headers

    def _prepare_rest_headers(self, has_body: bool = True, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        self._validate_and_sync_headers(build_number=None)
        headers = dict(self._discord_headers)
        if not has_body:
            for key in list(headers.keys()):
                if key.lower() == "content-type":
                    del headers[key]
        if extra:
            for key, val in extra.items():
                set_header_ci(headers, key, val)
        return headers

    def _get_impersonate_profile(self) -> str:
        ua = (get_header_ci(self._discord_headers, "user-agent") or "").lower()
        if "safari" in ua and "chrome" not in ua and "chromium" not in ua:
            return "safari"
        if "edge" in ua or "edg/" in ua:
            return "edge"
        return "chrome"

    async def _request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        json_data: Any = None,
        data: Any = None,
        include_discord_headers: bool = True,
    ):
        has_body = json_data is not None or data is not None
        req_headers = (
            dict(headers)
            if headers is not None
            else (self._prepare_rest_headers(has_body=has_body) if include_discord_headers else {})
        )

        if HAS_CURL_CFFI and CurlAsyncSession is not None:
            session_kwargs: Dict[str, Any] = {"impersonate": self._get_impersonate_profile()}
            if self._proxy_uri:
                sig_init = inspect.signature(CurlAsyncSession.__init__).parameters
                if "proxies" in sig_init:
                    session_kwargs["proxies"] = self.proxies
                elif "proxy" in sig_init:
                    session_kwargs["proxy"] = self._proxy_uri
            async with CurlAsyncSession(**session_kwargs) as session:
                return await session.request(
                    method,
                    url,
                    headers=req_headers,
                    params=params,
                    json=json_data,
                    data=data,
                )

        async with httpx.AsyncClient(
            http2=True,
            proxies=self._httpx_proxies,
        ) as session:
            return await session.request(
                method,
                url,
                headers=req_headers,
                params=params,
                json=json_data,
                data=data,
            )

    # Декораторы для регистрации обработчиков
    async def start_polling(self):
        latest_build = None
        if self._fetch_build_number and not get_header_ci(self._discord_headers, "x-super-properties"):
            latest_build = await fetch_latest_build_number(
                proxy_uri=self._proxy_uri,
                user_agent=get_header_ci(self._discord_headers, "user-agent"),
            )
        self._validate_and_sync_headers(build_number=latest_build)

        self._connection = ConnectionState(
            secret_token=self._secret_token,
            handler_method=self._handle_ws_event,
            status=self._status,
            device=self._ws_device,
            afk=self._afk,
            proxy_uri=self._proxy_uri,
            activity=self._activity,
            ws_headers=self._build_ws_headers(),
            capabilities=self._capabilities,
            impersonate=self._get_impersonate_profile(),
            init_timestamp=self._init_timestamp,
        )
        await self._connection.connect()

    def event_handler(self, event_code):
        def decorator(func):
            if event_code not in self._event_handlers:
                self._event_handlers[event_code] = []
            self._event_handlers[event_code].append(func)
            return func

        return decorator

    def message_handler(self, func):
        self._message_handlers.append(func)
        return func

    def voice_status_handler(self, func):
        self._voice_state_handlers.append(func)
        return func

    def slash_command_handler(self, func):
        self._slash_command_message_handlers.append(func)
        return func

    def message_update_handler(self, func):
        self._message_update_handlers.append(func)
        return func

    def on_start(self, func):
        self._on_start_handler.append(func)
        return func

    def status_update_handler(self, func):
        self._status_update_handlers.append(func)
        return func

    async def _handle_ws_event(self, data):
        try:
            if isinstance(data, bytes):
                try:
                    decompressed_data = zlib.decompress(data)
                    message = json.loads(decompressed_data.decode('utf-8'))
                except zlib.error as e:
                    _log.warning("Decompression error:", e)
                    return
            elif isinstance(data, str):
                message = json.loads(data)
            elif data is None:
                _log.warning("Received empty WebSocket payload; skipping")
                return
            elif data == 4004:
                raise InvalidTokenError("Неверный токен")
            else:
                _log.debug(f"Message {data} with type: {type(data)} ignored")
                return

            op = message.get('op')
            if op == 0:  # Dispatch event
                event = message.get('t')
                event_code = get_event_code(event)
                event_data = message['d']

                if event == 'READY':
                    _log.log(msg=f"Уровень логирования: {_log.level}", level=_log.level)
                    refreshed_token = event_data.get('auth_token')
                    if refreshed_token:
                        self._secret_token = refreshed_token
                        set_header_ci(self._discord_headers, "authorization", refreshed_token)
                    self.info = SelfUserInfo(event_data)
                    if (
                        self._status != PresenceStatus.ONLINE
                        or self._activity
                        or self._afk
                    ):
                        await self._connection.websocket.send_json({
                            "op": 3,
                            "d": {
                                "status": self._status,
                                "since": 0,
                                "activities": self._activity,
                                "afk": self._afk,
                            },
                        })
                    for handler in self._on_start_handler:
                        await handler()
                elif event == 'MESSAGE_UPDATE':
                    for handler in self._message_update_handlers:
                        message = DiscordMessage(event_data)
                        await handler(message)
                elif event == 'MESSAGE_CREATE':
                    if event_data.get('interaction_metadata', None):  # slash command message
                        for handler in self._slash_command_message_handlers:
                            message = SlashCommandMessage(event_data)
                            await handler(message)
                    else:
                        for handler in self._message_handlers:
                            message = DiscordMessage(event_data)
                            await handler(message)
                elif event == 'VOICE_STATE_UPDATE':
                    for handler in self._voice_state_handlers:
                        await handler(event_data)
                elif event == 'PRESENCE_UPDATE':
                    for handler in self._status_update_handlers:
                        activity = Presence(event_data)
                        await handler(activity)
                elif event_code and event_code in self._event_handlers:
                    for handler in self._event_handlers[event_code]:
                        await handler(event_data)
                elif not event_code:
                    _log.debug(f"Received unknown event: {event}: {event_data}")
            elif op == 10:
                if self._connection is not None:
                    self._connection._heartbeat_interval = message['d']['heartbeat_interval']
            elif op == 11:
                pass  # Операция, подтверждающая отправленный heartbeat
            else:
                _log.debug(f"Received operation: {op} with data: {message})")
        except (InvalidTokenError, DiscordUserException):
            raise
        except Exception:
            _log.warning("Пропущена необработанная ошибка:")
            traceback.print_exc()

    # ================== attachments =========================
    async def _get_upload_url(self, channel_id, file_path: str):
        url = f"https://discord.com/api/v9/channels/{channel_id}/attachments"

        files = [
            {
                "filename": os.path.basename(file_path),
                "file_size": os.path.getsize(file_path),
                "is_clip": False
            }
        ]

        payload = {
            "files": files
        }
        response = await self._request("POST", url, json_data=payload)
        if response.status_code == 200:
            try:
                return response.json()
            except Exception:
                raise DiscordRequestError(
                    f"Ошибка при получении ссылки. Код ошибки: {response.status_code}"
                )
        else:
            raise DiscordRequestError(
                f"Ошибка при получении ссылки. Статус ошибки: {response.status_code}: {response.text}"
            )

    async def _create_attachment(self, channel_id, file_path, mimetype=None):
        filename = os.path.basename(file_path)

        if not mimetype:
            mimetype = get_mimetype(file_path)

        async with aiofiles.open(file_path, 'rb') as f:
            audio_data = await f.read()

        json_data_upload = await self._get_upload_url(channel_id=channel_id, file_path=file_path)
        upload_url = json_data_upload['attachments'][0]['upload_url']

        files = {
            "file": (filename, audio_data, mimetype)
        }
        upload_headers = {
            "origin": "https://discord.com",
            "user-agent": get_header_ci(self._discord_headers, "user-agent") or DEFAULT_USER_AGENT,
        }

        async with httpx.AsyncClient(
                http2=True,
                headers=upload_headers,
                proxies=self._httpx_proxies
        ) as client:
            response = await client.put(upload_url, files=files)

            if response.status_code == 200:
                _ = response.text
                return json_data_upload
            else:
                raise DiscordRequestError(
                    f"Ошибка при создании attachment. Статус ошибки: {response.status_code}: {response.text}"
                )

    # ================== POST REQUESTS =========================
    async def use_slash_command(self, slash_command: SlashCommand, force_multipart_form_data=False):
        url = 'https://discord.com/api/v9/interactions'

        json_data = slash_command.to_json()
        if json.loads(json_data).get("type", None) == 2 or force_multipart_form_data:
            content_type = 'multipart/form-data; boundary=----WebKitFormBoundary2X3yiJ1GSW21psnT'
            payload = (
                '------WebKitFormBoundary2X3yiJ1GSW21psnT\n'
                'Content-Disposition: form-data; name="payload_json"\n\n'
                f'{json_data}\n'
                '------WebKitFormBoundary2X3yiJ1GSW21psnT--'
            )
        else:
            content_type = 'application/json'
            payload = json_data

        headers = self._prepare_rest_headers(has_body=True, extra={"content-type": content_type})
        response = await self._request("POST", url, headers=headers, data=payload)
        if response.status_code != 204:
            text = None
            try:
                text = response.json()
            except Exception:
                pass
            raise DiscordRequestError(
                f"Ошибка при отправке слэш-команды: {text}. Код ошибки: {response.status_code}")

    async def change_activity(self, activity: Activity, status: str, ignore_limit=False):
        if not ignore_limit and time.time() - self._last_change_activity_time < 20:
            return
        if status not in PresenceStatus.status_list:
            raise TypeError(f"status должен быть одним из {PresenceStatus.status_list}")
        self._status = status
        if not self._connection or not self._connection.websocket or self._connection.websocket.closed:
            return
        self._last_change_activity_time = time.time()
        raw_activity = activity.to_dict()
        activities = raw_activity if isinstance(raw_activity, list) else [raw_activity]
        activity_json = {
            "op": 3,
            "d": {
                "status": status,
                "since": 0,
                "activities": activities,
                "afk": self._afk
            }
        }
        await self._connection.websocket.send_json(activity_json)

    async def send_voice(self, chat_id, audio_path) -> DiscordMessage:
        url = f"https://discord.com/api/v9/channels/{chat_id}/messages"

        audio_path_mp3 = convert_audio(original_audio_path=audio_path, audio_format="mp3")

        duration_secs = get_audio_duration(audio_path_mp3)
        waveform_data = generate_waveform(audio_path_mp3)

        attachments_json_data = await self._create_attachment(channel_id=chat_id, file_path=audio_path_mp3)
        uploaded_filename = attachments_json_data['attachments'][0]['upload_filename']

        if not audio_path == audio_path_mp3:
            os.remove(audio_path_mp3)

        payload = {
            "nonce": get_nonce(),
            "type": 0,
            "flags": 8192,
            "attachments": [{
                "id": "0",
                "filename": "voice-message.mp3",
                "uploaded_filename": uploaded_filename,
                "duration_secs": duration_secs,
                "waveform": waveform_data
            }]
        }

        response = await self._request("POST", url, json_data=payload)
        if response.status_code == 200:
            try:
                return DiscordMessage(response.json())
            except Exception as e:
                raise DiscordRequestError(f"Ошибка при обработке ответа: {e}")
        else:
            raise DiscordRequestError(
                f"Ошибка при отправке аудио. Статус ошибки: {response.status_code}: {response.text}")

    async def send_message(self, chat_id, text="", file_path=None, reply_message: DiscordMessage = None,
                           replied_user=False) -> DiscordMessage:
        url = f"https://discord.com/api/v9/channels/{chat_id}/messages"

        payload = {
            "mobile_network_type": "unknown",
            "type": 0,
            "content": text,
            "nonce": get_nonce(),
            "tts": False,
            "flags": 0
        }
        if reply_message:
            payload["message_reference"] = {
                "channel_id": reply_message.channel_id,
                "message_id": reply_message.message_id
            }
            if reply_message.guild_id:
                payload["message_reference"]["guild_id"] = reply_message.guild_id
            payload["allowed_mentions"] = {"parse": ["users", "roles", "everyone"], "replied_user": replied_user}

        if file_path:
            attachments_json_data = await self._create_attachment(channel_id=chat_id, file_path=file_path)
            uploaded_filename = attachments_json_data['attachments'][0]['upload_filename']
            payload["attachments"] = [{
                "id": "0",
                "filename": os.path.basename(file_path),
                "uploaded_filename": uploaded_filename
            }]

        _log.debug(f"payload send_message: {payload}")
        response = await self._request("POST", url, json_data=payload)
        if response.status_code == 200:
            response_text = None
            try:
                response_text = response.json()
                return DiscordMessage(response_text)
            except Exception:
                pass
            raise DiscordRequestError(
                f"Ошибка при отправке сообщения: {response_text}. Код ошибки: {response.status_code}")
        else:
            raise DiscordRequestError(
                f"Ошибка при отправке сообщения. Статус ошибки: {response.status_code}: {response.text}")

    async def send_typing(self, chat_id) -> int:
        url = f"https://discord.com/api/v9/channels/{chat_id}/typing"

        response = await self._request("POST", url)
        if response.status_code == 204:
            return response.status_code
        else:
            raise DiscordRequestError(
                f"Ошибка при отправке typing. Статус ошибки: {response.status_code}: {response.text}")

    async def delete_message(self, chat_id, message_id):
        url = f"https://discord.com/api/v9/channels/{chat_id}/messages/{message_id}"

        response = await self._request("DELETE", url)
        if response.status_code == 204:
            return
        else:
            raise DiscordRequestError(
                f"Ошибка при удалении сообщения. Статус ошибки: {response.status_code}: {response.text}")

    async def set_reaction(self, chat_id, message_id, reaction: [Emoji, str]):
        if isinstance(reaction, str):
            emoji_str = urllib.parse.quote(reaction, safe="")
        elif isinstance(reaction, Emoji):
            emoji_str = f"{urllib.parse.quote(str(reaction.name), safe='')}:{reaction.id}"
        else:
            raise TypeError("reaction должен быть str или Emoji")
        url = f"https://discord.com/api/v9/channels/{chat_id}/messages/{message_id}/reactions/{emoji_str}/%40me"
        params = {"location": "Message Reaction Picker", "type": "0"}

        response = await self._request("PUT", url, params=params)
        if response.status_code == 204:
            return
        else:
            raise DiscordRequestError(
                f"Ошибка при установки реакции. Статус ошибки: {response.status_code}: {response.text}")

    async def remove_reaction(self, chat_id, message_id, reaction: [Emoji, str]):
        if isinstance(reaction, str):
            emoji_str = urllib.parse.quote(reaction, safe="")
        elif isinstance(reaction, Emoji):
            emoji_str = f"{urllib.parse.quote(str(reaction.name), safe='')}:{reaction.id}"
        else:
            raise TypeError("reaction должен быть str или Emoji")
        url = f"https://discord.com/api/v9/channels/{chat_id}/messages/{message_id}/reactions/{emoji_str}/%40me"
        params = {"location": "Message Inline Button", "burst": "false"}

        response = await self._request("DELETE", url, params=params)
        if response.status_code == 204:
            return
        else:
            raise DiscordRequestError(
                f"Ошибка при удалении реакции. Статус ошибки: {response.status_code}: {response.text}")

    async def get_messages(self, chat_id, limit: [int, str] = 50) -> List[DiscordMessage]:
        url = f"https://discord.com/api/v9/channels/{chat_id}/messages"
        querystring = {"limit": str(limit)}

        response = await self._request("GET", url, params=querystring)
        if response.status_code == 200:
            response_text = None
            try:
                response_text = response.json()
                return [DiscordMessage(json_data) for json_data in response_text]
            except Exception:
                pass
            raise DiscordRequestError(
                f"Ошибка при получении сообщений: {response_text}. Код ошибки: {response.status_code}")
        else:
            raise DiscordRequestError(
                f"Ошибка при получении сообщений. Статус ошибки: {response.status_code}: {response.text}")

    async def _check_ip(self):
        # главное сюда 'authorization' не передавать :)
        response = await self._request("GET", "http://icanhazip.com", include_discord_headers=False)
        if response.status_code == 200:
            text = response.text
            print("ip:", text)
            return text
        else:
            raise DiscordRequestError(
                f"Ошибка при получении IP. Статус ошибки: {response.status_code}: {response.text}")
