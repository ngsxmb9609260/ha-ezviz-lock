#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""萤石门锁 SD 卡录像 -> Home Assistant OS /media 拉取器（HAOS 原生版，双路拆流）。

在哪儿跑
--------
本版同时支持两种执行环境，自动识别，无需改代码：

  1) **HAOS 内（推荐）**：跑在 HA 主容器里（/config、/media 都可读写，root 身份），
     通过 `shell_command` + 自动化定时调用，不依赖 Samba、不依赖本机开机。
        python3 /config/scripts/ezviz_sd_pull.py --limit 1 --event-priority
  2) **Windows 调试机**：挂好 Samba（/config -> Y:，/media -> M:）后照旧跑。
        python ezviz_sd_pull.py --dest M:/tpcamera/door-lock --limit 1

路径默认值按环境自动选：存在 /config/.storage 就用 HAOS 路径，否则回退 Y:/M:，
也可用 --dest / --config-entries / --state-glob 或环境变量显式覆盖。

做什么
------
把门锁本地 SD 卡里已录好的事件录像，按时间段从设备回放流原样拉下来，
落到 HAOS 的 /media/tpcamera/door-lock/<日期>/，生成前端可直接播放的
H.264 mp4。不依赖"事件发生时抓直播流"，也不需要门锁的局域网 IP。

数据流
------
open.ys7.com
  /api/lapp/token/get                    -> accessToken
  /api/lapp/video/by/time (recType=2)    -> SD 卡录像时间段清单
  /api/lapp/v2/live/address/get (type=2) -> 让门锁把该段 SD 录像推成 FLV 流
        |
        v
  ffmpeg -c copy                    -> .mkv 原件（HEVC + AAC，字节级保真，可留档）
  ffmpeg hevc_mp4toannexb           -> Annex-B 裸流
  按帧 NAL 奇偶拆成 A / B 两路     -> A 路干净；B 路换下摄参数集后同样干净
  ffmpeg 正常解码 + libx264         -> .mp4（约 15fps H.264，逐帧无绿）
  音轨单独抽取后重新 mux            -> AAC 16kHz mono，前端直接出声

双路（v1.4.0 起可选 `--dual-road`）
----------------------------------
SD 回放与云回放同源：两路摄像头帧奇偶交织进一条 HEVC，却只带上摄的
1504x1968 SPS，下摄帧按错画幅解码必然全绿。换入下摄的 VPS/SPS/PPS
（内置 `B_ROAD_PARAMS_HEX` 参数集）后 B 路 0% 绿，
再按「上摄在上 / 下摄在下」vstack 成 720x1348。失败自动回退单路 A。

声音（v1.4.0 修复）
------------------
早期版本 `-map 0:v:0` + `-an` 把音轨主动丢了，所以 2026-11-13 之前每一张
`_sd.mp4` 都没声音。实测 SD 回放流本身带 **AAC 16kHz mono**（flv/rtmp/hls
三种协议都能拉到），现已保留。若某段音轨异常，脚本退化为无声音但画面照出。

为什么必须拆流（2026-11-12 11:10 实测结论，替代此前错误的关键帧方案）
---------------------------------------------------------------------
平台把「一路正常 HEVC」和「一路不可解码的 NAL」严格交替塞进同一条流。
解码器把后者的帧当成 Duplicate POC 丢包，未解码宏块输出成纯绿：
  - 改前基线（11-10 12:48 段）：hevc 1504x1968 30fps，60 帧里 59 帧绿，
    均值 87.0%，Duplicate POC 36 次
  - 软解 / d3d11va / dxva2 / +genpts / ignore_err / 关键帧重解 全部无效
  - 按奇偶拆开后：A 路 76 帧 0% 绿 / B 路 76 帧 93.6% 绿
  - 换 11-12 08:03 段复验：A 路 45 帧 0% 绿 / B 路 45 帧 92.3% 绿
  - A 路转码成品：76 帧 / 5.07s / 15fps，逐帧绿占比 0.00%，相邻帧有真实变化

B 路＝下摄（俯拍地面/脚部视角），2026-11-13 16:49 用 App 导出的下摄 mp4 取出
参数集后解决：不是加密、不是跨路预测，纯参数集/画幅错配。加 `--dual-road`
即可输出上下拼合；不加仍是原行为（只出 A 路）。

其它实测结论
------------
- `PUT /api/v3/device/video/encodeType` 把主码流切 H264：设备回
  `60020 不支持该信令`（HTTP 422），门锁不接受编码切换；调用无副作用。
- 云点播 VOD 回 400；云录像 downloadPath 只是 host:port，不是直链。
- 调试机到门锁局域网 IP 的 554/8000 等端口全部超时（网络只通 HAOS 一台），
  因此走开放平台回放流，不直连设备。

重要限制（实测，别踩）
----------------------
回放通道对「短时间高频取流」很敏感。09:15 起一次性批量补录 13 段，
13 段全部拿到 0 字节；诊断发现 FLV 回放 URL 变成 HTTP 404，HLS/LL-HLS
虽然 200 但只给 512x288 提示图。09:31 复测自动恢复，冷却约 15~20 分钟。
确切成因（平台限流 / 电池门锁省电保护 / 会话配额）**未验证**。
因此本脚本默认低频单段运行，通道异常立即整批中止，不猛打设备。

HAOS 部署（本版新增）
--------------------
```
/config/scripts/ezviz_sd_pull.py      # 本脚本（root 可读可执行即可）
/config/scripts/run_ezviz_pull.sh     # 包装器：挑 ffmpeg、写日志、传参
configuration.yaml:
  shell_command:
    ezviz_sd_pull: "/bin/sh /config/scripts/run_ezviz_pull.sh --limit 1 --event-priority"
automation: 每 30 分钟 -> shell_command.ezviz_sd_pull
```
ffmpeg 查找顺序：`--ffmpeg` > `FFMPEG_BIN` > `/config/bin/ffmpeg` > `PATH` >
`imageio_ffmpeg`。HAOS 自带 ffmpeg 太旧时，把新版单文件放到 `/config/bin/ffmpeg` 即可，
**不用改脚本、不用重启 HA**（每次运行现查）。

用法
----
  python3 ezviz_sd_pull.py --check                     # 只做环境自检（凭据/ffmpeg/目录）
  python3 ezviz_sd_pull.py --limit 1 --event-priority   # 补一段（推荐低频）
  python3 ezviz_sd_pull.py --dry-run --hours 24         # 只列清单
  python3 ezviz_sd_pull.py --at 173528 --limit 1        # 只补指定段

可选环境变量：EZVIZ_APP_KEY / EZVIZ_APP_SECRET / EZVIZ_SERIAL /
EZVIZ_REGION_HOST / FFMPEG_BIN / EZVIZ_CONFIG_ENTRIES / EZVIZ_DEST /
EZVIZ_STATE_GLOB / EZVIZ_WORK_DIR

只写媒体文件与 clean_clips.json / .pull_failures.json，不改 HA 配置、
不写 .storage、不重启 HA；目标 mp4 已存在即跳过。

退出码：0 全部成功 / 1 有单段失败 / 2 回放通道不可用整批中止 /
        3 已有实例在跑（文件锁占用）/ 4 环境自检不通过 / 5 节流跳过 /
        6 没有可补的段 / 7 既有产出又有段失败。

SD 段预筛（v2.0.5，方案 A）
--------------------------
取流前先用 App 账号通道 ``/v3/streaming/records`` **只读**查询当天 SD 段清单
（不唤醒门锁、不取流），窗口与所有段都不重叠的锚点直接判「该时刻没有录像」，
写入 ``.pull_dead.json`` 并跳过 —— 不再为不存在的录像把门锁唤醒一次。
查询失败的那天 fail-open 回退直接取流；距事件不足 ``--prefilter-grace``（默认
600s）的段不预筛（段清单可能还没封口）。``--no-prefilter`` 可整体关闭。
开放平台 ``video/by/time`` 对个人版返回 10026，不能用于预筛，故改走 App 通道。

5402 快失败（v2.0.6，方案 B）
----------------------------
预筛只能挡掉「段清单里根本没有」的情况；清单有段但设备仍回 ``result=5402``
（该时刻没有可用回放）时，这是确定性失败，同一段反复试不会变好却每次唤醒门锁。
v2.0.6 起：5402 单独走 ``VmtNoRecording``，失败上限从 ``--max-attempts``（5 次）
降为 **2 次**（首轮 + 重试 1 次，防录像刚写入还没封口）；第 2 次仍 5402 直接写
``.pull_dead.json`` 并记 ``ezviz_pull_giveup.log``，不再拉取。5405（通道暂满）
与网络类错误仍走原来的 5 次。旧失败记录（无 ``kind`` 字段）不受影响。
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

try:  # 同目录的拉流状态上报（缺失时降级为空操作，绝不影响取流）
    import ezviz_pull_status as pull_status  # type: ignore
except Exception:  # pragma: no cover - 单脚本部署

    class _NullStatus:
        def __getattr__(self, _name):
            return lambda *a, **k: None

    pull_status = _NullStatus()

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ezviz_vtm import (
    AppSession as _VtmSession,
    VmtBusy as _VmtBusy,
    VmtNoRecording as _VmtNoRecording,
)

VERSION = "2026-12-31-fastfail-5402"

# 方案 B（v2.0.6）：result=5402「该时刻没有可用回放」是确定性失败，同一段再试
# 基本不会变好。第一次失败后再给 1 次机会（防录像刚好还没封口），仍 5402 就直接
# 放弃，不再走默认的 5 次（每次都要唤醒门锁耗电）。
NO_RECORDING_ATTEMPTS = 2

DEFAULT_REGION_HOST = "https://open.ys7.com"
REQUEST_TIMEOUT = 20
PLACEHOLDER_RESOLUTIONS = ("512x288", "512x272", "640x360")
MIN_RAW_BYTES = 20_000
MAX_LOG_BYTES = 5 * 1024 * 1024

# 退出码：包装器据此决定要不要回退云端补录。
#   0=有产出或已存在  1=有段失败且无产出  2=回放通道不可用  3=进程锁被占
#   4=环境不可用      5=节流跳过  6=本轮没有可补的段（告警锚点已全部落盘，不取流）
#   7=既有产出又有段失败
EXIT_NO_CLIP = 6

# 下摄（B 路，1920x1080 横屏）的 VPS/SPS/PPS 参数集（原取自云脚本，现内置，不再依赖任何云函数）。
# SD 回放只带上摄的 1504x1968 SPS，B 路帧必须换这套才能解码，否则全绿。
B_ROAD_PARAMS_HEX = {
    32: "40010c01ffff0160000003000003000003000003007bac09",
    33: "4201010160000003000003000003000003007ba003c0801107cb8aad3ba24bb2",
    34: "4401c072f03b24",
}

# ---------------------------------------------------------------------------
# 平台路径：HAOS 用 /config、/media；Windows 调试机回退 Y:/M:
# ---------------------------------------------------------------------------
HA_CONFIG_DIR = Path("/config")
HA_MEDIA_DIR = Path("/media/tpcamera/door-lock")


def _is_haos() -> bool:
    """有 /config/.storage 就认为是 HAOS（HA 主容器或 addon 里都成立）。"""
    return (HA_CONFIG_DIR / ".storage").is_dir()


def default_config_entries() -> str:
    env = os.environ.get("EZVIZ_CONFIG_ENTRIES")
    if env:
        return env
    if _is_haos():
        return str(HA_CONFIG_DIR / ".storage" / "core.config_entries")
    return r"Y:/.storage/core.config_entries"


def default_dest() -> str:
    env = os.environ.get("EZVIZ_DEST")
    if env:
        return env
    if HA_MEDIA_DIR.is_dir() or (Path("/media").is_dir() and _is_haos()):
        return str(HA_MEDIA_DIR)
    return "M:/tpcamera/door-lock"


def default_state_glob() -> str:
    env = os.environ.get("EZVIZ_STATE_GLOB")
    if env:
        return env
    if _is_haos():
        return str(HA_CONFIG_DIR / ".storage" / "ezviz_lock.state.*")
    return "Y:/.storage/ezviz_lock.state.*"


class ChannelUnavailable(RuntimeError):
    """回放通道整体不可用（404/405/提示图）。整批必须立即中止，别继续打设备。"""


# ---------------------------------------------------------------------------
# 日志：同时写 stdout 与可选文件（HAOS 里 shell_command 的 stdout 不好翻）
# ---------------------------------------------------------------------------
_LOG_FILE: Path | None = None


def _rotate(path: Path) -> None:
    try:
        if path.is_file() and path.stat().st_size > MAX_LOG_BYTES:
            shutil.move(str(path), str(path) + ".1")
    except OSError:
        pass


def set_log_file(path: str | None) -> None:
    global _LOG_FILE
    if not path:
        _LOG_FILE = None
        return
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        _rotate(p)
        _LOG_FILE = p
    except OSError as err:
        print(f"[warn] 日志文件不可写，仅输出到终端：{err}", flush=True)
        _LOG_FILE = None


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    if _LOG_FILE is not None:
        try:
            with _LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 环境自检 / 工具
# ---------------------------------------------------------------------------
def force_utf8() -> None:
    """HAOS 里 LANG 常为空，避免中文日志抛 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass


def ensure_tz() -> None:
    """HAOS 容器一般已设 TZ=Asia/Shanghai；缺了就补，避免文件名差 8 小时。

    ⚠️ 只在 POSIX 上补。Windows 的 CRT 会把 TZ 当固定偏移解析，
    设成 "Asia/Shanghai" 反而让 localtime 变成 UTC（实测差 8 小时）。
    """
    if os.name == "nt":
        return
    if not os.environ.get("TZ"):
        os.environ["TZ"] = "Asia/Shanghai"
        try:
            time.tzset()
        except AttributeError:
            return
        log("未检测到 TZ，已按 Asia/Shanghai 处理（文件名依赖本地时区）")


def find_ffmpeg(explicit: str | None) -> str:
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    if os.environ.get("FFMPEG_BIN"):
        candidates.append(os.environ["FFMPEG_BIN"])
    # HAOS 建议把新版单文件放这里：不用装包、重启不丢、脚本自动优先用
    candidates.append("/config/bin/ffmpeg")
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    which = shutil.which("ffmpeg")
    if which:
        return which
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        pass
    return explicit or "ffmpeg"


def check_ffmpeg(ffmpeg: str) -> tuple[str, list[str]]:
    """返回 (版本行, 缺失能力列表)。缺 libx264 / hevc 解码 / annexb 就没法干活。"""
    problems: list[str] = []
    try:
        res = subprocess.run(
            [ffmpeg, "-hide_banner", "-version"],
            capture_output=True, text=True, errors="replace", timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as err:
        return "", [f"无法执行 ffmpeg（{ffmpeg}）：{err}"]
    if res.returncode != 0:
        return "", [f"ffmpeg 执行失败（{ffmpeg}）：{(res.stderr or '').strip()[:160]}"]
    version = (res.stdout or res.stderr or "").splitlines()[0].strip()

    def has(args: list[str], needle: str) -> bool:
        try:
            r = subprocess.run([ffmpeg, "-hide_banner"] + args,
                               capture_output=True, text=True, errors="replace", timeout=25)
        except (OSError, subprocess.SubprocessError):
            return False
        text = (r.stdout or "") + (r.stderr or "")
        return needle in text

    if not has(["-encoders"], "libx264"):
        problems.append("缺少 libx264 编码器（无法产出浏览器可播的 H.264）")
    if not has(["-decoders"], "hevc"):
        problems.append("缺少 HEVC 解码器")
    if not has(["-bsfs"], "hevc_mp4toannexb"):
        problems.append("缺少 hevc_mp4toannexb（无法拆流）")
    return version, problems


def check_writable(path: Path) -> str | None:
    """返回 None 表示可写，否则返回人话原因。"""
    probe = path / ".wtest"
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe.write_bytes(b"ok")
        probe.unlink()
        return None
    except PermissionError:
        return (f"{path} 不可写。HAOS 上 /media 与 /config 属 root："
                f"请以 root 运行（HA 主容器内），或前面加 sudo")
    except OSError as err:
        return f"{path} 不可写：{err}"


class RunLock:
    """进程级互斥：自动化每 30 分钟一次，上一轮没跑完时直接跳过而不是叠加取流。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh = None

    def acquire(self) -> bool:
        if os.name == "nt":
            return True  # Windows 调试机不折腾锁
        try:
            import fcntl
        except ImportError:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self.path.open("a+")
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except (OSError, ImportError):
            if self._fh is not None:
                self._fh.close()
                self._fh = None
            return False

    def release(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None


def atomic_write(path: Path, text: str) -> None:
    """先写临时文件再 replace：集成每 20 秒读一次，绝不能读到半截 JSON。"""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# 萤石开放平台
# ---------------------------------------------------------------------------
def load_credentials(path: str) -> dict:
    """凭据只从 HA 配置文件 / 环境变量读取，绝不写进代码或日志。"""
    env_map = {
        "app_key": "EZVIZ_APP_KEY",
        "app_secret": "EZVIZ_APP_SECRET",
        "device_serial": "EZVIZ_SERIAL",
    }
    if all(os.environ.get(v) for v in env_map.values()):
        return {
            "app_key": os.environ["EZVIZ_APP_KEY"],
            "app_secret": os.environ["EZVIZ_APP_SECRET"],
            "device_serial": os.environ["EZVIZ_SERIAL"],
            "region_host": os.environ.get("EZVIZ_REGION_HOST", DEFAULT_REGION_HOST),
        }
    cfg_path = Path(os.environ.get("EZVIZ_CONFIG_ENTRIES", path))
    if not cfg_path.is_file():
        raise SystemExit(
            f"找不到 HA 配置文件 {cfg_path}。\n"
            f"  HAOS：默认读 /config/.storage/core.config_entries，请确认路径存在\n"
            f"  Windows：先挂 Samba（/config -> Y:），或用环境变量 EZVIZ_APP_KEY 等提供凭据"
        )
    store = json.load(io.open(cfg_path, encoding="utf-8"))
    for entry in store.get("data", {}).get("entries", []):
        if entry.get("domain") == "ezviz_lock":
            data = entry["data"]
            return {
                "app_key": data["app_key"],
                "app_secret": data["app_secret"],
                "device_serial": data["device_serial"],
                "region_host": data.get("region_host") or DEFAULT_REGION_HOST,
            }
    raise SystemExit(f"{cfg_path} 里没有 ezviz_lock 条目")


class Ezviz:
    def __init__(self, cred: dict) -> None:
        self.cred = cred
        self.base = cred["region_host"].rstrip("/")
        # 绕开 Agent 沙箱注入的代理；open.ys7.com 走国内直连
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._token: str | None = None

    def post(self, path: str, params: dict, headers: dict | None = None) -> dict:
        req = urllib.request.Request(
            self.base + path,
            data=urllib.parse.urlencode(params).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded", **(headers or {})},
        )
        with self.opener.open(req, timeout=REQUEST_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))

    @property
    def token(self) -> str:
        if self._token:
            return self._token
        res = self.post(
            "/api/lapp/token/get",
            {"appKey": self.cred["app_key"], "appSecret": self.cred["app_secret"]},
        )
        if str(res.get("code")) != "200":
            raise RuntimeError(f"取 token 失败：code={res.get('code')} msg={res.get('msg')}")
        self._token = res["data"]["accessToken"]
        return self._token

    def sd_segments(self, start_ms: int, end_ms: int) -> list[dict]:
        """recType=2 = 门锁本地 SD 卡录像（不是云存储）。"""
        res = self.post(
            "/api/lapp/video/by/time",
            {
                "deviceSerial": self.cred["device_serial"],
                "channelNo": "1",
                "startTime": str(start_ms),
                "endTime": str(end_ms),
                "recType": "2",
                "accessToken": self.token,
            },
        )
        if str(res.get("code")) != "200":
            raise RuntimeError(f"查询 SD 录像失败：{res.get('code')} {res.get('msg')}")
        data = res.get("data")
        return [s for s in data if isinstance(s, dict)] if isinstance(data, list) else []

    def playback_url(self, seg: dict) -> str | None:
        """type=2 让设备回放 SD 卡上 [startTime, stopTime] 这段录像。"""
        fmt = lambda ms: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ms / 1000))
        res = self.post(
            "/api/lapp/v2/live/address/get",
            {
                "deviceSerial": self.cred["device_serial"],
                "channelNo": "1",
                "protocol": "4",          # FLV，连续流，最易直拷
                "type": "2",              # 本地 SD 回放
                "quality": "1",
                "startTime": fmt(seg["startTime"]),
                "stopTime": fmt(seg["endTime"]),
                "supportH265": "1",       # 必须传 1，否则只给 512x288 提示图
                "expireTime": "3600",
                "accessToken": self.token,
            },
        )
        if str(res.get("code")) != "200":
            log(f"  取流失败 code={res.get('code')} msg={res.get('msg')}")
            return None
        data = res.get("data") or {}
        return str(data["url"]) if isinstance(data, dict) and data.get("url") else None


# ---------------------------------------------------------------------------
# ffmpeg 处理链
# ---------------------------------------------------------------------------
def probe_stream(ffmpeg: str, path: Path) -> str:
    """读 ffmpeg -i 的流信息，用于识别占位图。"""
    res = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path)],
        capture_output=True, text=True, errors="replace", timeout=30,
    )
    lines = [l.strip() for l in (res.stderr or "").splitlines() if "Stream #" in l and "Video:" in l]
    return lines[0] if lines else ""


def is_placeholder(info: str) -> bool:
    if not info:
        return True
    if any(r in info for r in PLACEHOLDER_RESOLUTIONS):
        return True
    m = re.search(r"(\d{3,4})x(\d{3,4})", info)
    return bool(m and int(m.group(1)) < 640)


def has_audio_stream(ffmpeg: str, path: Path) -> bool:
    """看原件里有没有音轨（SD 回放实测带 AAC 16kHz mono，早期脚本把它丢了）。"""
    res = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path)],
        capture_output=True, text=True, errors="replace", timeout=30,
    )
    return "Audio:" in (res.stderr or "")


def extract_audio(ffmpeg: str, raw: Path, dest: Path) -> bool:
    """把回放流自带的 AAC 抽成 m4a，供清洗后的视频重新 mux。

    只取 16kHz 单声道再压到 32k：源流本身就是这个规格，转码只为
    保证 mux 时容器/参数完全可控，体积几乎不变。
    """
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
           "-i", str(raw), "-map", "0:a:0", "-vn",
           "-c:a", "aac", "-b:a", "32k", "-ar", "16000", "-ac", "1",
           "-f", "mp4", str(dest)]
    res = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=120)
    return res.returncode == 0 and dest.exists() and dest.stat().st_size > 1000


def pull_raw(ffmpeg: str, url: str, dest: Path, seconds: int) -> bool:
    """原样直拷，不解码不转码：保留设备 SD 卡里的原始码流。

    视频与音轨一起拷（`0:a:0?` 的问号表示没音轨也不报错）。旧版只 `-map 0:v:0`，
    所以以前每一张 `_sd.mp4` 天生没声音——不是设备没录。
    返回原件是否带音轨。
    """
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-rw_timeout", "30000000",
        "-i", url,
        "-t", str(max(3, seconds)),
        "-map", "0:v", "-map", "0:a:0?", "-c", "copy",
        "-f", "matroska", str(dest),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=seconds + 120)
    err = res.stderr or ""
    has_data = dest.exists() and dest.stat().st_size > 0
    if res.returncode != 0 and not has_data:
        if any(code in err for code in ("404", "405", "403", "401")):
            raise ChannelUnavailable(
                "回放 URL 被流服务器拒绝（" + ", ".join(c for c in ("404", "405", "403", "401") if c in err) + "）"
            )
        raise RuntimeError(f"ffmpeg 取流失败：{err[-300:]}")
    return has_audio_stream(ffmpeg, dest) if has_data else False


def iter_annexb_nals(data: bytes):
    """按 3/4 字节起始码切出 (payload, nal_unit_type)。"""
    matches = list(re.finditer(rb"\x00\x00\x00?\x01", data))
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(data)
        if start < end:
            yield data[start:end], (data[start] >> 1) & 0x3F


def green_frame_ratio(ffmpeg: str, path: Path) -> tuple[int, float]:
    """解码到小尺寸 RGB，逐帧统计纯绿像素；返回 (帧数, 绿帧占比)。"""
    w, h = 94, 123
    chunk = w * h * 3
    res = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(path),
         "-vf", f"scale={w}:{h}", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"],
        capture_output=True, timeout=180,
    )
    data = res.stdout
    n = len(data) // chunk
    if n == 0:
        return 0, 1.0
    bad = 0
    for k in range(n):
        frame = data[k * chunk:(k + 1) * chunk]
        green = sum(
            1 for j in range(0, len(frame), 3)
            if frame[j + 1] > 110 and frame[j] < 95 and frame[j + 2] < 95
        )
        if green * 100.0 / (w * h) > 30:
            bad += 1
    return n, bad / n


def split_interleaved_hevc(ffmpeg: str, raw: Path, workdir: Path) -> tuple[Path, str]:
    """拆开回放流里交织的两路 NAL，返回干净那一路的 Annex-B 裸流。

    实测（2026-11-12，CS-Y3000FVX-Plus-V210-B）：
      11-10 12:48 段：A 76 帧 0% 绿 / B 76 帧 93.6% 绿
      11-12 08:03 段：A 45 帧 0% 绿 / B 45 帧 92.3% 绿
    两组都自行解码逐帧统计，自动选绿帧少的那组；若都不干净则失败退出。
    """
    annexb = workdir / "raw.h265"
    res = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(raw),
         "-c", "copy", "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", str(annexb)],
        capture_output=True, text=True, errors="replace", timeout=180,
    )
    if not annexb.exists() or annexb.stat().st_size < MIN_RAW_BYTES:
        raise RuntimeError(f"转 Annex-B 失败：{(res.stderr or '')[-300:]}")

    data = annexb.read_bytes()
    params: list[bytes] = []
    frames: list[bytes] = []
    for payload, nal_type in iter_annexb_nals(data):
        if nal_type in (32, 33, 34):          # VPS / SPS / PPS
            params.append(payload)
        elif 1 <= nal_type <= 21:             # VCL：TRAIL / IDR / BLA / CRA
            frames.append(payload)
    if len(frames) < 4:
        raise RuntimeError(f"只找到 {len(frames)} 个帧 NAL，无法拆流")

    start_code = b"\x00\x00\x00\x01"
    head = b"".join(start_code + p for p in params)
    candidates = []
    for name, group in (("A", frames[::2]), ("B", frames[1::2])):
        out = workdir / f"stream_{name}.h265"
        out.write_bytes(head + b"".join(start_code + f for f in group))
        n, ratio = green_frame_ratio(ffmpeg, out)
        candidates.append((name, out, n, ratio))
        log(f"  拆流 {name}：{len(group)} 个 NAL -> {n} 帧，绿帧 {ratio * 100:.1f}%")

    usable = [c for c in candidates if c[2] > 0 and c[3] < 0.2]
    if not usable:
        raise RuntimeError("两路都不干净，拆流方法对这段码流不适用（可能换了封装）")
    best = min(usable, key=lambda c: (c[3], -c[2]))
    desc = f"{best[0]} 路 / {best[2]} 帧 / 绿帧 {best[3] * 100:.1f}%"
    log(f"  采用 {desc}")
    return best[1], desc


def to_playable(ffmpeg: str, h265: Path, out: Path, audio: Path | None = None,
                fps: int = 15) -> bool:
    """把拆好的干净 HEVC 正常解码 + 重编码成 H.264；有音轨就一起 mux。

    旧版固定 `-an`，视频修好了但声音被丢掉。现在 audio=None 才走静音，
    所以 SD 单路/双路成品都能带声音。返回成品是否含音轨。
    """
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-r", str(fps), "-i", str(h265),
    ]
    if audio is not None:
        cmd += ["-i", str(audio)]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
            "-pix_fmt", "yuv420p"]
    if audio is not None:
        # apad 把音轨补到与视频等长，再由 -shortest 收在视频结束点。
        # 只用 -shortest（不 apad）会把视频尾部帧截掉：实测 144 帧的段被截成
        # 115 帧，丢 0.9 秒真实画面。apad 单独用则音轨无限长，ffmpeg 不会停。
        cmd += ["-map", "0:v:0", "-map", "1:a:0",
                "-c:a", "aac", "-b:a", "32k", "-ar", "16000", "-ac", "1",
                "-af", "apad", "-shortest"]
    else:
        cmd += ["-an"]
    cmd += ["-movflags", "+faststart", "-f", "mp4"]

    for mode in (["-fps_mode", "passthrough"], ["-vsync", "0"]):
        if out.exists():
            out.unlink()
        res = subprocess.run(
            cmd + mode + [str(out)],
            capture_output=True, text=True, errors="replace", timeout=300,
        )
        err = res.stderr or ""
        if res.returncode == 0 and out.exists() and out.stat().st_size > MIN_RAW_BYTES:
            return audio is not None
        if "Unrecognized option" not in err and "Option not found" not in err:
            raise RuntimeError(f"H.264 重编码失败：{err[-400:]}")
    raise RuntimeError("H.264 重编码失败（新旧参数均不可用）")


def fix_b_road(ffmpeg: str, annexb: Path, workdir: Path) -> tuple[Path, int]:
    """给下摄（B 路）帧换上下摄的 VPS/SPS/PPS，解出 1920x1080 正常画面。

    与云回放同一套根因：SD 回放也只带上摄的 1504x1968 SPS，B 路帧按那套
    解码必然全绿。本函数不动帧数据，只替换参数集，并在每个 IDR 前补一份，
    方便任意 seek。已在 2026-11-13 21:5x 的 SD 段（20:55:39）实测通过。
    """
    if not B_ROAD_PARAMS_HEX:
        raise RuntimeError("缺少下摄参数集 B_ROAD_PARAMS_HEX")
    frames: list[bytes] = []
    for payload, nal_type in iter_annexb_nals(annexb.read_bytes()):
        if 1 <= nal_type <= 21:
            frames.append(payload)
    b_frames = frames[1::2]
    if len(b_frames) < 15:
        raise RuntimeError(f"B 路只有 {len(b_frames)} 帧，不足以成片")

    start_code = b"\x00\x00\x00\x01"
    head = b"".join(start_code + bytes.fromhex(B_ROAD_PARAMS_HEX[t])
                    for t in (32, 33, 34))
    buf = bytearray(head)
    for f in b_frames:
        if ((f[0] >> 1) & 0x3F) in (19, 20, 21):
            buf += head
        buf += start_code + f
    out = workdir / "stream_B_fixed.h265"
    out.write_bytes(bytes(buf))
    n, ratio = green_frame_ratio(ffmpeg, out)
    log(f"  B 路修复：{len(b_frames)} 个 NAL -> {n} 帧，绿帧 {ratio * 100:.2f}%")
    if n < 15 or ratio > 0.02:
        raise RuntimeError(f"B 路修复后仍不合格（{n} 帧 / 绿 {ratio * 100:.2f}%）")
    return out, n


def to_playable_dual(ffmpeg: str, h265_a: Path, h265_b: Path, out: Path,
                     audio: Path | None = None, fps: int = 15,
                     width: int = 720) -> bool:
    """上摄(A)在上、下摄(B)在下垂直拼合，H.264 + 可选 AAC。文件名不变。"""
    filt = (f"[0:v]scale={width}:-2,setsar=1[up];"
            f"[1:v]scale={width}:-2,setsar=1[dn];"
            "[up][dn]vstack=inputs=2,format=yuv420p[v]")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
           "-r", str(fps), "-i", str(h265_a),
           "-r", str(fps), "-i", str(h265_b)]
    if audio is not None:
        cmd += ["-i", str(audio)]
    cmd += ["-filter_complex", filt, "-map", "[v]",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
            "-pix_fmt", "yuv420p"]
    if audio is not None:
        cmd += ["-map", "2:a:0", "-c:a", "aac", "-b:a", "32k",
                "-ar", "16000", "-ac", "1", "-af", "apad", "-shortest"]
    else:
        cmd += ["-an"]
    cmd += ["-movflags", "+faststart", "-f", "mp4", str(out)]
    # 输入已用 -r 固定 15fps，输出不再加 -r / -fps_mode，避免 ffmpeg 9 的
    # "non-CFR -vsync 与 -r 冲突"。两路帧数相同，天然对齐。
    if out.exists():
        out.unlink()
    res = subprocess.run(cmd, capture_output=True, text=True,
                         errors="replace", timeout=300)
    if res.returncode == 0 and out.exists() and out.stat().st_size > MIN_RAW_BYTES:
        return audio is not None
    raise RuntimeError(f"双路拼合失败：{(res.stderr or '')[-400:]}")


def _md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def mark_clean(root: Path, out: Path, frames: int, green: float, duration_s: int,
               has_audio: bool = False) -> None:
    """把逐帧验收合格的成品登记进干净白名单 clean_clips.json。

    集成侧只读这份白名单生成前端可播的录像索引，任何绿片都进不来。
    写入用「临时文件 + rename」，避免集成 20 秒轮询读到半截 JSON。
    """
    idx_path = root / "clean_clips.json"
    try:
        idx = json.loads(idx_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        idx = {"version": 1, "clean": []}
    rel = f"{out.parent.name}/{out.name}"
    stem = out.name[:6]
    start_ms = None
    if len(stem) == 6 and stem.isdigit():
        try:
            d = datetime.strptime(out.parent.name, "%Y-%m-%d")
            start_ms = int(
                d.replace(hour=int(stem[:2]), minute=int(stem[2:4]),
                          second=int(stem[4:6])).timestamp() * 1000
            )
        except ValueError:
            pass
    rec = {
        "rel": rel,
        "name": out.name,
        "date": out.parent.name,
        "size": out.stat().st_size,
        "md5": _md5(out),
        "frames": frames,
        "green_ratio": round(green, 4),
        "duration_s": round(frames / 15.0, 2) if not duration_s else duration_s,
        "start_ms": start_ms,
        "codec": "h264+aac" if has_audio else "h264",
        "source": "sd",
        "has_audio": bool(has_audio),
        "usable_for_open": bool(re.fullmatch(r"\d{6}_sd\.mp4", out.name)),
        "verified_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "verified_by": f"ezviz_sd_pull.py 逐帧自检（{VERSION}）",
    }
    clean = [c for c in idx.get("clean", []) if c.get("rel") != rel]
    clean.append(rec)
    idx["clean"] = sorted(clean, key=lambda c: c["rel"])
    idx["generated_at"] = rec["verified_at"]
    idx["rule"] = {
        "max_green_ratio": 0.02,
        "min_frames": 15,
        "note": "逐帧解码统计纯绿像素占比；绿片一律不进匹配池",
    }
    atomic_write(idx_path, json.dumps(idx, ensure_ascii=False, indent=1))
    log(f"  已登记干净白名单：{rel}（{frames} 帧 / 绿 {green * 100:.2f}% / 音轨 {has_audio}）")


def event_priority(pending: list[dict], state_glob: str, window_s: int,
                   failures: dict | None = None) -> list[dict]:
    """把与开门 / 徘徊时刻接近的待补段排到最前，让低频补录优先产出门前录像。

    1 小时内取流失败过的段降到最后，避免定时任务一直卡在同一段 404 上。
    """
    times: list[int] = []
    lo_times: list[int] = []
    for p in sorted(glob.glob(state_glob)):
        try:
            d = json.loads(Path(p).read_text(encoding="utf-8"))["data"]
            # 只认门外开门（室内开门 open_type=5 没有门外画面，不取流）
            times += [int(e["open_time_ms"]) for e in (d.get("events") or [])
                      if not e.get("is_close") and e.get("open_time_ms")
                      and e.get("open_type") is not None
                      and int(e.get("open_type")) in OUTSIDE_OPEN_TYPES]
            # 徘徊唤醒同样要优先：它和开门是两条独立事件流，录像也在 SD 卡上。
            lo_times += [int(x["time_ms"]) for x in (d.get("loiter") or [])
                         if x.get("time_ms")]
        except (OSError, ValueError, KeyError, TypeError):
            continue
    times += lo_times
    if not times:
        log(f"  未读到门外开门/徘徊事件（{state_glob}），按时间倒序处理")
        return pending
    failures = failures or {}
    now = time.time()

    def nearest(seg: dict) -> float:
        # target dict 用 "moment"（事件时刻毫秒），旧版字段 "startTime" 已废弃
        t = int(seg.get("moment") or seg.get("startTime"))
        return min(abs(t - x) for x in times) / 1000.0

    def seg_key(s: dict) -> str:
        # 与 _run 的失败记录 key 完全一致：date_dir/stem（start 时刻，非 moment）
        return f"{s['date_dir'].name}/{s['stem']}"

    def recently_failed(seg: dict) -> bool:
        v = failures.get(seg_key(seg))
        if v is None:
            # 兼容旧版按 moment 记的降权键（与 start 差 lead 秒）
            st = datetime.fromtimestamp(int(seg.get("moment") or seg.get("startTime")) / 1000)
            v = failures.get(st.strftime("%Y-%m-%d/%H%M%S"))
        if v is None:
            return False
        ts = _fail_ts(v)
        return bool(ts) and now - ts < 3600

    hit = [s for s in pending if nearest(s) <= window_s]
    rest = [s for s in pending if nearest(s) > window_s]
    fresh = [s for s in hit if not recently_failed(s)]
    stale = [s for s in hit if recently_failed(s)]
    if hit:
        log(f"  按事件时刻优先：{len(hit)} 段命中 ±{window_s}s"
            f"（其中 {len(stale)} 段 1h 内失败过，降权；"
            f"读取 {len(times) - len(lo_times)} 条门外开门 + {len(lo_times)} 条徘徊）")
    # 命中事件最近优先：越新的开门越靠近现在，页面最上面那几条先有录像。
    # 用 -moment（事件时刻）倒序，保证 17:57 / 17:13 这类最近人脸开门排在徘徊段之前。
    by_newest = lambda s: -int(s.get("moment") or s.get("startTime"))
    return sorted(fresh, key=by_newest) + rest + sorted(stale, key=by_newest)


def _main() -> int:
    force_utf8()
    ensure_tz()
    ap = argparse.ArgumentParser(description="萤石门锁 SD 卡录像拉取到 HAOS /media（双路拆流版）")
    ap.add_argument("--dest", default=None,
                    help="目标根目录（HAOS 默认 /media/tpcamera/door-lock；Windows 默认 M:/tpcamera/door-lock）")
    ap.add_argument("--hours", type=int, default=24, help="向前查询多少小时")
    ap.add_argument("--limit", type=int, default=1, help="最多处理最近的几段，0=不限；默认 1 段低频运行")
    ap.add_argument("--retry", type=int, default=0,
                    help="已废弃（保留兼容，不再使用）：同一段改为 --max-attempts 次尝试、每次失败间隔 --retry-wait")
    ap.add_argument("--retry-wait", type=int, default=600,
                    help="失败后等待秒数（默认 600＝10 分钟）：失败后隔这么久才允许再拉同一段（由自动化每 10 分钟 tick 命中）")
    ap.add_argument("--retry-slack", type=int, default=90,
                    help="重试到期判定的余量秒数（默认 90）：失败距今 >= retry_wait-90 即视为到期，"
                         "保证整分 tick 一定能命中，不再因慢失败被顺延到 20 分钟后")
    ap.add_argument("--state-keep-days", type=int, default=7,
                    help="失败/放弃记录保留天数（默认 7 天）：超期旧键自动清理，防止状态文件只增不减")
    ap.add_argument("--max-attempts", type=int, default=5,
                    help="同一段累计最多取流几次（默认 5，跨轮累计）；全部失败后记入 .pull_dead.json 与 ezviz_pull_giveup.log，不再拉取")
    ap.add_argument("--cooldown", type=int, default=180,
                    help="成功补完一段后到下一段的间隔秒数（默认 180＝3 分钟，即每 3 分钟补一个）")
    ap.add_argument("--ffmpeg", default=None, help="ffmpeg 可执行文件，默认自动探测（HAOS 优先 /config/bin/ffmpeg）")
    ap.add_argument("--config-entries", default=None, help="HA 配置文件路径（默认按平台自动）")
    ap.add_argument("--state-glob", default=None, help="HA 持久化状态文件（读开门事件时间）")
    ap.add_argument("--keep-raw", action="store_true", help="保留 -c copy 的 .mkv 原件（默认删）")
    ap.add_argument("--dry-run", action="store_true", help="只列 SD 录像清单，不下载")
    ap.add_argument("--check", action="store_true", help="只做环境自检（凭据/ffmpeg/目录），不取流")
    ap.add_argument("--at", default="",
                    help="只补指定段，逗号分隔 HHMMSS 或 'YYYY-MM-DD HHMMSS'（配合 --limit）")
    ap.add_argument("--event-priority", action="store_true",
                    help="优先补与开门时刻接近的段，让低频补录先产出开门录像")
    ap.add_argument("--dedupe-window", type=int, default=45,
                    help="同一次活动的去重窗口（秒，默认 45）：±该范围内已有成品就不再重复取流")
    ap.add_argument("--event-window", type=int, default=90, help="开门时刻匹配窗口（秒）")
    ap.add_argument("--event-merge", type=int, default=20,
                    help="相邻锚点合并阈值（秒，默认 20）：同一瞬间的开门与徘徊只取一次流")
    ap.add_argument("--prefilter", dest="prefilter", action="store_true", default=True,
                    help="取流前用 App 通道 SD 段清单（只读，不唤醒门锁）预筛：该时刻没有录像段就不取流（默认开启）")
    ap.add_argument("--no-prefilter", dest="prefilter", action="store_false",
                    help="关闭 SD 段预筛（回退旧行为：有待补段就直接取流）")
    ap.add_argument("--prefilter-tol", type=int, default=5,
                    help="预筛命中判定容差秒数（默认 5）：锚点与段区间两端各放宽这么多秒仍算有录像")
    ap.add_argument("--prefilter-grace", type=int, default=600,
                    help="距事件不足这么多秒的段不做预筛（默认 600）：录像段可能还没封口同步，宁可多试一次")
    ap.add_argument("--lead", type=int, default=3,
                    help="回放窗口在事件时刻之前取几秒（默认 3）")
    ap.add_argument("--tail", type=int, default=9,
                    help="回放窗口在事件时刻之后取几秒（默认 9，覆盖一次开门录像）")
    ap.add_argument("--max-bytes", type=int, default=8 * 1024 * 1024,
                    help="单段取流字节上限（默认 8MiB）")
    ap.add_argument("--busy-wait", type=int, default=0,
                    help="已废弃，保留兼容：通道占用不再短等重试，统一按 --retry-wait 冷却")
    ap.add_argument("--log-file", default="", help="把日志同时追加到这个文件（HAOS 定时任务建议开）")
    ap.add_argument("--work-dir", default="",
                    help="中间文件目录（默认 <dest>/.work，与目标同盘，退出即清）")
    ap.add_argument("--min-interval", type=int, default=600,
                    help="两次真正取流之间的最小间隔秒数（默认 600）。门锁开门事件会频繁触发补录，"
                         "靠它挡住连续取流打爆回放通道（§8.5 冷却 15-20 分钟）。"
                         "取值必须小于 30 分钟定时周期，否则定时那轮会被自己的上一轮挡住")
    ap.add_argument("--max-failures", type=int, default=0,
                    help="已废弃（保留兼容，不再使用）：改用 --max-attempts")
    ap.add_argument("--no-throttle", action="store_true",
                    help="忽略最小间隔节流（手动补录时用）")
    ap.add_argument("--no-lock", action="store_true", help="不检查进程互斥锁")
    ap.add_argument("--no-index", action="store_true", help="不写干净白名单 clean_clips.json")
    ap.add_argument("--dual-road", action="store_true",
                    help="输出上摄在上/下摄在下的双路拼合成品（默认关闭＝只出 A 路）")
    ap.add_argument("--dual-width", type=int, default=720,
                    help="双路上下拼合后的总宽度，默认 720")
    ap.add_argument("--no-audio", action="store_true",
                    help="不保留音轨（默认保留；仅在音轨导致 mux 异常时应急用）")
    args = ap.parse_args()

    set_log_file(args.log_file or os.environ.get("EZVIZ_LOG_FILE") or None)
    log(f"=== ezviz_sd_pull {VERSION} 启动（{sys.platform}/{os.uname().machine if hasattr(os, 'uname') else '?'}） ===")

    dest_arg = args.dest or default_dest()
    cfg_arg = args.config_entries or default_config_entries()
    state_glob = args.state_glob or default_state_glob()
    ffmpeg = find_ffmpeg(args.ffmpeg)
    root = Path(dest_arg)

    # ---- 环境自检：一次把坑说清，别跑到一半才炸 ----
    cred = load_credentials(cfg_arg)
    version, problems = check_ffmpeg(ffmpeg)
    log(f"ffmpeg：{ffmpeg}")
    log(f"  版本：{version or '(未知)'}")
    log(f"设备：{cred['device_serial']}  凭据：{cfg_arg}")
    log(f"目标：{root}")
    if problems:
        for p in problems:
            log(f"  ✗ {p}")
        log("环境自检不通过：请换用带 libx264 的 ffmpeg（放到 /config/bin/ffmpeg 或指定 --ffmpeg）")
        pull_status.note(result="env", error_kind="env", error="ffmpeg 环境自检不通过")
        return 4
    log("  能力：libx264 / hevc 解码 / hevc_mp4toannexb 全部就绪")
    bad = check_writable(root)
    if bad:
        log(f"  ✗ {bad}")
        pull_status.note(result="env", error_kind="env", error=str(bad)[:300])
        return 4
    if args.check:
        pull_status.disable()
        log("环境自检通过（--check 模式，不取流）")
        return 0

    lock = RunLock(root / ".pull.lock")
    if not args.no_lock and not lock.acquire():
        log("另一个补录进程正在运行（.pull.lock 被占用），本轮跳过")
        pull_status.note(result="busy")
        return 3
    try:
        return _run(args, cred, ffmpeg, root, state_glob)
    finally:
        lock.release()



_pull_playback = None  # 运行期由 _run 注入（避免顶层导入副作用）



def detect_tracks(path: Path, ffmpeg: str = "ffmpeg") -> list[tuple[int, int, int]]:
    """列出文件里的视频轨：(序号, 宽, 高)。读不出来返回空列表。"""
    try:
        res = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", str(path)],
            capture_output=True, text=True, errors="replace", timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    tracks: list[tuple[int, int, int]] = []
    order = 0
    for line in (res.stderr or "").splitlines():
        if line.startswith("Output #") or "Stream mapping:" in line:
            break
        if "Stream #" not in line or "Video:" not in line:
            continue
        m = re.search(r"(\d{2,5})x(\d{2,5})", line)
        if not m:
            continue
        tracks.append((order, int(m.group(1)), int(m.group(2))))
        order += 1
    return tracks


def pick_tracks(tracks: list[tuple[int, int, int]]) -> tuple[int, int | None]:
    """认出上摄 / 下摄：竖屏(高>宽,1504x1968)是上摄人脸猫眼，横屏(宽>高,1920x1080)是下摄俯拍。

    实测（2026-12-20 抽帧）：竖屏=人脸正面、横屏=俯拍地面/脚部。
    拼合时上摄(竖屏)在上、下摄(横屏)在下，才符合"人脸在上、地面在下"。
    两条轨的画幅不固定顺序，所以不能按序号硬编码。
    """
    if not tracks:
        raise RuntimeError("没探测到任何视频轨")
    portrait = [t for t in tracks if t[2] > t[1]]   # 竖屏 = 上摄人脸
    landscape = [t for t in tracks if t[1] > t[2]]  # 横屏 = 下摄俯拍地面
    if not landscape or not portrait:
        raise RuntimeError(f"没认出上下两摄（探测到 {len(tracks)} 轨：{tracks}）")
    return portrait[0][0], landscape[0][0]


def dump_track(ffmpeg: str, src: Path, index: int, dest: Path) -> tuple[Path, str]:
    """把指定视频轨原样转成 Annex-B H.265 文件（供重编码用），返回路径与描述。"""
    res = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
         "-i", str(src), "-map", f"0:v:{index}",
         "-c", "copy", "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", str(dest)],
        capture_output=True, text=True, errors="replace", timeout=120,
    )
    if not dest.is_file() or dest.stat().st_size < MIN_RAW_BYTES:
        raise RuntimeError(
            f"第 {index} 路视频导出失败：{(res.stderr or '')[-160:]}"
        )
    return dest, f"{dest.stat().st_size} B"


# 与 custom_components/ezviz_lock/const.py 的 OUTSIDE_OPEN_TYPES 保持一致。
# 室内开门（open_type=5，user="用户"）物理上没有门外画面，不写 SD 录像，
# 不得作为取流锚点（2026-12-29 用户确认：所有写"用户"的室内开门全部无录像）。
OUTSIDE_OPEN_TYPES = {0, 1, 2, 3, 4, 6, 7}


def _read_event_times(state_glob: str, lookback_s: int) -> list[int]:
    """只采集会产生 SD 录像的告警锚点：门外开门（人脸/抓拍告警）与徘徊告警。

    室内开门（open_type=5 / "用户"）与关门事件不写 SD 录像，跳过，
    避免向门锁请求不存在的回放段（必然 5402 且唤醒门锁耗电）。
    """
    times: list[int] = []
    now = time.time()
    for path in sorted(glob.glob(state_glob)):
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))["data"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        for ev in data.get("events") or []:
            ms = ev.get("open_time_ms")
            if not ms or ev.get("is_close"):
                continue
            op = ev.get("open_type")
            # 只保留门外开门类型（会触发人脸/抓拍告警并写 SD 录像）
            if op is None or int(op) not in OUTSIDE_OPEN_TYPES:
                continue
            if now - int(ms) / 1000 <= lookback_s:
                times.append(int(ms))
        for lo in data.get("loiter") or []:
            ms = lo.get("time_ms")
            if ms and now - int(ms) / 1000 <= lookback_s:
                times.append(int(ms))
    return sorted(set(times))


def _merge_close_anchors(times: list[int], gap_s: int = 20) -> list[tuple[int, int]]:
    """把间隔小于 gap_s 的相邻锚点合并成一个「活动区间」：(最早时刻, 最晚时刻)。

    同一瞬间集成可能分别记一条「门外开门」和一条「徘徊告警」，两者相差 1~18 秒，
    对应的是同一段 SD 录像，分开取流只会得到内容重叠的两份片。
    合并后取最早时刻做窗口起点、最晚时刻做窗口终点，保证窗口仍覆盖整次活动。
    """
    if not times:
        return []
    gap_ms = max(0, int(gap_s)) * 1000
    ordered = sorted(int(t) for t in times)
    spans: list[tuple[int, int]] = [(ordered[0], ordered[0])]
    for ms in ordered[1:]:
        first, last = spans[-1]
        if ms - last <= gap_ms:
            spans[-1] = (first, ms)
        else:
            spans.append((ms, ms))
    return spans

def build_event_targets(times, root: Path, *, lead: int, tail: int,
                        dedupe_window: int = 30) -> list[dict]:
    """把事件时刻变成待补目标：以开门时刻为锚点，向前 lead 秒、向后 tail 秒。

    ``times`` 可以是纯时刻列表，也可以是 :func:`_merge_close_anchors` 给出的
    ``(最早, 最晚)`` 活动区间。不再有「段清单」，所以「已补过」按落盘文件判断：
    同名 ``_sd.mp4`` / 历史遗留 ``_cloud.mp4`` 存在且够大即完成；另外同日目录里
    任何起始时刻落在 ±dedupe_window 秒内、大小合格的片也算已有（同一活动只出一份片）。
    """
    targets: list[dict] = []
    for item in times:
        if isinstance(item, (tuple, list)):
            first_ms, last_ms = int(item[0]), int(item[1])
        else:
            first_ms = last_ms = int(item)
        start = datetime.fromtimestamp(first_ms / 1000) - timedelta(seconds=lead)
        end = datetime.fromtimestamp(last_ms / 1000) + timedelta(seconds=tail)
        stem = start.strftime("%H%M%S")
        date_dir = root / start.strftime("%Y-%m-%d")
        done = False
        existing = None
        for suffix in ("_sd.mp4", "_cloud.mp4"):
            probe = date_dir / (stem + suffix)
            if probe.is_file() and probe.stat().st_size > MIN_RAW_BYTES:
                done = True
                break
        if not done and dedupe_window >= 0:
            existing = _clip_near(date_dir, first_ms, last_ms, dedupe_window)
            done = existing is not None
        targets.append({
            "moment": first_ms,
            "start": start,
            "end": end,
            "stem": stem,
            "date_dir": date_dir,
            "done": done,
            "dup_of": existing.name if existing is not None else None,
        })
    return targets


def _clip_near(date_dir: Path, first_ms: int, last_ms: int,
               window_s: int) -> Path | None:
    """同日目录里是否已有覆盖这次活动的成品（±window_s 秒内起始的 _sd/_cloud 片）。"""
    if not date_dir.is_dir():
        return None
    lo = min(first_ms, last_ms) - window_s * 1000
    hi = max(first_ms, last_ms) + window_s * 1000
    day = date_dir.name
    for suffix in ("_sd.mp4", "_cloud.mp4"):
        for p in date_dir.glob("??????" + suffix):
            try:
                s = datetime.strptime(f"{day} {p.name[:6]}", "%Y-%m-%d %H%M%S")
            except ValueError:
                continue
            ms = int(s.timestamp() * 1000)
            if lo <= ms <= hi and p.stat().st_size > MIN_RAW_BYTES:
                return p
    return None


def find_other_clip(root: Path, start: datetime, suffix: str,
                    window_s: int = 15) -> Path | None:
    """同一事件是否已被「另一条链路」补过（按起始时刻 ±window_s 判定）。

    SD 段与云段的起始时刻实测只差 1–3 秒（例：SD 20:55:39 / 云 20:55:38），
    所以用 15 秒窗口足够合并同一事件，又不会误伤相隔较远的两次开门。
    """
    date_dir = root / start.strftime("%Y-%m-%d")
    if not date_dir.is_dir():
        return None
    mine = date_dir / (start.strftime("%H%M%S") + suffix)
    if mine.exists() and mine.stat().st_size > MIN_RAW_BYTES:
        return mine
    target = int(start.timestamp())
    for p in date_dir.glob("??????" + suffix):
        try:
            t = datetime.strptime(p.name[:6], "%H%M%S")
        except ValueError:
            continue
        ts = int(t.replace(year=start.year, month=start.month,
                           day=start.day).timestamp())
        if abs(ts - target) <= window_s and p.stat().st_size > MIN_RAW_BYTES:
            return p
    return None


def parse_record_spans(records: list[dict]) -> list[tuple[int, int]]:
    """把 App 通道 ``streaming/records`` 返回的 ``records[]`` 解析成毫秒区间列表。

    每项 ``begin`` / ``end`` 是设备本地时间字符串 "2026-12-31T11:29:39"。
    解析失败的单条忽略（不因脏数据整批失败）。
    """
    spans: list[tuple[int, int]] = []
    for it in records or []:
        if not isinstance(it, dict):
            continue
        try:
            b = datetime.strptime(str(it.get("begin") or "")[:19], "%Y-%m-%dT%H:%M:%S")
            e = datetime.strptime(str(it.get("end") or "")[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue
        if e < b:
            b, e = e, b
        spans.append((int(b.timestamp() * 1000), int(e.timestamp() * 1000)))
    spans.sort()
    return spans


def has_sd_segment(spans: list[tuple[int, int]], start_ms: int, end_ms: int,
                   tol_ms: int = 5000) -> bool:
    """[start_ms, end_ms] 与任一 SD 段区间有重叠（两端各放宽 tol_ms）即算有录像。"""
    lo = min(start_ms, end_ms) - tol_ms
    hi = max(start_ms, end_ms) + tol_ms
    return any(s <= hi and e >= lo for s, e in spans)


def prefilter_by_sd_records(session, serial: str, targets: list[dict], *,
                            tol_s: int = 5, grace_s: int = 600,
                            now_s: float | None = None) -> tuple[list[dict], list[dict], dict]:
    """方案 A：取流前用 App 通道只读段清单预筛，SD 卡上没有录像的直接不取流。

    门锁被唤醒的唯一原因是 ``pull_playback``（回放请求）。历史失败里 95% 是
    ``result=5402``（该时刻没有可用回放），也就是"SD 卡上根本没有这段录像"，却
    每次都把门锁唤醒一次、白烧一次电池。``/v3/streaming/records`` 只查云端段
    清单，不向设备发起任何请求、不唤醒门锁，因此先用它判断"这段时间有没有录像"。

    规则：
      * 距事件时刻不足 ``grace_s``（默认 10 分钟）的段**不预筛**——录像段清单可能
        还没封口/同步，宁可多试一次也不误杀新片；
      * 某天段清单查询失败 → 当天所有段**全部保留**（fail-open，回退旧行为）；
      * 仅当某天清单查询成功且窗口与所有段都不重叠时，才判为「无 SD 录像」并丢弃。

    返回 ``(保留列表, 丢弃列表, 统计)``；丢弃项在 ``targets`` 字典上补 ``prefilter_reason``。
    """
    now = time.time() if now_s is None else now_s
    tol_ms = max(0, int(tol_s)) * 1000
    days: dict[str, dict] = {}
    kept: list[dict] = []
    dropped: list[dict] = []
    skipped_recent = 0

    for t in targets:
        moment = int(t["moment"])
        if now - moment / 1000.0 < max(0, int(grace_s)):
            skipped_recent += 1
            kept.append(t)
            continue
        start_ms = int(t["start"].timestamp() * 1000)
        end_ms = int(t["end"].timestamp() * 1000)
        need_days = {t["start"].strftime("%Y-%m-%d"), t["end"].strftime("%Y-%m-%d"),
                     datetime.fromtimestamp(moment / 1000).strftime("%Y-%m-%d")}
        spans: list[tuple[int, int]] = []
        ok_all = True
        err_text = ""
        for day in sorted(need_days):
            info = days.get(day)
            if info is None:
                try:
                    recs = session.sd_records(serial, day)
                    info = {"spans": parse_record_spans(recs), "err": "", "n": len(recs)}
                except Exception as err:  # noqa: BLE001 - 预筛失败不能拖垮取流
                    info = {"spans": [], "err": str(err)[:120], "n": -1}
                days[day] = info
            if info["err"]:
                ok_all = False
                err_text = info["err"]
                break
            spans.extend(info["spans"])
        if not ok_all:
            t["prefilter_err"] = err_text
            kept.append(t)
            continue
        if has_sd_segment(spans, start_ms, end_ms, tol_ms):
            kept.append(t)
        else:
            t["prefilter_reason"] = "SD 卡段清单无覆盖该时刻的录像段"
            dropped.append(t)

    stats = {
        "days": len(days),
        "day_errors": sum(1 for v in days.values() if v["err"]),
        "skipped_recent": skipped_recent,
        "kept": len(kept),
        "dropped": len(dropped),
    }
    return kept, dropped, stats


def _fail_key(seg: dict) -> str:
    """失败/放弃记录的键：<日期>/<HHMMSS>（不含 _sd 后缀，与目标 stem 一致）。"""
    return f"{seg['date_dir'].name}/{seg['stem']}"


def _fail_count(rec) -> int:
    """兼容旧版数字型记录（只有时间戳）与新版 {ts,count,error} 字典。"""
    if isinstance(rec, dict):
        try:
            return int(rec.get("count") or 0)
        except (TypeError, ValueError):
            return 0
    return 1 if rec else 0


def _fail_ts(rec) -> float:
    if isinstance(rec, dict):
        try:
            return float(rec.get("ts") or 0)
        except (TypeError, ValueError):
            return 0.0
    try:
        return float(rec or 0)
    except (TypeError, ValueError):
        return 0.0


def _attempts_limit(rec, max_attempts: int) -> int:
    """该段的实际尝试上限（方案 B）。

    ``kind == "no_recording"``（result=5402 该时刻没有可用回放）是确定性失败，
    只给 ``NO_RECORDING_ATTEMPTS`` 次（默认 2＝首轮 + 重试 1 次）；其它失败维持
    ``--max-attempts``（默认 5）。旧状态里没有 kind 字段的记录不享受快失败，
    保持原有 5 次行为。
    """
    if isinstance(rec, dict) and rec.get("kind") == "no_recording":
        return min(max_attempts, NO_RECORDING_ATTEMPTS)
    return max_attempts


def _giveup_log(msg: str) -> None:
    """5 次全失败后的「放弃记录」单独落一份日志，方便事后翻查。"""
    log(msg)
    base = None
    try:
        base = pull_status.status_path("sd").parent
    except Exception:  # noqa: BLE001
        base = None
    if base is None:
        return
    try:
        base.mkdir(parents=True, exist_ok=True)
        with (base / "ezviz_pull_giveup.log").open("a", encoding="utf-8") as fh:
            fh.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except OSError:
        pass


def _prune_state(failures: dict, dead: dict, now_s: float,
                 keep_days: int = 7) -> tuple[int, int]:
    """清掉过期的失败/放弃记录，防止两个状态文件只增不减。

    - 键里的日期早于 (今天 - keep_days) 的一律删除（近 24h 锚点不可能再命中这些键）；
    - 时间戳（ts / failed_at）早于 keep_days 天的也删除（防时间戳与键日期不符的脏记录）；
    - 已进入放弃清单的失败计数没有意义，顺手删掉。
    """
    cutoff = now_s - max(1, keep_days) * 86400
    oldest_day = (datetime.fromtimestamp(cutoff)).strftime("%Y-%m-%d")

    def _stale(key: str, rec) -> bool:
        day = key.split("/", 1)[0]
        if day < oldest_day:
            return True
        ts = _fail_ts(rec)
        if isinstance(rec, dict) and rec.get("failed_at"):
            try:
                ts = max(ts, float(rec.get("failed_at")))
            except (TypeError, ValueError):
                pass
        return bool(ts) and ts < cutoff

    nf = 0
    for k in list(failures):
        if _stale(k, failures[k]) or k in dead:
            failures.pop(k, None)
            nf += 1
    nd = 0
    for k in list(dead):
        if _stale(k, dead[k]):
            dead.pop(k, None)
            nd += 1
    return nf, nd


def _run(args, cred: dict, ffmpeg: str, root: Path, state_glob: str) -> int:
    global _pull_playback
    if _pull_playback is None:
        from ezviz_vtm import pull_playback as _pp
        _pull_playback = _pp

    # 以本地记录的「门外开门 / 徘徊」事件时刻为锚点，逐次请求该时刻附近一小段回放。
    # 室内开门（open_type=5）物理上没有门外画面，已在 _read_event_times 里过滤掉，不取流。
    raw_times = _read_event_times(state_glob, args.hours * 3600)
    # 同一个「门口活动」常被集成记成相邻两条锚点（人脸开门 + 紧随的徘徊告警），
    # 实测只差 2~18 秒。相邻锚点间隔小于 --event-merge 时合并成一个，避免重复取流与重复出片。
    times = _merge_close_anchors(raw_times, args.event_merge)
    log(f"设备 {cred['device_serial']}：近 {args.hours}h 记录到 {len(times)} 个可补事件"
        f"（已排除室内开门/关门；原始锚点 {len(raw_times)} 个，"
        f"{args.event_merge}s 内合并 {len(raw_times) - len(times)} 个）")
    targets = build_event_targets(times, root, lead=args.lead, tail=args.tail,
                                  dedupe_window=int(getattr(args, "dedupe_window", 45)))
    pending = [t for t in targets if not t["done"]]
    log(f"其中待补 {len(pending)} 个（已有 {len(targets) - len(pending)} 个）")
    segs = targets  # 后面的循环统一按目标处理
    fail_path = root / ".pull_failures.json"
    try:
        raw_fail: dict = json.loads(fail_path.read_text(encoding="utf-8"))
        if not isinstance(raw_fail, dict):
            raw_fail = {}
    except (OSError, ValueError):
        raw_fail = {}
    # 统一成 {ts,count,error} 结构（旧数字记录换算成 count=1）
    failures: dict = {}
    for k, v in raw_fail.items():
        if isinstance(v, dict):
            failures[k] = v
        else:
            failures[k] = {"ts": _fail_ts(v), "count": 1, "error": ""}
    dead_path = root / ".pull_dead.json"
    try:
        dead: dict = json.loads(dead_path.read_text(encoding="utf-8"))
        if not isinstance(dead, dict):
            dead = {}
    except (OSError, ValueError):
        dead = {}
    max_attempts = max(1, int(getattr(args, "max_attempts", 5) or 5))
    retry_wait = max(0, int(args.retry_wait))
    # 状态文件只增不减会越滚越大：按 --state-keep-days（默认 7 天）清掉过期记录
    _pruned_f, _pruned_d = _prune_state(
        failures, dead, time.time(), int(getattr(args, "state_keep_days", 7) or 7))
    if _pruned_f or _pruned_d:
        log(f"  清理过期状态：失败记录 -{_pruned_f} 条 / 放弃清单 -{_pruned_d} 条"
            f"（保留最近 {int(getattr(args, 'state_keep_days', 7) or 7)} 天）")
        try:
            atomic_write(fail_path, json.dumps(failures, ensure_ascii=False))
            atomic_write(dead_path, json.dumps(dead, ensure_ascii=False, indent=1))
        except OSError as err:
            log(f"  状态文件写入跳过：{err}")

    if args.at:
        wanted = {x.strip() for x in args.at.split(",") if x.strip()}
        def _wanted(t: dict) -> bool:
            at = datetime.fromtimestamp(t["moment"] / 1000)
            return (at.strftime("%H%M%S") in wanted
                    or at.strftime("%Y-%m-%d %H%M%S") in wanted)
        pending = [t for t in pending if _wanted(t)]
        log(f"  --at 指定 {len(wanted)} 个时刻，命中待补 {len(pending)} 个")
    elif dead:
        before = len(pending)
        pending = [t for t in pending if _fail_key(t) not in dead]
        if before != len(pending):
            log(f"  放弃清单过滤：跳过 {before - len(pending)} 段"
                f"（已累计失败 {max_attempts} 次，记于 {dead_path.name}，不再拉取）")

    _oldest = min((int(t["moment"]) for t in pending), default=None)
    pull_status.note(segs=len(segs), pending=len(pending),
                     pending_oldest_ts=(_oldest // 1000 if _oldest else None))

    if args.dry_run:
        pull_status.disable()
        for t in pending:
            at = datetime.fromtimestamp(t["moment"] / 1000)
            k = _fail_key(t)
            log(f"  待补 {at:%Y-%m-%d %H:%M:%S}  窗口 "
                f"{t['start']:%H:%M:%S}~{t['end']:%H:%M:%S}  已失败 {_fail_count(failures.get(k))} 次")
        # --dry-run 也顺带做一次「只读」SD 段预筛预览：只查段清单，不取流、不唤醒门锁，
        # 方便验证预筛判定（--no-prefilter 可跳过）。
        if bool(getattr(args, "prefilter", True)) and not args.at and pending:
            try:
                preview = _VtmSession(json.loads(Path(os.environ.get(
                    "EZVIZ_APP_CONFIG", str(HA_CONFIG_DIR / "ezviz_lock_app.json"))
                ).read_text(encoding="utf-8")))
                _kept, _dropped, _st = prefilter_by_sd_records(
                    preview, cred["device_serial"], pending,
                    tol_s=int(getattr(args, "prefilter_tol", 5) or 5),
                    grace_s=int(getattr(args, "prefilter_grace", 600) or 600))
                log(f"  [dry-run] SD 段预筛预览：查询 {_st['days']} 天（失败 {_st['day_errors']} 天），"
                    f"可补 {_st['kept']} 段 / 预计跳过 {_st['dropped']} 段"
                    f"（{_st['skipped_recent']} 段距事件不足 {getattr(args, 'prefilter_grace', 600)}s 不预筛）")
            except Exception as err:  # noqa: BLE001 - 预览失败不影响 dry-run 结果
                log(f"  [dry-run] SD 段预筛预览失败（不影响结果）：{err}")
        return 0

    now_s = time.time()
    # tick 在整分 :00 触发，而失败落在 tick 后几秒到几十秒（慢失败可到 45s 以上）。
    # 留 90s 余量（--retry-slack）：只要失败时间距今 >= retry_wait-90，本轮就判「到期」，
    # 下一次 10 分钟 tick 一定能命中，不再出现「慢失败被顺延到 20 分钟后」的抖动（旧值 30s 会抖）。
    retry_slack = max(0, int(getattr(args, "retry_slack", 90) or 0))
    retry_due_s = max(0, retry_wait - retry_slack)

    # 还没满上限的段按 10 分钟节奏重试：未到 --retry-wait 的暂时不算（留到下一次 tick）。
    # 上限按失败类型区分（方案 B）：5402 无回放只允许 NO_RECORDING_ATTEMPTS 次。
    def _cooling(t: dict) -> bool:
        k = _fail_key(t)
        rec = failures.get(k)
        c = _fail_count(rec)
        return 0 < c < _attempts_limit(rec, max_attempts) and now_s - _fail_ts(rec) < retry_due_s

    # --event-priority：把「最近的门外开门 / 徘徊事件」排到最前。
    if args.event_priority and not args.at:
        pending = event_priority(pending, state_glob, args.event_window, failures)
    ready = [t for t in pending if not _cooling(t)]
    if len(ready) != len(pending):
        log(f"  冷却中跳过 {len(pending) - len(ready)} 段（距上次失败不足 {retry_wait}s，留到下次）")
    # 新段优先（新开门要尽快出片）；到期重试段只保留 1 个名额（limit>=2 时），
    # 避免旧失败段永远排在新事件前面；fresh 不足时其余名额都给到期重试。
    fresh_list = [t for t in ready if _fail_count(failures.get(_fail_key(t))) == 0]
    due_list = [t for t in ready if _fail_count(failures.get(_fail_key(t))) > 0]
    if args.event_priority or args.at:
        lim = int(args.limit or 0)
        if fresh_list and due_list and lim:
            reserve = 1 if lim >= 2 else 0
            take_fresh = fresh_list[: lim - reserve]
            take_due = due_list[: max(0, lim - len(take_fresh))]
            log(f"  新段 {len(fresh_list)} 个优先出片，到期重试 {len(due_list)} 个保留 {len(take_due)} 个名额")
            segs = take_fresh + take_due
        elif fresh_list:
            segs = fresh_list[:lim] if lim else fresh_list
            if due_list:
                log(f"  新段 {len(fresh_list)} 个优先，到期重试 {len(due_list)} 个排队等名额")
        else:
            segs = due_list[:lim] if lim else due_list
    else:
        ranked = fresh_list + due_list
        segs = ranked[-args.limit :] if args.limit else ranked
    if not segs:
        log(f"没有可补录像（待补 {len(pending)} 段均在冷却/已处理），结束（退出码 {EXIT_NO_CLIP}）")
        pull_status.note(result="noop")
        return EXIT_NO_CLIP

    # 惰性建会话辅助：不触发任何设备请求，只有取流 / 段清单查询才会用到 session。
    def _make_session():
        app_cfg_path = Path(os.environ.get(
            "EZVIZ_APP_CONFIG", str(HA_CONFIG_DIR / "ezviz_lock_app.json")))
        try:
            app_cfg = json.loads(app_cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            raise SystemExit(f"读取 App 配置失败（{app_cfg_path}）：{err}")
        return _VtmSession(app_cfg)

    session = None

    # 方案 A 预筛：取流前先用 App 通道的 SD 段清单（只读，不唤醒门锁）判断有没有录像，
    # 没有的直接跳过，避免每次都为「不存在的录像」把门锁唤醒一次（5402 占历史失败 95%）。
    # --at 手动补指定段、--no-prefilter 时不做预筛。
    pf_on = bool(getattr(args, "prefilter", True))
    pf_tol = int(getattr(args, "prefilter_tol", 5) or 5)
    pf_grace = int(getattr(args, "prefilter_grace", 600) or 600)
    if pf_on and not args.at:
        session = _make_session()
        kept, dropped, pstats = prefilter_by_sd_records(
            session, cred["device_serial"], segs, tol_s=pf_tol, grace_s=pf_grace)
        log(f"  SD 段预筛：查询 {pstats['days']} 天段清单（失败 {pstats['day_errors']} 天，"
            f"失败当天回退为直接取流），保留 {pstats['kept']} 段 / 跳过 {pstats['dropped']} 段"
            f"（{pstats['skipped_recent']} 段距事件不足 {pf_grace}s 不预筛）")
        if dropped:
            wrote = False
            for t in dropped:
                k = _fail_key(t)
                if k not in dead:
                    at = datetime.fromtimestamp(t["moment"] / 1000)
                    dead[k] = {"attempts": 0, "failed_at": time.time(),
                               "reason": "SD 段预筛：App 段清单显示该时刻没有录像段，未取流（不唤醒门锁）"}
                    wrote = True
                    log(f"  跳过 {at:%m-%d %H:%M:%S}（{t['start']:%H:%M:%S}~{t['end']:%H:%M:%S}）："
                        f"SD 卡上无覆盖该时刻的录像段，不取流")
            if wrote:
                try:
                    atomic_write(dead_path, json.dumps(dead, ensure_ascii=False, indent=1))
                except OSError as err:
                    log(f"  放弃清单写入跳过：{err}")
        segs = kept
        if not segs:
            log("没有可补录像（SD 段预筛后无可取段），结束（退出码 %d）" % EXIT_NO_CLIP)
            pull_status.note(result="noop")
            return EXIT_NO_CLIP

    # 节流：距上次取流不足 --min-interval（默认 1800s）整轮跳过；
    # 例外：有「到期重试」的段（上次失败已隔满 retry-wait）时，允许按 10 分钟节奏重试。
    due_retry = any(_fail_count(failures.get(_fail_key(t))) > 0 for t in segs)
    if args.min_interval > 0 and not args.at and not args.no_throttle:
        st_path = root / ".pull_state.json"
        last_ms = 0
        try:
            last_ms = int((json.loads(st_path.read_text(encoding="utf-8")) or {}).get("last_pull_ms") or 0)
        except (OSError, ValueError, AttributeError):
            last_ms = 0
        if last_ms:
            gap = now_s - last_ms / 1000.0
            allow_retry = due_retry and gap >= retry_due_s
            if gap < args.min_interval and not allow_retry:
                log(f"距上次取流 {gap:.0f}s，未到最小间隔 {args.min_interval}s："
                    f"本轮跳过，待补 {len(pending)} 段留待下次")
                pull_status.note(result="throttled")
                return 5

    # 惰性建会话：确实要取流了才登录 App 通道 / 连中转（没事可做不碰门锁）
    if session is None:
        session = _make_session()
    try:
        endpoint = session.endpoint(cred["device_serial"])
        log(f"取流通道：{endpoint.host}:{endpoint.port}（App 中转，不走开放平台）")
    except Exception as err:  # noqa: BLE001
        log(f"取流会话获取失败：{err}")
        pull_status.note(result="abort", error_kind="other", error=str(err)[:300])
        return 2

    # 中间文件：默认与目标同盘（HAOS 上 /tmp 在 overlay，够用但同盘更稳）
    work_root = Path(args.work_dir) if args.work_dir else root / ".work"
    try:
        work_root.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        log(f"中间目录不可用（{err}），改用系统临时目录")
        work_root = Path(tempfile.gettempdir())

    def _save_state() -> None:
        try:
            atomic_write(root / ".pull_state.json",
                         json.dumps({"last_pull_ms": int(time.time() * 1000),
                                     "min_interval_s": args.min_interval}, ensure_ascii=False))
        except OSError as err:
            log(f"  节流状态写入跳过：{err}")

    ok = skipped = failed = 0
    for idx, seg in enumerate(segs, 1):
        start = seg["start"]
        duration = max(3, int((seg["end"] - start).total_seconds()))
        date_dir = seg["date_dir"]
        stem = seg["stem"] + "_sd"
        out_mp4 = date_dir / f"{stem}.mp4"
        keep_mkv = date_dir / f"{stem}.mkv"   # 仅 --keep-raw 时才复制回交付目录
        if out_mp4.exists() and out_mp4.stat().st_size > MIN_RAW_BYTES:
            log(f"[{idx}/{len(segs)}] {stem} 已存在，跳过")
            skipped += 1
            continue
        if seg.get("dup_of"):
            log(f"[{idx}/{len(segs)}] {stem} 该活动已有成片 {seg['dup_of']}，跳过（不重复取流）")
            skipped += 1
            continue

        key = _fail_key(seg)
        rec = failures.get(key)
        count = _fail_count(rec)
        seg_limit = _attempts_limit(rec, max_attempts)
        if count >= seg_limit:
            # 历史遗留：失败已达上限但还没归入放弃清单（5402 无回放的段上限是 2 次）
            dead[key] = {"attempts": count, "failed_at": _fail_ts(rec) or time.time(),
                         "reason": f"累计失败 {count} 次，放弃该段不再拉取"}
            _giveup_log(f"放弃 {key}：累计失败 {count} 次（已达上限 {seg_limit}），不再拉取")
            try:
                atomic_write(dead_path, json.dumps(dead, ensure_ascii=False, indent=1))
            except OSError as err:
                log(f"  放弃清单写入跳过：{err}")
            failed += 1
            continue
        if rec:
            log(f"[{idx}/{len(segs)}] {start:%m-%d %H:%M:%S} 之前已失败 {count} 次，本次为第 {count + 1}/{seg_limit} 次尝试")
        log(f"[{idx}/{len(segs)}] {start:%m-%d %H:%M:%S} 时长 {duration}s -> {out_mp4}")

        _save_state()
        good = False
        err_msg = ""
        fail_kind = ""   # 方案 B：VmtNoRecording(5402) 记为 "no_recording"，走快失败上限
        td = tempfile.mkdtemp(prefix="ezviz_pull_", dir=str(work_root))
        try:
            raw_mkv = Path(td) / f"{stem}.mkv"
            try:
                try:
                    date_dir.mkdir(parents=True, exist_ok=True)
                except (PermissionError, OSError) as err:
                    raise RuntimeError(
                        f"{date_dir} 不可写（{err}）：请检查挂载点是否在线"
                    ) from None
                raw_mkv.unlink(missing_ok=True)
                ps_path = Path(td) / f"{stem}.ps"
                try:
                    # 每段重新取一次端点：连续用同一会话标识容易被服务器判占用
                    endpoint = session.endpoint(cred["device_serial"])
                except Exception as err:  # noqa: BLE001
                    log(f"  刷新取流会话失败：{err}")
                blob = _pull_playback(
                    endpoint, seg["start"], seg["end"],
                    max_bytes=args.max_bytes,
                )
                if len(blob) < MIN_RAW_BYTES:
                    raise ChannelUnavailable(
                        f"回放没取到数据（{len(blob)} B，该时刻可能无录像）"
                    )
                ps_path.write_bytes(blob)
                log(f"  取到码流 {len(blob)} B")
                audio_present = pull_raw(ffmpeg, str(ps_path), raw_mkv, duration)
                if not raw_mkv.exists() or raw_mkv.stat().st_size < MIN_RAW_BYTES:
                    size = raw_mkv.stat().st_size if raw_mkv.exists() else 0
                    raise ChannelUnavailable(f"回放流无数据/仅提示图（{size} B）")
                info = probe_stream(ffmpeg, raw_mkv)
                if is_placeholder(info):
                    raise ChannelUnavailable(f"只拿到 512x288 提示流（{info[:70]}）")
                log(f"  原件 {raw_mkv.stat().st_size} B | {info[:100]} | 音轨 {audio_present}")
                # App 中转通道给的是 MPEG-PS，上下两摄是各自独立的视频轨，
                # 直接按画幅认出两条轨（竖屏=上摄人脸，横屏=下摄俯拍）。
                tracks = detect_tracks(raw_mkv, ffmpeg)
                up_idx, down_idx = pick_tracks(tracks)
                h265, desc = dump_track(ffmpeg, raw_mkv, up_idx, Path(td) / "up.h265")
                down_h265 = None
                if down_idx is not None:
                    down_h265, _ = dump_track(
                        ffmpeg, raw_mkv, down_idx, Path(td) / "down.h265"
                    )
                log(f"  轨道：上摄 #{up_idx}"
                    + (f" / 下摄 #{down_idx}" if down_idx is not None else "（未找到下摄）")
                    + f"，上摄 {desc}")
                audio_m4a = None
                if audio_present and not args.no_audio:
                    audio_m4a = Path(td) / f"{stem}.m4a"
                    if not extract_audio(ffmpeg, raw_mkv, audio_m4a):
                        log("  音轨抽取失败，本段退化为无声音（不影响画面）")
                        audio_m4a = None
                dual_done = False
                if args.dual_road and down_h265 is not None:
                    try:
                        n_up, g_up = green_frame_ratio(ffmpeg, h265)
                        n_dn, g_dn = green_frame_ratio(ffmpeg, down_h265)
                        if n_up < 15 or g_up > 0.02 or n_dn < 15 or g_dn > 0.02:
                            raise RuntimeError(
                                f"轨道不干净（上 {n_up} 帧/绿 {g_up * 100:.1f}%，"
                                f"下 {n_dn} 帧/绿 {g_dn * 100:.1f}%）"
                            )
                        has_audio = to_playable_dual(
                            ffmpeg, h265, down_h265, out_mp4, audio_m4a,
                            width=args.dual_width
                        )
                        desc = f"双路上下拼合 上摄 {n_up} 帧 + 下摄 {n_dn} 帧"
                        dual_done = True
                    except Exception as err:  # noqa: BLE001 - 双路失败退单路，别丢片
                        log(f"  双路拼合失败，回退单路上摄：{err}")
                if not dual_done:
                    has_audio = to_playable(ffmpeg, h265, out_mp4, audio_m4a)
                # 成品逐帧兜底：拆流选错路 / 编码异常时，绿片绝不落到交付目录
                n, green = green_frame_ratio(ffmpeg, out_mp4)
                if n == 0 or green > 0.02:
                    out_mp4.unlink(missing_ok=True)
                    raise RuntimeError(
                        f"成品逐帧自检不合格（{n} 帧 / 绿帧 {green * 100:.2f}%）"
                    )
                log(
                    f"  完成 {out_mp4.stat().st_size} B（{desc}，15fps H.264"
                    f"{' + AAC' if has_audio else ''}，逐帧绿 {green * 100:.2f}%）"
                )
                if not args.no_index:
                    mark_clean(root, out_mp4, n, green, 0, has_audio)
                if args.keep_raw:
                    shutil.copyfile(raw_mkv, keep_mkv)
                good = True
            except ChannelUnavailable as err:
                err_msg = f"该时刻没有可用录像：{err}"
                log(f"  {err_msg}")
                pull_status.note(error_kind="placeholder", error=str(err)[:300])
            except _VmtNoRecording as gone:
                # 方案 B：result=5402「该时刻 SD 卡上没有可用回放」——确定性失败。
                err_msg = str(gone)
                fail_kind = "no_recording"
                log(f"  {err_msg}")
                pull_status.note(error_kind="no_recording", error=str(err_msg)[:300])
            except _VmtBusy as busy:
                err_msg = f"通道占用：{busy}"
                log(f"  {err_msg}")
                pull_status.note(error_kind="other", error=str(err_msg)[:300])
            except Exception as err:  # noqa: BLE001 - 单段失败不能中断整批
                err_msg = str(err)
                log(f"  {err_msg}")
                pull_status.note(error_kind="other", error=err_msg[:300])
        finally:
            shutil.rmtree(td, ignore_errors=True)

        now_ts = time.time()
        if good:
            failures.pop(key, None)
            dead.pop(key, None)
            ok += 1
            pull_status.mark_ok()
            pull_status.note(result="ok")
            try:
                atomic_write(fail_path, json.dumps(failures, ensure_ascii=False))
                atomic_write(dead_path, json.dumps(dead, ensure_ascii=False, indent=1))
            except OSError as err:
                log(f"  状态文件写入跳过：{err}")
            if idx < len(segs):
                log(f"  成功冷却 {args.cooldown}s 后再补下一段")
                time.sleep(args.cooldown)
            continue

        # ---- 失败：累计次数 +1；达到该段的上限就记日志放弃，否则等下一个 10 分钟 tick 再试 ----
        # 方案 B：5402「该时刻没有可用回放」是确定性失败，上限只有 NO_RECORDING_ATTEMPTS（2）。
        # 本次失败是否为快失败由 fail_kind 决定；同一段之前若已是 no_recording，上限沿用 2。
        if fail_kind == "no_recording" or (
                isinstance(rec, dict) and rec.get("kind") == "no_recording"):
            rec_kind = "no_recording"
            limit = min(max_attempts, NO_RECORDING_ATTEMPTS)
        else:
            rec_kind = ""
            limit = max_attempts
        try:
            out_mp4.unlink(missing_ok=True)
        except OSError:
            pass
        count += 1
        failures[key] = {"ts": now_ts, "count": count, "error": err_msg[:200]}
        if rec_kind:
            failures[key]["kind"] = rec_kind
        failed += 1
        try:
            atomic_write(fail_path, json.dumps(failures, ensure_ascii=False))
        except OSError as err:
            log(f"  失败记录写入跳过：{err}")
        if count >= limit:
            if rec_kind:
                reason = (f"该时刻 SD 卡无可用回放（5402，确定性失败），累计尝试 {count} 次"
                          f"（上限 {limit} 次），放弃该段不再拉取；最后错误：{err_msg[:120]}")
                _giveup_log(f"放弃 {key}：该时刻无可用回放（5402）已试 {count} 次"
                            f"（上限 {limit} 次），不再拉取（最后错误：{err_msg[:160]}）")
            else:
                reason = f"累计失败 {count} 次全部失败，放弃该段不再拉取；最后错误：{err_msg[:120]}"
                _giveup_log(f"放弃 {key}：累计失败 {count} 次全部失败，不再拉取（最后错误：{err_msg[:160]}）")
            dead[key] = {"attempts": count, "failed_at": now_ts, "reason": reason}
            try:
                atomic_write(dead_path, json.dumps(dead, ensure_ascii=False, indent=1))
            except OSError as err:
                log(f"  放弃清单写入跳过：{err}")
        else:
            if rec_kind:
                log(f"  第 {count} 次失败（5402 无回放只给 {limit} 次机会），"
                    f"{retry_wait}s 后再拉取该段")
            else:
                log(f"  第 {count} 次失败（共 {limit} 次），{retry_wait}s 后再拉取该段")
        _save_state()
        # 本轮不再继续下一段：一次只打一次取流，失败后留给下一次 tick（>=retry_wait 后）
        break

    log(f"汇总：成功 {ok} / 跳过 {skipped} / 失败 {failed}，输出目录 {root}")
    pull_status.note(failed=failed, skipped=skipped)
    if failed:
        pull_status.note(result="fail")
    # 7 = 本轮既有产出又有失败（包装器据此不再笼统写「SD 未产出」）
    if failed and ok:
        return 7
    return 0 if failed == 0 else 1


def main() -> int:
    """入口：带上拉流状态上报（每轮结束把结果写进 /config/logs/ezviz_pull_sd.json）。"""
    pull_status.begin("sd")
    rc = 1
    try:
        rc = _main()
        return rc
    except SystemExit as err:
        pull_status.note(result="env", error_kind="env", error=str(err)[:300])
        raise
    finally:
        pull_status.finish(rc)


if __name__ == "__main__":
    sys.exit(main())
