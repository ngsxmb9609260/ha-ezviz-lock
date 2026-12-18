#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拉流状态上报（ezviz_sd_pull.py / ezviz_cloud_pull.py 共用）。

每轮定时拉流结束，把结果写成一份小 JSON 快照，供 ezviz_lock 集成读取并展示
「云端回放是否正常」。只写一个文件，任何失败都吞掉，绝不影响取流主流程。

文件位置：/config/logs/ezviz_pull_<lane>.json（可用 EZVIZ_PULL_STATUS_DIR 覆盖）。

字段（集成侧 pull_health.py 按此解析，改名请两边一起改）：
  lane                : "sd" / "cloud"
  written_ts          : 本轮写入的 epoch 秒
  rc                  : 进程退出码
  result              : ok | noop | abort | fail | throttled | busy | env
  segs                : 窗口内 SD/云 段总数
  pending             : 待补段数（有但没落盘的）
  pending_oldest_ts   : 待补段中最早一段的开始时间（epoch 秒），pending=0 时为 null
  debt_since_ts       : 本轮这波欠账第一次出现的时间，pending=0 时为 null
  ok / failed / skipped : 本轮成功 / 失败 / 跳过 段数
  error_kind          : placeholder（占位流/通道不可用）/ other / env / null
  error               : 最近一次错误文本（截断到 300 字）
  last_ok_ts          : 最近一次成功落盘的 epoch 秒（跨轮保留）
  consecutive_fail    : 连续失败轮数（ok/noop 清零；throttled/busy 不计）
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

_LANE: str = ""
_STATE: dict = {}
_ENABLED: bool = True


def _default_dir() -> Path:
    env = os.environ.get("EZVIZ_PULL_STATUS_DIR")
    if env:
        return Path(env)
    if Path("/config/logs").is_dir():
        return Path("/config/logs")
    # 非 HAOS（本机调试）：放脚本同目录，别去碰不存在的 /config
    return Path(__file__).resolve().parent


def status_path(lane: str | None = None) -> Path:
    return _default_dir() / f"ezviz_pull_{lane or _LANE}.json"


def begin(lane: str) -> None:
    """main() 开头调用：重置本轮记录。"""
    global _LANE, _STATE, _ENABLED
    _LANE = lane
    _STATE = {}
    _ENABLED = True


def disable() -> None:
    """--check / --dry-run 这类非正式轮次不覆盖状态文件。"""
    global _ENABLED
    _ENABLED = False


def note(**kw) -> None:
    _STATE.update(kw)


def mark_ok() -> None:
    """成功落盘一段。"""
    _STATE["ok_count"] = int(_STATE.get("ok_count") or 0) + 1
    _STATE["last_ok_ts"] = int(time.time())


def _load_old(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def finish(rc: int) -> None:
    """把本轮结果并入状态文件（原子替换）。"""
    if not _ENABLED or not _LANE:
        return
    try:
        path = status_path()
        prev = _load_old(path)
        now = int(time.time())
        result = _STATE.get("result")
        if not result:
            if rc == 0:
                result = "ok" if int(_STATE.get("ok_count") or 0) > 0 else "noop"
            elif rc == 2:
                result = "abort"
            elif rc == 3:
                result = "busy"
            elif rc == 4:
                result = "env"
            elif rc == 5:
                result = "throttled"
            else:
                result = "fail"
        pending = int(_STATE.get("pending", prev.get("pending", 0)) or 0)
        if pending > 0:
            debt_since = prev.get("debt_since_ts") or now
            oldest = _STATE.get("pending_oldest_ts", prev.get("pending_oldest_ts"))
        else:
            debt_since = None
            oldest = None
        if result in ("ok", "noop"):
            cf = 0
        elif result in ("abort", "fail", "env"):
            cf = int(prev.get("consecutive_fail") or 0) + 1
        else:  # throttled / busy：没真正取流，不算失败
            cf = int(prev.get("consecutive_fail") or 0)
        entry = {
            "lane": _LANE,
            "written_ts": now,
            "rc": int(rc),
            "result": result,
            "segs": _STATE.get("segs", prev.get("segs")),
            "pending": pending,
            "pending_oldest_ts": oldest,
            "debt_since_ts": debt_since,
            "ok": int(_STATE.get("ok_count", 0) or 0),
            "failed": int(_STATE.get("failed", 0) or 0),
            "skipped": int(_STATE.get("skipped", 0) or 0),
            "error_kind": _STATE.get("error_kind"),
            "error": (_STATE.get("error") or None),
            "last_ok_ts": _STATE.get("last_ok_ts") or prev.get("last_ok_ts"),
            "consecutive_fail": cf,
        }
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - 状态上报绝不能影响取流
        pass
