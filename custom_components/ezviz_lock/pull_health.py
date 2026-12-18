"""云端回放 / 取流健康评估（纯逻辑，无 Home Assistant 依赖，便于本地单测）。

数据来源是拉流脚本每轮结束写下的状态快照：<config_dir>/logs/ezviz_pull_sd.json
与 ezviz_pull_cloud.json（见 scripts/ezviz_pull_status.py）。

为什么单独做这层：`/api/lapp/device/info` 的 ``status`` 只是「设备 ↔ 萤石云」的心跳，
2026-12-13 17:55 起设备全程在线，但回放通道只回 512x288 提示流，SD 录像一段都拉不下来。
「云通」和「云端视频可用」是两件事，后者要由真正去取流的脚本来证明。

判定口径（避免无录像可拉时误报）：
- ok       : 有新鲜状态文件，没有欠账，最近一轮没失败
- warn     : 有新鲜状态文件，且满足任一
             a) 欠账 pending > 0 且本轮 result 是 abort / fail / env（去取了但没取到）
             b) 欠账最早一段已超过 DEBT_GRACE_S 还没拉下来（连续被节流/排队卡住）
             c) 连续失败轮数 consecutive_fail >= FAIL_CONFIRM
- unknown  : 两个状态文件都缺失或超过 STALE_S 没更新（脚本没在跑，不能当「正常」）
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

LANES: tuple[str, ...] = ("sd", "cloud")
STATUS_FILES: dict[str, str] = {
    "sd": "ezviz_pull_sd.json",
    "cloud": "ezviz_pull_cloud.json",
}
LANE_LABELS: dict[str, str] = {"sd": "SD 回放", "cloud": "云存储"}

STALE_S = 3 * 3600          # 状态超过 3 小时未更新 → unknown（脚本每 30 分钟一轮）
DEBT_GRACE_S = 3600         # 欠账最早一段超过 1 小时还没补上 → warn
FAIL_CONFIRM = 2            # 连续失败 ≥ 2 轮 → warn


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _load_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


@dataclass
class PullHealth:
    """一次评估的结果（不可变快照，放进 LockHealth 供实体属性/面板/通知用）。"""

    state: str = "unknown"             # ok | warn | unknown
    pending: int = 0                   # 两条链路待补段数合计
    oldest_ts: int | None = None       # 待补段里最早一段的开始时间（epoch 秒）
    last_ok_ts: int | None = None      # 最近一次成功落盘（epoch 秒）
    last_run_ts: int | None = None     # 最近一次脚本运行（epoch 秒）
    last_result: str | None = None
    last_error: str | None = None
    last_error_kind: str | None = None
    last_error_lane: str | None = None
    consecutive_fail: int = 0
    lanes: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_attrs(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "pending": self.pending,
            "oldest_ts": self.oldest_ts,
            "last_ok_ts": self.last_ok_ts,
            "last_run_ts": self.last_run_ts,
            "last_result": self.last_result,
            "last_error": self.last_error,
            "last_error_kind": self.last_error_kind,
            "last_error_lane": self.last_error_lane,
            "consecutive_fail": self.consecutive_fail,
            "lanes": self.lanes,
        }


def evaluate(status_dir: str | Path, now: float | None = None) -> PullHealth:
    """读取两条链路的状态文件并给出结论。缺文件/坏 JSON 都当 unknown，不抛异常。"""
    now = time.time() if now is None else float(now)
    out = PullHealth()
    any_fresh = False
    warned = False
    fresh_rows: list[tuple[int, dict[str, Any]]] = []
    all_rows: list[tuple[int, dict[str, Any]]] = []

    for lane in LANES:
        path = Path(status_dir) / STATUS_FILES[lane]
        info: dict[str, Any] = {
            "lane": lane,
            "label": LANE_LABELS.get(lane, lane),
            "state": "missing",
        }
        data = _load_json(path)
        if not data:
            out.lanes[lane] = info
            continue

        written = data.get("written_ts")
        if not isinstance(written, (int, float)):
            try:
                written = path.stat().st_mtime
            except OSError:
                written = 0
        written = int(written)
        fresh = 0 <= (now - written) <= STALE_S

        pending = max(0, _int(data.get("pending")))
        oldest = data.get("pending_oldest_ts")
        oldest = int(oldest) if isinstance(oldest, (int, float)) else None
        last_ok = data.get("last_ok_ts")
        last_ok = int(last_ok) if isinstance(last_ok, (int, float)) else None
        result = str(data.get("result") or "")
        cf = max(0, _int(data.get("consecutive_fail")))

        reasons: list[str] = []
        if fresh:
            any_fresh = True
            if cf >= FAIL_CONFIRM:
                reasons.append(f"连续失败 {cf} 轮")
            if pending > 0 and result in ("abort", "fail", "env"):
                reasons.append("有欠账且本轮取流失败")
            if pending > 0 and oldest is not None and (now - oldest) > DEBT_GRACE_S:
                reasons.append("欠账超过 1 小时")
        lane_warn = fresh and bool(reasons)
        warned = warned or lane_warn

        info.update(
            {
                "state": "warn" if lane_warn else ("ok" if fresh else "stale"),
                "written_ts": written,
                "result": result or None,
                "pending": pending,
                "pending_oldest_ts": oldest,
                "debt_since_ts": data.get("debt_since_ts"),
                "ok": _int(data.get("ok")),
                "failed": _int(data.get("failed")),
                "skipped": _int(data.get("skipped")),
                "segs": data.get("segs"),
                "error": data.get("error"),
                "error_kind": data.get("error_kind"),
                "last_ok_ts": last_ok,
                "consecutive_fail": cf,
                "warn_reasons": reasons,
            }
        )
        out.lanes[lane] = info
        if written:
            out.last_run_ts = written if out.last_run_ts is None else max(out.last_run_ts, written)
        if last_ok is not None:
            out.last_ok_ts = last_ok if out.last_ok_ts is None else max(out.last_ok_ts, last_ok)
        if fresh:
            fresh_rows.append((written, info))
            out.pending += pending
            if pending > 0 and oldest is not None:
                out.oldest_ts = oldest if out.oldest_ts is None else min(out.oldest_ts, oldest)
            out.consecutive_fail = max(out.consecutive_fail, cf)
        all_rows.append((written, info))

    rows = fresh_rows or all_rows
    if rows:
        _, latest = max(rows, key=lambda item: item[0])
        out.last_result = latest.get("result")
        out.last_error_kind = latest.get("error_kind")
        out.last_error = latest.get("error")
        out.last_error_lane = latest.get("lane")
    if warned:
        # 告警时错误信息以「真正在告警的那条」为准，别被另一条正常链路的轮次盖住
        bad = [
            (info.get("written_ts", 0), info)
            for info in out.lanes.values()
            if info.get("state") == "warn" and info.get("error")
        ]
        if bad:
            _, worst = max(bad, key=lambda item: item[0])
            out.last_error = worst.get("error")
            out.last_error_kind = worst.get("error_kind")
            out.last_error_lane = worst.get("lane")

    # 主链路是 SD 回放：SD 的状态过期/缺失时不做「正常」结论（云存储只是兜底，
    # 云那份还在更新不能证明 SD 回放没问题），否则会自动掩盖 SD 脚本停摆。
    sd_state = (out.lanes.get("sd") or {}).get("state")
    if sd_state not in ("ok", "warn"):
        out.state = "unknown"
    else:
        out.state = "warn" if warned else "ok"
    return out
