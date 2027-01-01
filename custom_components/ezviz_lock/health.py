"""门锁健康度 + 成员凭证监控。

这一层刻意与 coordinator 的「开门记录」主链路解耦：
- 任何一次探测失败都只记录到 ``last_error``，**绝不**抛给 coordinator，
  否则一次电量接口抖动就会让整台锁的实体变成 unavailable。
- 电量 / 充电状态每 10 分钟一次，成员名单每 30 分钟一次，
  都基于 ``time.monotonic()`` 节流，不受轮询间隔（默认 20 秒）影响。

接口依据（萤石开放平台，均已实测返回 200）：
- 电量  ``GET /api/v3/keyValue/{sn}/{ch}/op?accessToken=..&key=multiPower``
        返回 ``multiPower`` 字符串，内含 Type 0=主电源 / 1=蓄电池 的 Remaining 百分比
- 成员  ``POST /api/lapp/keylock/user/list``
        返回每个成员的人脸 / 掌静脉 / 指纹 / 密码 / 门卡数量，可用于变更比对
- 在线与信号  ``POST /api/lapp/device/status/get`` 的 ``signal``（0-100 百分比，
  个人版不受 10026 限制）/ ``battryStatus``；``POST /api/lapp/device/info``
  的 ``status`` / ``signal`` / ``ssid`` / ``localAddress`` 作为补充
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import EzvizApiClient, EzvizApiError
from .const import (
    BATTERY_POLL_INTERVAL_S,
    CREDENTIAL_LABELS,
    DEVICE_POLL_INTERVAL_S,
    EVENT_MEMBERS_CHANGED,
    MEMBERS_POLL_INTERVAL_S,
    NOTIFY_ENABLE,
    NOTIFY_MOBILE_PREFIX,
    POWER_STATUS_NAMES,
    PULL_STATUS_DIR,
    PULL_STATUS_POLL_S,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .pull_health import LANE_LABELS, PullHealth, evaluate

_LOGGER = logging.getLogger(__name__)

MAX_CHANGE_HISTORY = 50


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _signal_pct(raw: Any) -> int | None:
    """device/info 的 signal 形如 "68%"，个别固件直接给数字。"""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return max(0, min(100, int(raw)))
    text = str(raw).strip().rstrip("%")
    try:
        return max(0, min(100, int(float(text))))
    except ValueError:
        return None


@dataclass
class MemberInfo:
    """门锁上的一个成员（含各类凭证数量）。"""

    index: str
    name: str
    remark: str = ""
    face: int = 0
    palm: int = 0
    finger: int = 0
    password: int = 0
    card: int = 0
    double_auth: int = 0
    expired_enable: int = 0
    lock_type: int = 0
    begin_time: int = -1
    end_time: int = -1

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> MemberInfo:
        return cls(
            index=str(raw.get("lockUserIndex") or ""),
            name=str(raw.get("lockUserName") or raw.get("lockRemarkName") or "未命名"),
            remark=str(raw.get("lockRemarkName") or ""),
            face=_as_int(raw.get("faceCount")),
            palm=_as_int(raw.get("volarVeinCount")),
            finger=_as_int(raw.get("fingerCount")),
            password=_as_int(raw.get("pwdCount")),
            card=_as_int(raw.get("cardCount")),
            double_auth=_as_int(raw.get("doubleAuthStatus")),
            expired_enable=_as_int(raw.get("expiredEnable")),
            lock_type=_as_int(raw.get("lockType")),
            begin_time=_as_int(raw.get("beginTime"), -1),
            end_time=_as_int(raw.get("endTime"), -1),
        )

    @property
    def credential_total(self) -> int:
        return self.face + self.palm + self.finger + self.password + self.card

    def credential_summary(self) -> str:
        parts = [
            f"{label}{getattr(self, attr)}"
            for attr, label in CREDENTIAL_LABELS
            if getattr(self, attr)
        ]
        return "、".join(parts) or "无凭证"

    def diff(self, other: MemberInfo) -> list[str]:
        """self 是旧值，other 是新值；返回人类可读的差异项。"""
        out: list[str] = []
        if self.name != other.name:
            out.append(f"名称 {self.name}→{other.name}")
        for attr, label in CREDENTIAL_LABELS:
            old, new = getattr(self, attr), getattr(other, attr)
            if old != new:
                out.append(f"{label} {old}→{new}")
        if self.double_auth != other.double_auth:
            out.append(f"双重认证 {'开' if self.double_auth else '关'}→{'开' if other.double_auth else '关'}")
        if self.expired_enable != other.expired_enable:
            out.append(f"有效期限制 {'开' if self.expired_enable else '关'}→{'开' if other.expired_enable else '关'}")
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "name": self.name,
            "remark": self.remark,
            "face": self.face,
            "palm": self.palm,
            "finger": self.finger,
            "password": self.password,
            "card": self.card,
            "double_auth": self.double_auth,
            "expired_enable": self.expired_enable,
            "lock_type": self.lock_type,
            "begin_time": self.begin_time,
            "end_time": self.end_time,
            "credential_total": self.credential_total,
            "credential_summary": self.credential_summary(),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> MemberInfo:
        return cls(
            index=str(raw.get("index") or ""),
            name=str(raw.get("name") or "未命名"),
            remark=str(raw.get("remark") or ""),
            face=_as_int(raw.get("face")),
            palm=_as_int(raw.get("palm")),
            finger=_as_int(raw.get("finger")),
            password=_as_int(raw.get("password")),
            card=_as_int(raw.get("card")),
            double_auth=_as_int(raw.get("double_auth")),
            expired_enable=_as_int(raw.get("expired_enable")),
            lock_type=_as_int(raw.get("lock_type")),
            begin_time=_as_int(raw.get("begin_time"), -1),
            end_time=_as_int(raw.get("end_time"), -1),
        )


@dataclass
class LockHealth:
    """一次健康度探测的结果。"""

    online: bool = True
    signal_pct: int | None = None
    net_type: str | None = None
    ssid: str | None = None
    local_address: str | None = None
    battery_pct: int | None = None
    spare_battery_pct: int | None = None
    battery_items: list[dict[str, Any]] = field(default_factory=list)
    power_status: int | None = None
    power_status_name: str | None = None
    members: list[MemberInfo] = field(default_factory=list)
    member_changes: list[dict[str, Any]] = field(default_factory=list)
    last_member_change: dict[str, Any] | None = None
    last_update: str | None = None
    last_error: str | None = None
    # 云端回放/取流健康（来自拉流脚本的状态快照，见 pull_health.py）
    pull: PullHealth = field(default_factory=PullHealth)


class HealthMonitor:
    """电量 / 信号 / 在线 / 成员凭证 的采集与变更比对。"""

    def __init__(self, hass: HomeAssistant, client: EzvizApiClient) -> None:
        self.hass = hass
        self._client = client
        self.serial = client.device_serial
        self.data = LockHealth()
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY}.{self.serial}.health"
        )
        self._loaded = False
        self._has_baseline = False
        self._baseline_saved = False
        self._last_battery = 0.0
        self._last_members = 0.0
        # v1.8.0：device/info 从每轮降到 10 分钟一次（省约 4260 次/天）
        self._last_device = 0.0
        # v1.9.8：拉流脚本状态快照（云端回放/取流健康）
        self._pull_dir = Path(getattr(hass.config, "config_dir", "/config")) / PULL_STATUS_DIR
        self._last_pull = 0.0
        # 通知状态机的「上一次已通知状态」，避免每轮重复推送；启动首轮只建持久通知不发手机推送
        self._notify_prev: dict[str, str] = {}

    # ---------------------------------------------------------------- 持久化
    async def async_load(self) -> None:
        raw = await self._store.async_load() or {}
        members = raw.get("members") or []
        self.data.members = [MemberInfo.from_dict(m) for m in members if isinstance(m, dict)]
        self.data.member_changes = list(raw.get("changes") or [])[:MAX_CHANGE_HISTORY]
        self.data.last_member_change = raw.get("last_change")
        # 门锁的本地 IP：device/info 在套餐到期后拿不到（10026），
        # 不恢复的话局域网被动探活会因为 target_ip 为空把 ARP 帧全丢掉。
        self.data.local_address = raw.get("local_address") or None
        # 只有存过名单才允许比对，否则首次启动会把「全部成员」误报成新增
        self._has_baseline = bool(members)
        self._baseline_saved = bool(members)
        self._loaded = True

    async def _async_save(self) -> None:
        await self._store.async_save(
            {
                "members": [m.to_dict() for m in self.data.members],
                "changes": self.data.member_changes[:MAX_CHANGE_HISTORY],
                "last_change": self.data.last_member_change,
                "local_address": self.data.local_address,
                "saved_at": dt_util.now().isoformat(timespec="seconds"),
            }
        )

    # ---------------------------------------------------------------- 主入口
    async def async_tick(self) -> None:
        """由 coordinator 每轮调用；内部按各自节流周期决定是否真正请求。"""
        if not self._loaded:
            await self.async_load()

        now = time.monotonic()
        # 首次必查；之后每 10 分钟查一次（电池门锁状态变化慢，无需每 20s 打）
        if now - self._last_device >= DEVICE_POLL_INTERVAL_S:
            self._last_device = now
            await self._async_refresh_device()

        if now - self._last_pull >= PULL_STATUS_POLL_S:
            self._last_pull = now
            await self._async_refresh_pull()

        if now - self._last_battery >= BATTERY_POLL_INTERVAL_S:
            self._last_battery = now
            await self._async_refresh_power()

        if now - self._last_members >= MEMBERS_POLL_INTERVAL_S:
            self._last_members = now
            await self._async_refresh_members()

        self.data.last_update = dt_util.now().isoformat(timespec="seconds")

    # ---------------------------------------------------------------- 设备信息
    async def _async_refresh_device(self) -> None:
        """信号强度主源为 status/get，device/info 降级为 SSID / 本地 IP 补充。

        个人版 AppKey 下 device/info 返回 10026（设备数量超出个人版限制），
        而 /api/lapp/device/status/get 实测可用并返回 signal=88、battryStatus=62。
        两者分别 try，任何一路失败都不影响另一路，也不武断判「门锁离线」。
        """
        status: dict[str, Any] | None = None
        try:
            status = await self._client.async_get_device_status()
        except (EzvizApiError, TimeoutError) as err:
            _LOGGER.debug("健康度：设备状态获取失败 %s", err)
        except Exception as err:  # noqa: BLE001 - 探测层绝不外抛
            _LOGGER.debug("健康度：设备状态异常 %s", err)

        info: dict[str, Any] | None = None
        try:
            info = await self._client.async_get_device_info()
        except (EzvizApiError, TimeoutError) as err:
            _LOGGER.debug("健康度：设备信息获取失败 %s", err)
        except Exception as err:  # noqa: BLE001 - 探测层绝不外抛
            _LOGGER.debug("健康度：设备信息异常 %s", err)

        if status is not None:
            self.data.last_error = None
            self.data.online = True
            self.data.signal_pct = _signal_pct(status.get("signal"))
            # battryStatus 仅作电量兜底：multiPower 主源有效时不覆盖
            battry = _signal_pct(status.get("battryStatus"))
            if battry is not None and self.data.battery_pct is None:
                self.data.battery_pct = battry
        elif info is not None:
            # status/get 不可用时退回 device/info（老账号/企业版仍可拿到 signal）
            self.data.last_error = None
            self.data.online = str(info.get("status")) == "1"
            self.data.signal_pct = _signal_pct(info.get("signal"))
        else:
            # 两路都失败时保持上一次的 online / signal_pct，只记错误供排查
            self.data.last_error = "设备状态与设备信息均获取失败"

        if info is not None:
            self.data.net_type = info.get("netType")
            self.data.ssid = info.get("ssid")
            old_addr = self.data.local_address
            new_addr = info.get("localAddress")
            if new_addr:
                self.data.local_address = new_addr
            if self.data.local_address != old_addr:
                # 记住本地 IP：后续 device/info 失联时局域网被动探活仍能用它
                await self._async_save()
        await self._async_handle_online_notify()

    # ---------------------------------------------------------------- 本地 SD 取流健康
    async def _async_refresh_pull(self) -> None:
        """读 SD 拉流脚本的状态快照，评估「本地 SD 取流」是否正常，并在变化时通知。"""
        try:
            health = await self.hass.async_add_executor_job(evaluate, self._pull_dir)
        except Exception as err:  # noqa: BLE001 - 状态读取失败绝不能影响主链路
            _LOGGER.debug("健康度：读取拉流状态失败 %s", err)
            return
        self.data.pull = health
        await self._async_handle_pull_notify(health)

    async def _async_handle_online_notify(self) -> None:
        """云断 / 已恢复：HA 持久通知 + 手机推送（状态翻转才推，避免刷屏）。"""
        current = "on" if self.data.online else "off"
        prev = self._notify_prev.get("online")
        self._notify_prev["online"] = current
        if current == "off":
            signal = f"{self.data.signal_pct}%" if self.data.signal_pct is not None else "未知"
            msg = (
                f"门锁与萤石云的心跳断了（device/info status=0，每 10 分钟查一次）。"
                f"断前信号 {signal}，SSID {self.data.ssid or '未知'}。"
                "离线期间开门记录 / 抓拍 / 录像都不会上报，恢复后会自动补拉。"
            )
            await self._async_persistent("ezviz_lock_cloud_down", "门锁云断", msg)
            if prev == "on":
                await self._async_push("门锁云断", msg)
            return
        if prev == "off":
            await self._async_persistent("ezviz_lock_cloud_down", None, None)
            await self._async_push("门锁云已恢复", "门锁重新连上云端，离线期间的开门记录 / 录像会自动补拉。")
        elif prev is None:
            # 启动时链路本来就通：清掉上次遗留的持久通知（如果还在）
            await self._async_persistent("ezviz_lock_cloud_down", None, None)

    async def _async_handle_pull_notify(self, pull: PullHealth) -> None:
        """本地 SD 录像取流异常 / 已恢复。unknown 不做状态转换，避免误报恢复。"""
        if pull.state == "unknown":
            return
        current = "warn" if pull.state == "warn" else "ok"
        prev = self._notify_prev.get("pull")
        self._notify_prev["pull"] = current
        if current == "warn":
            msg = self._pull_warn_text(pull)
            await self._async_persistent("ezviz_lock_video_down", "SD 录像取流异常", msg)
            if prev == "ok":
                await self._async_push("SD 录像取流异常", msg)
            return
        if prev == "warn":
            await self._async_persistent("ezviz_lock_video_down", None, None)
            await self._async_push("SD 录像取流已恢复", "本地 SD 录像取流已恢复，待补录像会由定时脚本自动补齐。")
        elif prev is None:
            await self._async_persistent("ezviz_lock_video_down", None, None)

    @staticmethod
    def _pull_warn_text(pull: PullHealth) -> str:
        bits: list[str] = []
        if pull.pending:
            oldest = ""
            if pull.oldest_ts:
                try:
                    oldest = "，最早一段在 " + dt_util.as_local(
                        dt_util.utc_from_timestamp(pull.oldest_ts)
                    ).strftime("%m-%d %H:%M")
                except Exception:  # noqa: BLE001
                    oldest = ""
            bits.append(f"待补 {pull.pending} 段录像{oldest}")
        if pull.consecutive_fail:
            bits.append(f"连续失败 {pull.consecutive_fail} 轮")
        if pull.last_error:
            lane = LANE_LABELS.get(pull.last_error_lane or "", pull.last_error_lane or "")
            bits.append(f"{lane}最近错误：{pull.last_error}")
        detail = "；".join(bits) if bits else "拉流通道异常"
        return (
            f"门锁本地 SD 录像取流异常：{detail}。"
            "录像仍在设备 SD 卡上，定时脚本会在下次低频轮次自动补录。"
        )

    async def _async_persistent(
        self, notification_id: str, title: str | None, message: str | None
    ) -> None:
        """创建 / 关闭 HA 持久通知（title=None 表示 dismiss）。"""
        try:
            if title is None:
                await self.hass.services.async_call(
                    "persistent_notification",
                    "dismiss",
                    {"notification_id": notification_id},
                    blocking=False,
                )
            else:
                await self.hass.services.async_call(
                    "persistent_notification",
                    "create",
                    {"notification_id": notification_id, "title": title, "message": message or ""},
                    blocking=False,
                )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("健康度：HA 通知 %s 失败 %s", notification_id, err)

    async def _async_push(self, title: str, message: str) -> None:
        """手机 App 推送：自动发现所有 notify.mobile_app_* 服务，逐个发（失败互不影响）。"""
        if not NOTIFY_ENABLE:
            return
        try:
            services = self.hass.services.async_services().get("notify", {}) or {}
            names = [n for n in services if str(n).startswith(NOTIFY_MOBILE_PREFIX)]
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("健康度：枚举推送服务失败 %s", err)
            return
        for name in names:
            try:
                await self.hass.services.async_call(
                    "notify", name, {"title": title, "message": message}, blocking=False
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("健康度：手机推送 %s 失败 %s", name, err)

    # ---------------------------------------------------------------- 电量
    async def _async_refresh_power(self) -> None:
        try:
            items = await self._client.async_get_multi_power()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("健康度：电量接口失败 %s", err)
            items = []

        if not items:
            # 退一步：至少把充电状态拿到
            try:
                status = await self._client.async_get_power_status()
            except Exception:  # noqa: BLE001
                return
            self._apply_power_status(status)
            return

        self.data.battery_items = items
        main = next((i for i in items if _as_int(i.get("Type"), -1) == 0), None)
        if main is not None:
            remain = _as_int(main.get("Remaining"), -1)
            # 255 是「无此电池 / 未知」的哨兵值，不能当 255% 显示
            self.data.battery_pct = remain if 0 <= remain <= 100 else None
            self._apply_power_status(main.get("Status"))
        spare = next((i for i in items if _as_int(i.get("Type"), -1) == 1), None)
        if spare is not None:
            remain = _as_int(spare.get("Remaining"), -1)
            self.data.spare_battery_pct = remain if 0 <= remain <= 100 else None

    def _apply_power_status(self, raw: Any) -> None:
        if raw is None:
            return
        code = _as_int(raw, -1)
        self.data.power_status = code
        self.data.power_status_name = POWER_STATUS_NAMES.get(str(code))

    # ---------------------------------------------------------------- 成员
    async def _async_refresh_members(self) -> None:
        try:
            users = await self._client.async_get_lock_users()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("健康度：成员名单接口失败 %s", err)
            return

        new_members = [MemberInfo.from_raw(u) for u in users if isinstance(u, dict)]
        if not new_members and not self.data.members:
            return

        changes = self._diff_members(self.data.members, new_members) if self._has_baseline else []
        self.data.members = new_members
        self._has_baseline = True

        if not changes:
            # 第一次拿到名单时落一次基线：否则重启后「基线」丢失，
            # 停机期间发生的成员变更就永远发现不了。
            if not self._baseline_saved:
                self._baseline_saved = True
                await self._async_save()
                _LOGGER.debug("已建立门锁成员基线（%d 人）", len(new_members))
            return

        stamp = dt_util.now().isoformat(timespec="seconds")
        for item in changes:
            item["time"] = stamp
        self.data.member_changes = (changes + self.data.member_changes)[:MAX_CHANGE_HISTORY]
        self.data.last_member_change = {**changes[0], "count": len(changes), "time": stamp}
        self._baseline_saved = True
        await self._async_save()
        _LOGGER.warning("门锁成员/凭证发生变更：%s", changes)
        self.hass.bus.async_fire(
            EVENT_MEMBERS_CHANGED,
            {"device_serial": self.serial, "time": stamp, "count": len(changes), "changes": changes},
        )

    @staticmethod
    def _diff_members(old: list[MemberInfo], new: list[MemberInfo]) -> list[dict[str, Any]]:
        old_map = {m.index: m for m in old}
        new_map = {m.index: m for m in new}
        out: list[dict[str, Any]] = []
        for index, cur in new_map.items():
            prev = old_map.get(index)
            if prev is None:
                out.append(
                    {
                        "kind": "added",
                        "index": index,
                        "name": cur.name,
                        "detail": f"新增成员「{cur.name}」（{cur.credential_summary()}）",
                    }
                )
                continue
            diffs = prev.diff(cur)
            if diffs:
                out.append(
                    {
                        "kind": "changed",
                        "index": index,
                        "name": cur.name,
                        "detail": f"成员「{cur.name}」凭证变更：{'；'.join(diffs)}",
                    }
                )
        for index, prev in old_map.items():
            if index not in new_map:
                out.append(
                    {
                        "kind": "removed",
                        "index": index,
                        "name": prev.name,
                        "detail": f"成员「{prev.name}」被删除（原有 {prev.credential_summary()}）",
                    }
                )
        return out
