"""门锁录像取流（同步版，纯标准库）——供补录脚本使用。

为什么单独一份
--------------
集成里的 ``vtm_stream`` 是 async（跑在 HA 事件循环里）。补录脚本是同步脚本，
直接用 asyncio 会和 ffmpeg 子进程管理搅在一起。这里用阻塞 socket 实现同一套
协议，脚本里怎么调都行，也不引入任何第三方依赖。

协议要点（8 字节包头）
----------------------
``magic(0x24) channel(1) length(2) sequence(2) message_code(2)`` 全大端。
控制通道 0 / 直播流 1 / 回放流 2；请求推流 315，响应 316。

流程有两跳：调度节点回 result=5302 + 新地址 + 密钥，需连过去再收流。
"""

from __future__ import annotations

import json
import logging
import random
import socket
import struct
import time
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import parse_qsl, urlencode

_LOGGER = logging.getLogger(__name__)

MAGIC = 0x24
HEADER = 8
CH_MESSAGE = 0
CH_STREAM = 1
CH_PLAYBACK = 2
CODE_REQ = 315
CODE_RSP = 316
CLIENT_VERSION = "v3.6.3.20221124"
PS_START = b"\x00\x00\x01\xba"

CONNECT_TIMEOUT = 15.0
INFO_TIMEOUT = 12.0
DEFAULT_PORT = 8554

# 服务器「暂时占用」类返回码：等一会儿重试即可，不要当权限失败（只含 5405）
RETRY_RESULTS = {5405}
# 5402 = 该时刻没有可用回放（SD 卡上根本没有这段录像）。与「通道暂满」不同，
# 它属于确定性失败：同一时刻反复请求不会变好，上层（v2.0.6 方案 B）据此只重试 1 次。
NO_RECORDING_RESULTS = {5402}


class VtmError(RuntimeError):
    """取流失败。"""


class VmtBusy(VtmError):
    """通道被占用（可重试）。"""


class VmtNoRecording(VmtBusy):
    """该时刻没有可用回放（result=5402）：确定性失败，重试基本不会变好。

    继承 :class:`VmtBusy` 以兼容旧调用方（``except VmtBusy`` 仍能捕获）。
    """


# ---------------------------------------------------------------- protobuf
def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        bits = value & 0x7F
        value >>= 7
        out.append(bits | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _pb_str(field: int, text: str) -> bytes:
    raw = text.encode()
    return _varint((field << 3) | 2) + _varint(len(raw)) + raw


def _pb_int(field: int, value: int) -> bytes:
    return _varint(field << 3) + _varint(value)


def _build_info_req(url: str, stream_key: str | None) -> bytes:
    parts = [_pb_str(1, url)]
    if stream_key:
        parts.append(_pb_str(2, stream_key))
    parts += [_pb_str(3, CLIENT_VERSION), _pb_int(4, 0), _pb_str(6, CLIENT_VERSION)]
    parts.append(_pb_int(8, int(INFO_TIMEOUT)))
    return b"".join(parts)


def _packet(body: bytes, channel: int, code: int, seq: int = 0) -> bytes:
    return struct.pack(">BBHHH", MAGIC, channel & 0xFF, len(body), seq & 0xFFFF, code) + body


def _read_varint(data: bytes, i: int):
    value = 0
    shift = 0
    while i < len(data):
        byte = data[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, i
        shift += 7
        if shift > 63:
            return None, i
    return None, i


def _parse_proto(data: bytes) -> dict[int, list]:
    out: dict[int, list] = {}
    i = 0
    while i < len(data):
        key, i = _read_varint(data, i)
        if key is None:
            break
        field, wire = key >> 3, key & 7
        if wire == 0:
            val, i = _read_varint(data, i)
            if val is None:
                break
            out.setdefault(field, []).append(val)
        elif wire == 2:
            length, i = _read_varint(data, i)
            if length is None or i + length > len(data):
                break
            out.setdefault(field, []).append(data[i:i + length])
            i += length
        elif wire == 5:
            i += 4
        elif wire == 1:
            i += 8
        else:
            break
    return out


def _first_str(fields: dict, field: int):
    for v in fields.get(field, []):
        if isinstance(v, (bytes, bytearray)):
            try:
                return v.decode()
            except UnicodeDecodeError:
                continue
    return None


def _first_int(fields: dict, field: int):
    for v in fields.get(field, []):
        if isinstance(v, int):
            return v
    return None


# ---------------------------------------------------------------- App 侧
@dataclass
class Endpoint:
    host: str
    port: int
    stream_biz: str
    token: str
    serial: str


class AppSession:
    """App 账号会话：登录 → 取设备中转信息 → 取令牌。"""

    def __init__(self, config: dict, *, host: str = "https://api.ys7.com") -> None:
        self._account = str(config.get("account") or "")
        self._password = str(config.get("password_md5") or "")
        self._feature = str(config.get("feature_code") or "")
        self._host = host
        self._sid = ""
        self._sign = ""
        self._tokens: list[str] = []
        self._got_at = 0.0
        self._biz = ""
        self._host_vtm = ""
        self._port = DEFAULT_PORT
        self._serial = ""

    def endpoint(self, serial: str) -> Endpoint:
        if not self._sid or time.time() - self._got_at > 3000 or not self._tokens:
            self._login()
            self._biz, self._host_vtm, self._port, self._serial = self._device(serial)
            self._tokens = self._load_tokens()
            self._got_at = time.time()
        return Endpoint(self._host_vtm, self._port, self._biz,
                        self._tokens[0], self._serial)

    # -- 内部 --
    def _headers(self, with_session: bool = True) -> dict:
        h = {
            "User-Agent": "okhttp/3.12.0",
            "clientType": "3",
            "featureCode": self._feature,
        }
        if with_session:
            h["sessionId"] = self._sid
        return h

    def _post_login(self, body: dict) -> dict:
        import urllib.error
        import urllib.request

        data = urlencode(body).encode()
        headers = self._headers(False)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(
            self._host + "/v3/users/login/v3", data=data, headers=headers
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=CONNECT_TIMEOUT) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as err:
            raise VtmError(f"登录被拒 HTTP {err.code}") from err
        except Exception as err:  # noqa: BLE001
            raise VtmError(f"登录失败：{err}") from err

    def _get_json(self, url: str) -> dict:
        import urllib.error
        import urllib.request

        req = urllib.request.Request(url, headers=self._headers())
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=CONNECT_TIMEOUT) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as err:
            raise VtmError(f"请求被拒 HTTP {err.code}：{url.split('?')[0]}") from err
        except Exception as err:  # noqa: BLE001
            raise VtmError(f"请求失败：{err}") from err

    def _login(self) -> None:
        data = self._post_login({
            "account": self._account,
            "password": self._password,
            "featureCode": self._feature,
            "msgType": "0",
            "bizType": "",
        })
        meta = data.get("meta") or {}
        if str(meta.get("code")) != "200":
            raise VtmError(f"登录失败：{meta}")
        info = data.get("sessionInfo") or {}
        sid = str(info.get("sessionId") or "")
        if not sid:
            raise VtmError("登录未返回会话")
        self._sid = sid
        self._sign = _jwt_sign(sid)

    def _device(self, serial: str) -> tuple[str, str, int, str]:
        data = self._get_json(self._host + "/v3/devices")
        for cam in data.get("cameraInfos") or []:
            if str(cam.get("deviceSerial", "")).upper() != serial.upper():
                continue
            vtm = cam.get("vtmInfo") or {}
            host = str(vtm.get("externalIp") or vtm.get("domain") or "").strip()
            if not host:
                raise VtmError("设备信息里没有中转地址")
            return (
                str(cam.get("streamBizUrl") or ""),
                host,
                int(vtm.get("port") or DEFAULT_PORT),
                str(cam.get("deviceSerial") or serial),
            )
        raise VtmError(f"账号下找不到设备 {serial}")

    def sd_records(self, serial: str, day: str, *, timeout: float = 25.0) -> list[dict]:
        """只读查询某一天的 SD 卡录像段清单（不唤醒门锁、不取流）。

        走 App 账号通道 ``/v3/streaming/records``：实测 2026-12-31 该接口能正常返回
        ``records[]``（每项 ``begin`` / ``end`` 为设备本地时间 "YYYY-MM-DDTHH:MM:SS"，
        ``type=ALARM``、``channelType=D``）。开放平台 ``video/by/time`` 对个人版直接
        回 ``10026``，不能用；这个接口只读清单，不向设备发起任何回放请求。

        ``day`` 为 "YYYY-MM-DD"。返回原始 dict 列表（已排序），失败抛 VtmError。
        """
        import urllib.error
        import urllib.request

        params = {
            "deviceSerial": serial,
            "channelNo": "1",
            "channelSerial": "",
            "startTime": f"{day} 00:00:00",
            "stopTime": f"{day} 23:59:59",
            "size": "50",
        }
        url = f"{self._host}/v3/streaming/records?{urlencode(params)}"
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        data: dict = {}
        for attempt in (1, 2):
            if not self._sid:
                self._login()
            req = urllib.request.Request(url, headers=self._headers())
            try:
                with op.open(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode())
            except urllib.error.HTTPError as err:
                raise VtmError(f"SD 段清单被拒 HTTP {err.code}") from err
            except Exception as err:  # noqa: BLE001
                raise VtmError(f"SD 段清单查询失败：{err}") from err
            meta = data.get("meta") or {}
            if str(meta.get("code")) == "200":
                break
            # 会话过期：重新登录后再试一次
            if attempt == 1:
                self._sid = ""
                continue
            raise VtmError(f"SD 段清单 meta={meta}")
        recs = data.get("records")
        if recs is None and isinstance(data.get("data"), dict):
            recs = data["data"].get("records")
        out = [x for x in (recs or []) if isinstance(x, dict)]
        out.sort(key=lambda x: str(x.get("begin") or ""))
        return out

    def _load_tokens(self) -> list[str]:
        url = f"https://auth.ys7.com/vtdutoken2?ssid={self._sid}&sign={self._sign}"
        data = self._get_json(url)
        tokens = [str(t) for t in (data.get("tokens") or [])]
        if not tokens:
            raise VtmError("没有拿到取流令牌")
        return tokens


def _jwt_sign(token: str) -> str:
    import base64

    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    claims = json.loads(base64.urlsafe_b64decode(payload))
    sign = claims.get("s")
    if not sign:
        raise VtmError("会话令牌里缺少签名字段")
    return str(sign)


# ---------------------------------------------------------------- 地址
def build_url(endpoint: Endpoint, *, playback: bool, channel: int = 1,
              begin: datetime | None = None, end: datetime | None = None) -> str:
    """拼流地址。回放时间用设备本地时钟的字面值（尾部 Z 只是格式占位）。"""
    params = list(parse_qsl(endpoint.stream_biz, keep_blank_values=True))
    params += [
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
        if begin is None or end is None:
            raise VtmError("回放需要起止时间")
        params += [
            ("begin", begin.strftime("%Y%m%dT%H%M%SZ")),
            ("end", end.strftime("%Y%m%dT%H%M%SZ")),
            ("serial", endpoint.serial),
            ("etp", "1"),
            ("rnd", str(random.randint(10_000_000, 99_999_999))),
        ]
    path = "playback" if playback else "live"
    return f"ysproto://{endpoint.host}:{endpoint.port}/{path}?{urlencode(params)}"


# ---------------------------------------------------------------- 取流
def _split(url: str) -> tuple[str, int, str]:
    rest = url[len("ysproto://"):]
    slash = rest.find("/")
    authority, path_query = rest[:slash], rest[slash:]
    if ":" in authority:
        host, port_text = authority.rsplit(":", 1)
        port = int(port_text)
    else:
        host, port = authority, DEFAULT_PORT
    return host, port, f"ysproto://{authority}{path_query}"


def _streaminfo(url: str, stream_key: str | None) -> tuple[int | None, str | None, str | None]:
    """握手：返回 (result, 推流地址, 推流密钥)。"""
    host, port, payload_url = _split(url)
    try:
        sock = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT)
    except OSError as err:
        raise VtmError(f"连不上中转节点 {host}:{port}：{err}") from err
    try:
        sock.settimeout(INFO_TIMEOUT)
        sock.sendall(_packet(_build_info_req(payload_url, stream_key), CH_MESSAGE, CODE_REQ))
        deadline = time.monotonic() + INFO_TIMEOUT
        while time.monotonic() < deadline:
            header = _recv_exact(sock, HEADER)
            if not header:
                break
            _, ch, length, _, code = struct.unpack(">BBHHH", header)
            body = _recv_exact(sock, length) if length else b""
            if code == CODE_RSP:
                fields = _parse_proto(body or b"")
                return (
                    _first_int(fields, 1),
                    _first_str(fields, 7),
                    _first_str(fields, 5),
                )
    finally:
        try:
            sock.close()
        except OSError:
            pass
    raise VtmError("中转节点没有回应推流请求")


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        try:
            chunk = sock.recv(size - len(buf))
        except socket.timeout:
            return bytes(buf)
        except OSError:
            return bytes(buf)
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def _collect(url: str, stream_key: str | None, *, max_seconds: float,
             max_bytes: int, idle: float) -> bytes:
    host, port, payload_url = _split(url)
    try:
        sock = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT)
    except OSError as err:
        raise VtmError(f"连不上推流节点 {host}:{port}：{err}") from err
    buf = bytearray()
    started = time.monotonic()
    try:
        sock.settimeout(idle)
        sock.sendall(_packet(_build_info_req(payload_url, stream_key), CH_MESSAGE, CODE_REQ))
        while time.monotonic() - started < max_seconds and len(buf) < max_bytes:
            header = _recv_exact(sock, HEADER)
            if not header or len(header) < HEADER:
                break
            _, ch, length, _, _code = struct.unpack(">BBHHH", header)
            body = _recv_exact(sock, length) if length else b""
            if ch in (CH_STREAM, CH_PLAYBACK) and body:
                buf.extend(body)
    finally:
        try:
            sock.close()
        except OSError:
            pass
    return bytes(buf)


def pull_playback(endpoint: Endpoint, begin: datetime, end: datetime, *,
                  channel: int = 1, max_bytes: int = 8 * 1024 * 1024,
                  idle: float = 12.0) -> bytes:
    """取一段回放数据（MPEG-PS）。通道被占用时抛 :class:`VmtBusy`。"""
    url = build_url(endpoint, playback=True, channel=channel, begin=begin, end=end)
    stream_key: str | None = None
    for _ in range(3):
        result, redirect, key = _streaminfo(url, stream_key)
        if redirect and key:
            url, stream_key = redirect, key
            continue
        if result in NO_RECORDING_RESULTS:
            # 5402：该时刻 SD 卡上没有可用回放（确定性失败）。
            # 立即抛 VmtNoRecording，让上层走「只重试 1 次」的快速放弃路径（方案 B）。
            raise VmtNoRecording(f"该时刻没有可用回放（result={result}）")
        if result in RETRY_RESULTS:
            # 5405 等「通道暂满」：等一会儿重试即可，按普通占用处理（仍走完整重试次数）。
            raise VmtBusy(f"回放通道暂满（result={result}）")
        if result not in (0, None):
            raise VtmError(f"服务器拒绝（result={result}）")
        budget = min(max_bytes, max(2 * 1024 * 1024,
                                    int((end - begin).total_seconds() * 400_000)))
        data = _collect(url, stream_key, max_seconds=45,
                        max_bytes=budget, idle=idle)
        if not data:
            raise VtmError("没有收到任何码流")
        index = data.find(PS_START)
        return data[index:] if index > 0 else data
    raise VtmError("重定向次数过多")


def pull_live(endpoint: Endpoint, *, channel: int = 1, seconds: float = 8.0,
              max_bytes: int = 6 * 1024 * 1024) -> bytes:
    """取一小段直播（事件刚发生、回放还没封口时用）。"""
    url = build_url(endpoint, playback=False, channel=channel)
    result, redirect, key = _streaminfo(url, None)
    stream_key = None
    if redirect and key:
        url, stream_key = redirect, key
    elif result not in (0, None):
        raise VtmError(f"服务器拒绝（result={result}）")
    data = _collect(url, stream_key, max_seconds=seconds,
                    max_bytes=max_bytes, idle=10.0)
    if not data:
        raise VtmError("直播没有收到码流")
    index = data.find(PS_START)
    return data[index:] if index > 0 else data
