import asyncio
import inspect
import json
import random
import time
import traceback
import warnings
import zlib
from typing import Any, Dict, Optional, Tuple

import aiohttp
from aiohttp_socks import ProxyConnector

from .errors import DiscordUserException, InvalidTokenError
from .global_logger import _log

try:
    from curl_cffi import CurlError
    from curl_cffi.requests import AsyncSession as CurlAsyncSession

    try:
        from curl_cffi.const import CurlWsFlag
    except ImportError:
        from curl_cffi import CurlWsFlag

    try:
        from curl_cffi import WebSocketClosed, WebSocketError, WebSocketTimeout
    except ImportError:
        from curl_cffi.requests.errors import RequestsError as WebSocketError

        WebSocketClosed = WebSocketError
        WebSocketTimeout = TimeoutError

    HAS_CURL_CFFI = True
except ImportError:
    HAS_CURL_CFFI = False
    CurlError = Exception
    CurlWsFlag = None
    CurlAsyncSession = None
    WebSocketClosed = Exception
    WebSocketError = Exception
    WebSocketTimeout = TimeoutError

_ZLIB_SUFFIX = b"\x00\x00\xff\xff"
_FATAL_CLOSE_CODES = (4004, 4010, 4011, 4012, 4013, 4014)
_RESET_SESSION_CLOSE_CODES = (4007, 4009)
_TIME_SPENT_INTERVAL_SECONDS = 30 * 60


class _WsWrapper:
    def __init__(self, raw_ws: Any, is_curl: bool):
        self.raw_ws = raw_ws
        self.is_curl = is_curl
        self._send_lock = asyncio.Lock()
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed or bool(getattr(self.raw_ws, "closed", False))

    async def send_json(self, data: Any) -> None:
        async with self._send_lock:
            if self.is_curl:
                payload = json.dumps(data, ensure_ascii=False)
                if hasattr(self.raw_ws, "send_str") and inspect.iscoroutinefunction(self.raw_ws.send_str):
                    await self.raw_ws.send_str(payload)
                elif hasattr(self.raw_ws, "asend"):
                    if CurlWsFlag is not None:
                        await self.raw_ws.asend(payload.encode("utf-8"), flags=CurlWsFlag.TEXT)
                    else:
                        await self.raw_ws.asend(payload.encode("utf-8"))
                elif inspect.iscoroutinefunction(getattr(self.raw_ws, "send", None)):
                    if CurlWsFlag is not None:
                        await self.raw_ws.send(payload.encode("utf-8"), flags=CurlWsFlag.TEXT)
                    else:
                        await self.raw_ws.send(payload.encode("utf-8"))
                else:
                    fn = self.raw_ws.send
                    res = (
                        fn(payload.encode("utf-8"), flags=CurlWsFlag.TEXT)
                        if CurlWsFlag is not None
                        else fn(payload.encode("utf-8"))
                    )
                    if inspect.isawaitable(res):
                        await res
            else:
                await self.raw_ws.send_json(data)

    async def recv_frame(self) -> Tuple[str, Any, Any]:
        if self.is_curl:
            try:
                if hasattr(self.raw_ws, "arecv"):
                    payload, flags = await self.raw_ws.arecv()
                elif inspect.iscoroutinefunction(getattr(self.raw_ws, "recv", None)):
                    payload, flags = await self.raw_ws.recv()
                else:
                    res = self.raw_ws.recv()
                    payload, flags = (await res) if inspect.isawaitable(res) else res
            except WebSocketClosed as exc:
                self._closed = True
                code = getattr(exc, "code", None) or getattr(self.raw_ws, "close_code", None)
                return ("CLOSE", code, str(exc))
            except (WebSocketError, CurlError) as exc:
                self._closed = True
                code = getattr(self.raw_ws, "close_code", None)
                if code:
                    return ("CLOSE", code, str(exc))
                return ("ERROR", exc, None)

            if CurlWsFlag is not None and (flags & CurlWsFlag.CLOSE):
                self._closed = True
                code = getattr(self.raw_ws, "close_code", None)
                reason = getattr(self.raw_ws, "close_reason", "")
                if code is None and isinstance(payload, (bytes, bytearray)) and len(payload) >= 2:
                    code = int.from_bytes(payload[:2], "big")
                    if not reason and len(payload) > 2:
                        reason = payload[2:].decode("utf-8", errors="replace")
                return ("CLOSE", code, reason)
            if CurlWsFlag is not None and (flags & CurlWsFlag.BINARY):
                return ("BINARY", bytes(payload), None)
            text = payload.decode("utf-8") if isinstance(payload, (bytes, bytearray)) else payload
            return ("TEXT", text, None)

        msg = await self.raw_ws.receive()
        if msg.type == aiohttp.WSMsgType.TEXT:
            return ("TEXT", msg.data, None)
        if msg.type == aiohttp.WSMsgType.BINARY:
            return ("BINARY", msg.data, None)
        if msg.type == aiohttp.WSMsgType.CLOSE:
            self._closed = True
            return ("CLOSE", msg.data, msg.extra)
        if msg.type == aiohttp.WSMsgType.CLOSED:
            self._closed = True
            return ("CLOSE", self.raw_ws.close_code, None)
        if msg.type == aiohttp.WSMsgType.ERROR:
            self._closed = True
            return ("ERROR", self.raw_ws.exception(), None)
        return ("IGNORED", None, None)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self._closed = True
        try:
            if self.is_curl:
                reason_bytes = reason.encode("utf-8")
                close_fn = getattr(self.raw_ws, "aclose", None) or getattr(self.raw_ws, "close", None)
                if close_fn is None:
                    return
                try:
                    res = close_fn(code, reason_bytes)
                except TypeError:
                    res = close_fn()
                if inspect.isawaitable(res):
                    await res
            else:
                await self.raw_ws.close(code=code, message=reason.encode("utf-8"))
        except Exception:
            pass


class ConnectionState:
    def __init__(
        self,
        secret_token,
        handler_method,
        status,
        device,
        afk,
        proxy_uri,
        activity,
        ws_headers: Optional[Dict[str, str]] = None,
        capabilities: int = 1734653,
        impersonate: str = "chrome",
        init_timestamp: Optional[int] = None,
    ):
        self._secret_token = secret_token
        self._handler_method = handler_method
        self.websocket: Optional[_WsWrapper] = None
        self._heartbeat_interval = None
        self._device = device
        self._status = status
        self._activity = activity
        self._afk = afk
        self._proxy_uri = proxy_uri
        self._ws_headers = dict(ws_headers or {})
        self._capabilities = capabilities
        self._impersonate = impersonate
        self._init_timestamp = init_timestamp or int(time.time() * 1000)

        self._reconnect_delay = 3
        self._seq: Optional[int] = None
        self._session_id: Optional[str] = None
        self._resume_gateway_url: Optional[str] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._last_time_spent: float = time.monotonic()
        self._last_ack: float = time.monotonic()
        self._should_reconnect: bool = True
        self._use_curl_ws: bool = HAS_CURL_CFFI and CurlAsyncSession is not None

        if not HAS_CURL_CFFI:
            msg = (
                "Библиотека 'curl_cffi' не установлена — используется стандартный TLS-отпечаток aiohttp. "
                "Для маскировки под TLS-отпечаток Chrome рекомендуется: pip install curl_cffi"
            )
            _log.warning(msg)
            warnings.warn(msg, UserWarning, stacklevel=2)

    def _build_gateway_url(self) -> str:
        base = "wss://gateway.discord.gg"
        if self._session_id and self._seq is not None and self._resume_gateway_url:
            base = self._resume_gateway_url.rstrip("/")
        return f"{base}/?v=9&encoding=json&compress=zlib-stream"

    def _uses_qos_heartbeat(self) -> bool:
        return self._device.get("os") not in ("Android", "iOS")

    async def _send_heartbeat_once(self, ws: _WsWrapper) -> None:
        if self._uses_qos_heartbeat():
            payload = {
                "op": 40,
                "d": {
                    "qos": {
                        "ver": 27,
                        "active": True,
                        "reasons": ["foregrounded"],
                    },
                    "seq": self._seq,
                },
            }
        else:
            payload = {"op": 1, "d": self._seq}
        await ws.send_json(payload)

    async def _send_time_spent_once(self, ws: _WsWrapper) -> None:
        launch_id = self._device.get("client_launch_id")
        hb_session_id = self._device.get("client_heartbeat_session_id")
        if not (launch_id or hb_session_id):
            return
        payload = {
            "op": 41,
            "d": {
                "initialization_timestamp": self._init_timestamp,
                "session_id": hb_session_id,
                "client_launch_id": launch_id,
            },
        }
        await ws.send_json(payload)

    async def _send_heartbeat(self, ws: _WsWrapper):
        while not ws.closed:
            if not self._heartbeat_interval:
                await asyncio.sleep(1)
                continue
            sleep_for = max(1.0, (self._heartbeat_interval / 1000.0) * random.uniform(0.9, 0.98))
            await asyncio.sleep(sleep_for)
            if ws.closed:
                break
            try:
                if (
                    self._uses_qos_heartbeat()
                    and (time.monotonic() - self._last_time_spent) >= _TIME_SPENT_INTERVAL_SECONDS
                ):
                    await self._send_time_spent_once(ws)
                    self._last_time_spent = time.monotonic()
                await self._send_heartbeat_once(ws)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                _log.error(f"Heartbeat error: {e}")
                break

    def _decode_packet(self, kind: str, payload: Any, inflator: Any, buffer: bytearray) -> Optional[str]:
        if kind == "TEXT":
            return payload
        if kind == "BINARY":
            buffer.extend(payload)
            if len(payload) < 4 or payload[-4:] != _ZLIB_SUFFIX:
                return None
            raw = inflator.decompress(buffer)
            buffer.clear()
            return raw.decode("utf-8")
        return None

    async def _handle_close_code(self, code: Optional[int], reason: Any) -> None:
        _log.warning(f"Gateway closed connection: code={code}, reason={reason!r}")
        if code == 4004:
            self._should_reconnect = False
            await self._handler_method(4004)
            raise InvalidTokenError("Неверный токен")
        if code in _FATAL_CLOSE_CODES:
            self._should_reconnect = False
            raise DiscordUserException(f"Gateway закрыл соединение с фатальным кодом {code}: {reason}")
        if code in _RESET_SESSION_CLOSE_CODES:
            self._session_id = None
            self._seq = None
            self._resume_gateway_url = None

    async def _run_session(self, ws: _WsWrapper) -> None:
        inflator = zlib.decompressobj()
        buffer = bytearray()
        identified = False

        try:
            _log.info("Waiting for Gateway HELLO...")
            while not ws.closed:
                kind, payload, extra = await asyncio.wait_for(ws.recv_frame(), timeout=20.0)
                if kind == "CLOSE":
                    await self._handle_close_code(payload, extra)
                    return
                if kind == "ERROR":
                    _log.error(f"WebSocket error before HELLO: {payload}")
                    return
                try:
                    raw_text = self._decode_packet(kind, payload, inflator, buffer)
                except zlib.error as exc:
                    _log.warning(f"Decompression error before HELLO: {exc}")
                    buffer.clear()
                    return
                if raw_text is None:
                    continue

                msg = json.loads(raw_text)
                if msg.get("s") is not None:
                    self._seq = msg["s"]
                if msg.get("op") == 10:
                    self._heartbeat_interval = msg["d"]["heartbeat_interval"]
                    await self._handler_method(raw_text)
                    await self._send_heartbeat_once(ws)
                    self._heartbeat_task = asyncio.create_task(self._send_heartbeat(ws))
                    if self._session_id and self._seq is not None:
                        await self.resume()
                    else:
                        await self.identify()
                    identified = True
                    break
                await self._handler_method(raw_text)

            if not identified:
                return

            _log.info("Start listening!")
            while not ws.closed:
                kind, payload, extra = await ws.recv_frame()
                if kind == "CLOSE":
                    await self._handle_close_code(payload, extra)
                    break
                if kind == "ERROR":
                    _log.error(f"Error receiving message: {payload}")
                    break

                try:
                    raw_text = self._decode_packet(kind, payload, inflator, buffer)
                except zlib.error as exc:
                    _log.warning(f"Decompression error: {exc}")
                    buffer.clear()
                    await ws.close(code=4000)
                    break

                if raw_text is None:
                    continue

                msg = json.loads(raw_text)
                if msg.get("s") is not None:
                    self._seq = msg["s"]

                op = msg.get("op")
                if op == 0:
                    event_name = msg.get("t")
                    event_data = msg.get("d") or {}
                    if event_name == "READY":
                        self._session_id = event_data.get("session_id")
                        self._resume_gateway_url = event_data.get("resume_gateway_url")
                        if event_data.get("auth_token"):
                            self._secret_token = event_data["auth_token"]
                        if self._uses_qos_heartbeat():
                            await self._send_time_spent_once(ws)
                            self._last_time_spent = time.monotonic()
                            await self._send_heartbeat_once(ws)
                    await self._handler_method(raw_text)
                elif op == 1:
                    await self._send_heartbeat_once(ws)
                elif op == 7:
                    _log.info("Received RECONNECT opcode (7). Reconnecting...")
                    await ws.close(code=4000)
                    break
                elif op == 9:
                    resumable = bool(msg.get("d"))
                    _log.info(f"Received INVALIDATE_SESSION (resumable={resumable})")
                    if not resumable:
                        self._session_id = None
                        self._seq = None
                        self._resume_gateway_url = None
                    await ws.close(code=1000)
                    await asyncio.sleep(random.uniform(1.5, 4.5))
                    break
                elif op == 11:
                    self._last_ack = time.monotonic()
                    await self._handler_method(raw_text)
                else:
                    await self._handler_method(raw_text)
        finally:
            if self._heartbeat_task is not None:
                self._heartbeat_task.cancel()
                try:
                    await self._heartbeat_task
                except asyncio.CancelledError:
                    pass
                self._heartbeat_task = None
            self.websocket = None

    async def _connect_curl(self, uri: str) -> None:
        session_kwargs: Dict[str, Any] = {
            "impersonate": self._impersonate,
            "default_headers": False,
        }
        sig_init = inspect.signature(CurlAsyncSession.__init__).parameters
        if self._proxy_uri:
            if "proxies" in sig_init or "proxy" not in sig_init:
                session_kwargs["proxies"] = {"http": self._proxy_uri, "https": self._proxy_uri}
            else:
                session_kwargs["proxy"] = self._proxy_uri

        try:
            session = CurlAsyncSession(**session_kwargs)
        except TypeError:
            session_kwargs.pop("default_headers", None)
            session = CurlAsyncSession(**session_kwargs)

        async with session:
            ws_kwargs: Dict[str, Any] = {"headers": self._ws_headers}
            sig_ws = inspect.signature(session.ws_connect).parameters
            if "max_message_size" in sig_ws:
                ws_kwargs["max_message_size"] = 64 * 1024 * 1024
            if "timeout" in sig_ws:
                ws_kwargs["timeout"] = 30.0
            if "default_headers" in sig_ws:
                ws_kwargs["default_headers"] = False

            ws_conn = session.ws_connect(uri, **ws_kwargs)
            if hasattr(ws_conn, "__aenter__"):
                async with ws_conn as raw_ws:
                    self.websocket = _WsWrapper(raw_ws, is_curl=True)
                    await self._run_session(self.websocket)
            else:
                raw_ws = await ws_conn
                self.websocket = _WsWrapper(raw_ws, is_curl=True)
                try:
                    await self._run_session(self.websocket)
                finally:
                    await self.websocket.close()

    async def _connect_aiohttp(self, uri: str) -> None:
        session_timeout = aiohttp.ClientTimeout(total=None, connect=30)
        connector = ProxyConnector.from_url(self._proxy_uri) if self._proxy_uri else aiohttp.TCPConnector()
        async with aiohttp.ClientSession(connector=connector, timeout=session_timeout) as session:
            async with session.ws_connect(uri, max_msg_size=0, headers=self._ws_headers) as raw_ws:
                self.websocket = _WsWrapper(raw_ws, is_curl=False)
                await self._run_session(self.websocket)

    async def connect(self):
        self._should_reconnect = True
        while self._should_reconnect:
            uri = self._build_gateway_url()
            try:
                _log.info(
                    f"Connecting to {uri} with proxy {self._proxy_uri}"
                    if self._proxy_uri
                    else f"Connecting to {uri} without proxy"
                )
                if self._use_curl_ws and CurlAsyncSession is not None:
                    try:
                        await self._connect_curl(uri)
                    except CurlError as e:
                        if "403" in str(e) or "Refused WebSockets upgrade" in str(e):
                            _log.warning(
                                "curl_cffi WebSocket получил 403 при апгрейде; переключаемся на aiohttp "
                                "(для корректного TLS WebSocket обновите curl_cffi: pip install -U curl_cffi)."
                            )
                            self._use_curl_ws = False
                            await self._connect_aiohttp(uri)
                        else:
                            raise
                else:
                    await self._connect_aiohttp(uri)
            except (InvalidTokenError, DiscordUserException, asyncio.CancelledError):
                raise
            except (aiohttp.ClientError, CurlError) as e:
                _log.error(f"Connection error: {e}")
            except Exception as e:
                _log.error(f"Unexpected error: {e}")
                traceback.print_exc()

            if not self._should_reconnect:
                break
            _log.info("Session closed. Reconnecting...")
            await asyncio.sleep(self._reconnect_delay)

    async def identify(self):
        identify_payload = {
            "op": 2,
            "d": {
                "token": self._secret_token,
                "capabilities": self._capabilities,
                "properties": self._device,
                "presence": {
                    "status": "unknown",
                    "since": 0,
                    "activities": [],
                    "afk": False,
                },
                "compress": False,
                "client_state": {
                    "guild_versions": {},
                },
            },
        }
        _log.debug("Sending Gateway IDENTIFY")
        await self.websocket.send_json(identify_payload)

    async def resume(self):
        resume_payload = {
            "op": 6,
            "d": {
                "seq": self._seq,
                "session_id": self._session_id,
                "token": self._secret_token,
            },
        }
        _log.debug("Sending Gateway RESUME")
        await self.websocket.send_json(resume_payload)