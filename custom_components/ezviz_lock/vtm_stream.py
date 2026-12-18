"""门锁取流：走萤石 App 的 VTM 中转通道（不依赖开放平台取流接口）。

为什么需要它
------------
开放平台的 ``/api/lapp/v2/live/address/get`` 属于「接口拉流服务」，
账号套餐到期后不可用。App 走的则是另一套：登录后云端给一个 VTM 中转地址
与取流令牌，App 连中转服务器、请求推流、把设备码流转发下来。

本模块用纯标准库复现这一段（登录 → 取 VTM 信息 → 取令牌 → TCP 收流），
只做「拿字节」，不关心码流内容；解码与转封装仍交给调用方的 ffmpeg。

协议要点（8 字节包头）
----------------------
``magic(1) channel(1) length(2) sequence(2) message_code(2)``，全部大端。
``magic`` 固定 ``0x24``；``channel`` 0=控制消息、1=直播流、2=回放流。
请求推流是往控制通道发 ``STREAMINFO_REQ(315)``，内容是几个 protobuf 字段；
服务器会陆续回 ``STREAMINFO_RSP(316)``，之后流通道才开始出数据。

注意：连上 TCP 不等于有流。必须先发 ``STREAMINFO_REQ``，
否则一直读不到东西（服务器不会主动推）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import struct
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode

import aiohttp

_LOGGER = logging.getLogger(__name__)

# ---- VTM 协议常量 ---------------------------------------------------------
VTM_MAGIC = 0x24
VTM_HEADER_SIZE = 8
CH_MESSAGE = 0
CH_STREAM = 1
CH_PLAYBACK = 2
CODE_STREAMINFO_REQ = 315
CODE_STREAMINFO_RSP = 316

# 客户端标识：沿用抓包中 App 上报的版本号，服务器按此选路
CLIENT_VERSION = "v3.6.3.20221124"

# 流里明文 MPEG-PS 的起始码。TCP 刚连上时头部可能带一段非明文数据，
# 从第一个 PS pack 起才是可直接解码的码流。
PS_START_CODE = b"\x00\x00\x01\xba"

DEFAULT_VTM_PORT = 8554
CONNECT_TIMEOUT = 15
STREAMINFO_TIMEOUT = 12


class VtmError(RuntimeError):
    """取流失败（网络、协议、或服务器拒绝）。"""


# ---------------------------------------------------------------------------
# protobuf 最小编码（只覆盖 StreamInfoReq 用到的几种）
# ---------------------------------------------------------------------------
def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        bits = value & 0x7F
        value >>= 7
        out.append(bits | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _key(field: int, wire: int) -> bytes:
    return _varint((field << 3) | wire)


def _pb_string(field: int, text: str) -> bytes:
    raw = text.encode()
    return _key(field, 2) + _varint(len(raw)) + raw


def _pb_int(field: int, value: int) -> bytes:
    return _key(field, 0) + _varint(value)


def _build_streaminfo_request(url: str, *, stream_key: str | None = None,
                              timeout_s: int | None = None) -> bytes:
    """组 StreamInfoReq：1=流地址 2=推流密钥 3/6=客户端版本 4=固定 0 8=超时秒数。"""
    parts = [_pb_string(1, url)]
    if stream_key:
        parts.append(_pb_string(2, stream_key))
    parts.extend([
        _pb_string(3, CLIENT_VERSION),
        _pb_int(4, 0),
        _pb_string(6, CLIENT_VERSION),
    ])
    if timeout_s:
        parts.append(_pb_int(8, timeout_s))
    return b"".join(parts)


def _encode_packet(body: bytes, *, channel: int, code: int, seq: int = 0) -> bytes:
    header = struct.pack(">BBHHH", VTM_MAGIC, channel & 0xFF, len(body), seq & 0xFFFF, code)
    return header + body


def _decode_header(header: bytes) -> tuple[int, int, int, int]:
    magic, channel, length, seq, code = struct.unpack(">BBHHH", header)
    if magic != VTM_MAGIC:
        raise VtmError(f"包头魔数不符：0x{magic:02x}")
    return channel, length, seq, code


# ---------------------------------------------------------------------------
# 会话：登录 + 拿 VTM 地址与令牌
# ---------------------------------------------------------------------------
@dataclass
class VtmEndpoint:
    """一次取流所需的全部上下文。"""

    host: str
    port: int
    stream_biz: str
    token: str
    serial: str


class VtmSession:
    """维护 App 侧会话，按需刷新登录与令牌。

    凭据沿用集成里已有的 App 配置文件（与消息通道同源），不额外存密钥。
    """

    def __init__(self, session: aiohttp.ClientSession, config: dict[str, Any]) -> None:
        self._session = session
        self._account = str(config.get("account") or "")
        self._password_md5 = str(config.get("password_md5") or "")
        self._feature_code = str(config.get("feature_code") or "")
        self._session_id = ""
        self._sign = ""
        self._serial = ""
        self._host = ""
        self._port = DEFAULT_VTM_PORT
        self._stream_biz = ""
        self._tokens: list[str] = []
        self._lock = asyncio.Lock()
        self._acquired_at = 0.0

    # -- 对外 ---------------------------------------------------------------
    async def async_endpoint(self, serial: str) -> VtmEndpoint:
        """返回可用端点；会话或令牌过期会自动重取。"""
        async with self._lock:
            stale = time.time() - self._acquired_at > 3000  # 令牌按 50 分钟保守轮换
            if not self._session_id or self._serial.upper() != serial.upper() or stale:
                await self._async_login()
                await self._async_load_device(serial)
                await self._async_load_tokens()
                self._acquired_at = time.time()
            if not self._tokens:
                await self._async_load_tokens()
            return VtmEndpoint(
                host=self._host,
                port=self._port,
                stream_biz=self._stream_biz,
                token=self._tokens[0],
                serial=self._serial,
            )

    def invalidate(self) -> None:
        """取流失败时调用，下次强制重新握手。"""
        self._acquired_at = 0.0

    # -- 便捷出口 -----------------------------------------------------------
    async def async_live_url(self, serial: str, *, channel_no: int = 1) -> str:
        """直播流地址。"""
        endpoint = await self.async_endpoint(serial)
        return build_stream_url(endpoint, playback=False, channel=channel_no)

    async def async_playback_url(
        self, serial: str, start_ms: int, end_ms: int, *, channel_no: int = 1
    ) -> str:
        """回放流地址（时间按设备本地时钟的字面值上报）。"""
        endpoint = await self.async_endpoint(serial)
        begin = native_time(datetime.fromtimestamp(start_ms / 1000))
        end = native_time(datetime.fromtimestamp(end_ms / 1000))
        return build_stream_url(
            endpoint, playback=True, channel=channel_no, begin=begin, end=end
        )

    # -- 内部 ---------------------------------------------------------------
    async def _async_login(self) -> None:
        body = {
            "account": self._account,
            "password": self._password_md5,
            "featureCode": self._feature_code,
            "msgType": "0",
            "bizType": "",
        }
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "okhttp/3.12.0",
            "clientType": "3",
            "featureCode": self._feature_code,
        }
        try:
            async with self._session.post(
                "https://api.ys7.com/v3/users/login/v3",
                data=body,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=CONNECT_TIMEOUT),
            ) as resp:
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise VtmError(f"App 登录请求失败：{err}") from err

        meta = data.get("meta") or {}
        if str(meta.get("code")) != "200":
            raise VtmError(f"App 登录被拒：{meta}")
        info = data.get("sessionInfo") or {}
        sid = str(info.get("sessionId") or "")
        if not sid:
            raise VtmError("App 登录未返回 sessionId")
        self._session_id = sid
        self._sign = _jwt_sign(sid)
        _LOGGER.debug("VTM 会话登录成功")

    async def _async_load_device(self, serial: str) -> None:
        try:
            async with self._session.get(
                "https://api.ys7.com/v3/devices",
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=CONNECT_TIMEOUT),
            ) as resp:
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise VtmError(f"取设备信息失败：{err}") from err

        cams = data.get("cameraInfos") or []
        target = None
        for cam in cams:
            if str(cam.get("deviceSerial", "")).upper() == serial.upper():
                target = cam
                break
        if target is None:
            raise VtmError(f"账号下未找到设备 {serial}")

        vtm = target.get("vtmInfo") or {}
        host = str(vtm.get("externalIp") or vtm.get("domain") or "").strip()
        port = vtm.get("port") or DEFAULT_VTM_PORT
        if not host:
            raise VtmError("设备信息里没有 VTM 地址")
        self._host = host
        self._port = int(port)
        self._stream_biz = str(target.get("streamBizUrl") or "")
        self._serial = str(target.get("deviceSerial") or serial)

    async def _async_load_tokens(self) -> None:
        url = (
            "https://auth.ys7.com/vtdutoken2"
            f"?ssid={self._session_id}&sign={self._sign}"
        )
        try:
            async with self._session.get(
                url, headers=self._headers(), timeout=aiohttp.ClientTimeout(total=CONNECT_TIMEOUT)
            ) as resp:
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise VtmError(f"取流令牌失败：{err}") from err

        tokens = data.get("tokens") or []
        if not tokens:
            raise VtmError("取流令牌为空")
        self._tokens = [str(t) for t in tokens]

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": "okhttp/3.12.0",
            "clientType": "3",
            "featureCode": self._feature_code,
            "sessionId": self._session_id,
        }


def _jwt_sign(token: str) -> str:
    """从 JWT 载荷里取 ``s`` 字段（取令牌接口要求）。"""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        sign = claims.get("s")
        if not sign:
            raise ValueError("缺少 s 字段")
        return str(sign)
    except (IndexError, ValueError, json.JSONDecodeError) as err:
        raise VtmError(f"无法解析会话令牌：{err}") from err


# ---------------------------------------------------------------------------
# 地址拼装
# ---------------------------------------------------------------------------
def build_stream_url(endpoint: VtmEndpoint, *, playback: bool, channel: int = 1,
                     begin: str | None = None, end: str | None = None) -> str:
    """拼 ``ysproto://`` 地址。

    直播用 ``/live``；回放用 ``/playback`` 并带上起止时间。

    时间格式是 ``yyyyMMddTHHmmssZ``，但那个 ``Z`` **只是字面量、不表示 UTC**，
    服务器按设备本地时钟理解。传 UTC 值会被拒（result=5402）。
    调用方用 :func:`native_time` 把本地时间格式化好再传进来。
    """
    biz = parse_qsl(endpoint.stream_biz, keep_blank_values=True)
    params = list(biz) + [
        ("dev", endpoint.serial),
        ("chn", str(channel)),
        ("stream", "1"),
        ("cln", "3"),
        ("isp", "0"),
        ("auth", "1"),
        ("ssn", endpoint.token),
        ("vip", "0"),
        ("timestamp", str(int(time.time() * 1000))),
    ]
    if playback:
        if not begin or not end:
            raise VtmError("回放必须提供起止时间")
        params.extend([
            ("begin", begin),
            ("end", end),
            ("serial", endpoint.serial),
            ("etp", "1"),
            ("rnd", str(random.randint(10_000_000, 99_999_999))),
        ])
    path = "playback" if playback else "live"
    query = urlencode(params)
    return f"ysproto://{endpoint.host}:{endpoint.port}/{path}?{query}"


def native_time(moment: datetime) -> str:
    """把时间格式化成服务器要的 ``yyyyMMddTHHmmssZ``（本地时钟字面值）。"""
    return moment.strftime("%Y%m%dT%H%M%SZ")


# ---------------------------------------------------------------------------
# 取流
# ---------------------------------------------------------------------------
async def async_pull_stream(
    url: str,
    *,
    max_seconds: float = 40.0,
    max_bytes: int = 8 * 1024 * 1024,
    idle_timeout: float = 12.0,
    max_redirects: int = 3,
) -> bytes:
    """连 VTM、请求推流、把收到的流通道数据拼起来返回。

    两个阶段：先连调度服务器拿推流地址与密钥，再连真正的推流节点收数据
    （调度节点只回 StreamInfoRsp，本身不出流）。

    返回的是「从第一个 MPEG-PS 起始码开始」的明文数据；拿不到任何
    PS 起始码时返回原始字节，让调用方自行判断。
    """
    current_url = url
    stream_key: str | None = None

    for _ in range(max_redirects + 1):
        info = await _async_streaminfo(current_url, stream_key=stream_key)
        result = getattr(info, "result", None)
        redirect = getattr(info, "streamurl", None) or None
        key = getattr(info, "vtmstreamkey", None) or None

        if redirect and key:
            # 调度节点不回 0，而是给一个新的推流地址 + 密钥，让客户端转过去
            _LOGGER.debug("VTM 调度到推流节点（result=%s）", result)
            current_url = redirect
            stream_key = key
            continue

        if result not in (0, None):
            raise VtmError(f"VTM 拒绝推流请求（result={result}）")

        host, port, _ = _split_url(current_url)
        data = await _async_collect(host, port, current_url, stream_key,
                                    max_seconds=max_seconds, max_bytes=max_bytes,
                                    idle_timeout=idle_timeout)
        if not data:
            raise VtmError("VTM 未返回任何码流数据")
        index = data.find(PS_START_CODE)
        if index > 0:
            _LOGGER.debug("已跳过 %d 字节前置数据", index)
            return data[index:]
        return data

    raise VtmError("VTM 重定向次数过多")


async def _async_streaminfo(url: str, *, stream_key: str | None) -> Any:
    """只做握手：发 StreamInfoReq，读回 StreamInfoRsp。"""
    host, port, payload_url = _split_url(url)
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=CONNECT_TIMEOUT
        )
    except (OSError, asyncio.TimeoutError) as err:
        raise VtmError(f"连接 VTM {host}:{port} 失败：{err}") from err

    try:
        req = _build_streaminfo_request(payload_url, timeout_s=STREAMINFO_TIMEOUT)
        writer.write(_encode_packet(req, channel=CH_MESSAGE, code=CODE_STREAMINFO_REQ))
        await writer.drain()

        deadline = time.monotonic() + INFO_TIMEOUT
        while time.monotonic() < deadline:
            try:
                header = await asyncio.wait_for(
                    reader.readexactly(VTM_HEADER_SIZE), timeout=INFO_TIMEOUT
                )
            except (asyncio.TimeoutError, asyncio.IncompleteReadError):
                break
            channel, length, _seq, code = _decode_header(header)
            body = b""
            if length:
                try:
                    body = await asyncio.wait_for(
                        reader.readexactly(length), timeout=INFO_TIMEOUT
                    )
                except (asyncio.TimeoutError, asyncio.IncompleteReadError):
                    break
            if code == CODE_STREAMINFO_RSP:
                return _parse_streaminfo(body)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
    raise VtmError("VTM 没有回应推流请求")


async def _async_collect(
    host: str,
    port: int,
    url: str,
    stream_key: str | None,
    *,
    max_seconds: float,
    max_bytes: int,
    idle_timeout: float,
) -> bytes:
    """连推流节点，把流通道的数据全部收下来。"""
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=CONNECT_TIMEOUT
        )
    except (OSError, asyncio.TimeoutError) as err:
        raise VtmError(f"连接推流节点 {host}:{port} 失败：{err}") from err

    buf = bytearray()
    started = time.monotonic()
    got_stream = False
    try:
        _host, _port, payload_url = _split_url(url)
        req = _build_streaminfo_request(payload_url, stream_key=stream_key,
                                       timeout_s=STREAMINFO_TIMEOUT)
        writer.write(_encode_packet(req, channel=CH_MESSAGE, code=CODE_STREAMINFO_REQ))
        await writer.drain()

        while time.monotonic() - started < max_seconds and len(buf) < max_bytes:
            try:
                header = await asyncio.wait_for(
                    reader.readexactly(VTM_HEADER_SIZE), timeout=idle_timeout
                )
            except asyncio.TimeoutError:
                if got_stream:
                    break
                raise VtmError("推流节点无响应（设备可能不可达）") from None
            except asyncio.IncompleteReadError:
                break

            channel, length, _seq, _code = _decode_header(header)
            body = b""
            if length:
                try:
                    body = await asyncio.wait_for(
                        reader.readexactly(length), timeout=idle_timeout
                    )
                except (asyncio.TimeoutError, asyncio.IncompleteReadError):
                    break
            if channel in (CH_STREAM, CH_PLAYBACK):
                got_stream = True
                if body:
                    buf.extend(body)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
    return bytes(buf)


INFO_TIMEOUT = STREAMINFO_TIMEOUT


def _parse_streaminfo(body: bytes) -> Any:
    """解析 StreamInfoRsp 里本模块用得到的字段。

    字段号：1=result 4=streamssn 5=推流密钥 7=推流地址。
    """
    fields = _read_proto(body)

    @dataclass
    class _Info:
        result: int | None = None
        streamurl: str | None = None
        vtmstreamkey: str | None = None

    return _Info(
        result=_first_int(fields, 1),
        streamurl=_first_str(fields, 7),
        vtmstreamkey=_first_str(fields, 5),
    )


def _read_proto(data: bytes) -> dict[int, list[Any]]:
    """极简 protobuf 读取：字段号 → 值列表。只处理 varint / length-delimited。"""
    out: dict[int, list[Any]] = {}
    i = 0
    size = len(data)
    while i < size:
        key, i = _read_varint_at(data, i)
        if key is None:
            break
        field, wire = key >> 3, key & 0x07
        if wire == 0:
            val, i = _read_varint_at(data, i)
            if val is None:
                break
            out.setdefault(field, []).append(val)
        elif wire == 2:
            length, i = _read_varint_at(data, i)
            if length is None or i + length > size:
                break
            out.setdefault(field, []).append(data[i:i + length])
            i += length
        elif wire == 5:
            if i + 4 > size:
                break
            i += 4
        elif wire == 1:
            if i + 8 > size:
                break
            i += 8
        else:
            break
    return out


def _read_varint_at(data: bytes, index: int) -> tuple[int | None, int]:
    value = 0
    shift = 0
    while index < len(data):
        byte = data[index]
        index += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, index
        shift += 7
        if shift > 63:
            return None, index
    return None, index


def _first_int(fields: dict[int, list[Any]], field: int) -> int | None:
    for value in fields.get(field, []):
        if isinstance(value, int):
            return value
    return None


def _first_str(fields: dict[int, list[Any]], field: int) -> str | None:
    for value in fields.get(field, []):
        if isinstance(value, (bytes, bytearray)):
            try:
                return value.decode()
            except UnicodeDecodeError:
                continue
    return None


def _split_url(url: str) -> tuple[str, int, str]:
    """把 ``ysproto://host:port/path?query`` 拆成 host / port，以及要上报给服务器的地址。

    上报给服务器的地址**保留 ``ysproto://`` 前缀**（服务器会校验），
    只把主机名换成实际连接的地址。
    """
    if not url.startswith("ysproto://"):
        raise VtmError("流地址格式不对")
    rest = url[len("ysproto://"):]
    slash = rest.find("/")
    if slash < 0:
        raise VtmError("流地址缺少路径")
    authority = rest[:slash]
    path_query = rest[slash:]
    if ":" in authority:
        host, port_text = authority.rsplit(":", 1)
        port = int(port_text)
    else:
        host, port = authority, DEFAULT_VTM_PORT
    return host, port, f"ysproto://{authority}{path_query}"
