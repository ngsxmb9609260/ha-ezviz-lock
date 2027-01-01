# EZVIZ Lock · 萤石智能门锁 Home Assistant 集成

> 通过 HACS 安装。把萤石智能门锁的**开门记录、抓拍、徘徊告警**接进 Home Assistant，
> 并把**门锁本地 SD 卡录像**拉回 HAOS、清洗成浏览器可直接播放的
> H.264 mp4（v1.3.0 起双摄像头上下拼合、带 AAC 音轨）。
>
> **v2.0.3 起只走本地 SD 卡取流**：云端回放兜底（`ezviz_cloud_pull`）已彻底移除，
> 取流失败不再切云端；室内开门（`open_type=5`）没有门外画面，不再触发取流；
> 同一段失败隔 10 分钟重试、累计 5 次仍失败则写入放弃清单并记日志，之后不再拉。

本仓库由一套已在真机长期运行的集成原样打包而成，**不含任何 AppKey / AppSecret / 令牌 / 内网地址**。
凭据在配置流程里填写，保存在 HA 自己的 `.storage` 中。

---

## 目录

1. [它能做什么](#1-它能做什么)
2. [已实测 / 未验证](#2-已实测--未验证)
3. [前置条件](#3-前置条件)
4. [安装（HACS）](#4-安装hacs)
5. [前端面板](#5-前端面板)
6. [SD 卡录像补录链路](#6-sd-卡录像补录链路)
7. [服务一览](#7-服务一览)
8. [排障](#8-排障)
9. [升级 / 卸载 / 回滚](#9-升级--卸载--回滚)
10. [已知限制](#10-已知限制)

---

## 1. 它能做什么

两条彼此独立的能力，装了集成就有第一条，第二条需要额外做一次性配置（第 6 节）：

| 能力 | 内容 |
|---|---|
| **门锁接入** | 20 秒轮询萤石开放平台 → 开门记录（人员 / 开锁方式 / 人数 / 时间）、徘徊告警、抓拍图；输出 `sensor` / `event` / `image` 实体 |
| **视频拉取** | 查询门锁本地 SD 卡录像段 → 让设备把该段重放成 FLV 流 → 拆流清洗 → H.264 mp4 → 干净白名单 → 自动匹配到开门 / 徘徊记录 |

```
萤石开放平台 open.ys7.com
   ├─ /api/lapp/alarm/list                    告警（开门 / 徘徊）
   ├─ /api/lapp/video/by/time  recType=2     SD 卡录像段清单
   └─ /api/lapp/v2/live/address/get type=2  把某段 SD 录像推成 FLV 流
                    │
                    ▼
        ffmpeg -c copy  →  原始 HEVC 流
                    │
        Annex-B NAL 奇偶拆成 A / B 两路 → 逐帧绿占比统计 → 只留干净那一路
                    │
        libx264 15fps H.264 mp4 + 逐帧绿自检
                    │
        /media/tpcamera/door-lock/<日期>/<HHMMSS>_sd.mp4  +  clean_clips.json 白名单
                    │
        集成按开门时刻 ±30s / 徘徊 ±45s 认领 → 前端 <video> 播放
```

### 为什么必须「拆流去绿」

这不是 ffmpeg 参数或解码器的问题，也不是换个协议就能绕开：
回放流把**一路正常 HEVC** 与**一路不可解码 NAL** 严格交替塞进同一条流，
解码器把后者当成 `Duplicate POC` 丢包，未解码宏块输出为大片纯绿。

实测（同一段录像）：直接解码 60 帧里 59 帧绿、均值 87.0%；
按帧 NAL 奇偶拆开后 **A 路 76 帧 0% 绿 / B 路 76 帧 93.6% 绿**；
A 路重编码成品逐帧 0.00% 绿。软解 / 硬解 / `+genpts` / `ignore_err` / 关键帧重解全部无效。

`tools/ezviz_sd_pull.py` 与 `hevc_split.py` 就是这段清洗逻辑的实现。
`clean_clips.json` 只接受 `green_ratio <= 0.02` 且 `frames >= 15` 的成片，
集成还会复核文件 size + md5，前端再过滤一次——**绿片没有机会冒充开门录像**。

---

## 2. 已实测 / 未验证

> 先把边界说清，避免把「打包成功」当成「全新环境装过」。

**已实测**（原系统，HAOS `2026.10.4`，单台 Y3000FVX Plus）：

| 项目 | 结果 |
|---|---|
| 打包源码 | 从 HAOS `/config` 经 SSH + tar 拉回 19 个文件，逐个 md5 与远端一致 |
| 视频清洗 | 连续 14 段补录全部逐帧 **0.00% 绿**；成片 `h264 High 1504x1968`，浏览器可播 |
| 自动认领 | 集成按 SD 段起点与开门时刻偏差 1/2/2/3/5/12 秒正确挂载；±30s 窗口修掉了「晚 58 秒的错片」 |
| 调度 | `shell_command` 调用 0.01 秒返回，后台 78 秒拉完一段；定时轮到点触发、事件触发节流拦截均实测 |
| 冷却 | 短时间高频取流会触发回放 URL 404，脚本整批中止并降权重试，**不猛打设备** |
| 云回放（历史） | `recType=1` 索引 + `type=3` FLV 取流，成品 `h264 + aac`、逐帧 0% 绿；**v2.0.3 起该链路与云端兜底已移除**，仅保留历史实测记录 |
| 双路拼合 | 现网 **19 张 `_cloud.mp4` 全部 `720×1348`**（上摄在上 / 下摄在下）+ AAC、逐帧 0% 绿，19/19 独立复核 PASS；v1.3.1 把 89 个单路/绿屏片（约 254 MB）**真删**（不留 `.trash`），白名单只留双路，徘徊有录像的 11 条全部为双路 |
| SD 优先（v1.4.0） | `run_ezviz_pull.sh` 先跑 SD 直取、失败自动改走云端（**v2.0.3 已去掉兜底**）；**SD 侧也保留 AAC 音轨并出上下双路**（真实段实测 `720×1348` + AAC 16kHz mono、逐帧 0% 绿、227 帧解码零错误） |
| 仅本地取流（v2.0.3） | 去掉云端兜底后逐轮实测：无待补时 `rc=6` 直接退出、不唤醒门锁；室内开门/关门从锚点里排除（近 24h 8 个锚点全部命中、待补 0）；离线单测模拟 10 分钟 tick，验证失败段累计 5 次后进 `.pull_dead.json` 并写 `ezviz_pull_giveup.log`、之后不再取流 |
| 依赖 | 运行链路零依赖 Samba；SSH 只作维护通道 |

**未验证 / 必须知道**：

1. **本仓库没有在一台全新的 HA 上从零装过一遍。** 为避免打断现网，打包后只做了静态验证（语法、JSON/YAML、合规项、敏感信息扫描），没有真的用 HACS 装一次再跑一轮录像。
2. 其它 HA 版本、其它萤石门锁型号、**多台门锁并发**、长时间 `--watch` 稳定性，均未验证。
3. 浏览器端 `<video>` 首帧渲染、iframe 面板高度只在本机浏览器看过，未做跨浏览器验证。
4. 「开门瞬间」实时抓录链路（另起实验页那条）**不在本集成内**；SD 链路是**事后回放拉取**、
   按时间就近匹配（历史云回放链路是 `type=3` 云存储录像，同样事后取流，v2.0.3 已停用），都不保证正好拍到开门那一下
   （实测云段起点与开门时刻多在 0~2 秒内）。
5. B 路已确证是**下摄 1920×1080 帧**被塞进只带一套 1504×1968 SPS 的 HEVC 流，导致按错误画幅
   解码全绿；**不是加密、不是跨路预测**。修复用的一次 App 导出参数集只在同型号同固件上实测过，
   跨固件 / 跨型号 / 换分辨率档后需重新提取。

---

## 3. 前置条件

| 项 | 要求 |
|---|---|
| Home Assistant | **2024.11+**（开发 / 实测环境 HAOS `2026.10.4`） |
| HACS | 2.0+ |
| 萤石开放平台 | AppKey / AppSecret。**AppKey 需开通 `keylock/open/list` 开门记录接口白名单**，否则只有告警与抓拍图，拿不到「人员 / 开锁方式」；配置流程会探测并提示 |
| ffmpeg | 需具备 `libx264`、HEVC 解码、`hevc_mp4toannexb`。HAOS 主容器自带 8.1.2 已满足；太旧时把单文件静态版放到 `/config/bin/ffmpeg` 即可，不用改脚本、不用重启 HA |
| 存储 | `/media` 可写（HAOS 默认可写） |
| 门锁 | 已插 SD 卡、未开启设备加密（`isEncrypt=1` 时回放取流会报 `60090`） |

> **仓库可见性**：本仓库必须是 **Public**。HACS 官方 FAQ 明确：
> *"Private GitHub repositories can not be used with HACS at all. HACS can only get publicly available information."*
> 私有仓库没有 token 绕过办法。代码里没有任何密钥，公开不会泄露凭据。

---

## 4. 安装（HACS）

### 4.1 添加自定义仓库

1. HACS → **集成** → 右上角 `⋮` → **自定义存储库**
2. 仓库地址填 `https://github.com/ngsxmb9609260/ha-ezviz-lock`，类别选 **Integration**
3. 搜索 `EZVIZ Lock` → **下载** → **重启 Home Assistant**

> 也可以点这个 my-link 直接跳转（把链接里的仓库路径换成实际地址）：
> `https://my.home-assistant.io/redirect/hacs_repository/?owner=ngsxmb9609260&repository=ha-ezviz-lock&category=integration`

> 可选 CI：仓库随附 `examples/validate.yml.example`（HACS 官方校验工作流模板）。
> 需要时复制到 `.github/workflows/validate.yml` 即可启用；GitHub 要求推送 workflow 的
> 凭据具备 `workflow` 权限，所以默认不放入该目录，不影响安装。

### 4.2 配置集成

设置 → 设备与服务 → **添加集成** → 搜索 `EZVIZ Lock`，填写：

| 字段 | 说明 |
|---|---|
| AppKey / AppSecret | 萤石开放平台 → 控制台 → 应用管理 |
| 设备序列号 | 萤石 App → 设备设置 → 设备信息，或开放平台控制台设备列表 |
| 通道号 | 默认 `1` |
| 接口区域 | 默认中国 `https://open.ys7.com`，另有备用 / 欧洲 / 北美节点 |

配置流程会实际调用一次 `device/info` 校验；若开门记录接口没开白名单，会弹二次确认页说明后果，可先完成添加再去找萤石开通。

选项（集成 → 配置）里可改：轮询间隔（默认 20s）、事件聚合窗口、抓拍保留天数、通道号、事件即时抓拍开关、告警类型名称映射、用户别名（`用户1=爸爸` 这种）。

### 4.3 实体

装好后会生成（`<slug>` 由设备名生成）：

- `sensor.<slug>_opens_today` / `<slug>_loiter_alerts_today`——属性里带 `recent_events` / `today_events` / `loiter_events` / `sd_clips`
- `sensor.<slug>_last_open_time` / `last_opened_by` / `last_unlock_method` / `last_pass_through_headcount`
- `event.<slug>_door_open_event`——11 种 `event_type`，供自动化触发
- `image.<slug>_last_snapshot`
- `binary_sensor.<slug>_online`——**云端在线**：设备与萤石云的心跳状态，10 分钟查一次，
  慢但抗抖动，判断的是「能不能连到云」。
- `binary_sensor.<slug>_lock_on_lan`——**门锁在网**（v1.9.7）：局域网内**被动监听**门锁自己发出的
  ARP 探测帧（实测约 55 秒一帧），连续 3 个周期没见到才判「不在网」。不发任何报文、不唤醒设备，
  判断的是「还在不在 WiFi 上」。需要容器有 `NET_RAW`（HAOS 默认容器实测可用）；开不出原始套接字时
  实体变 `unavailable`，不会伪装成「不在网」。

> 两个传感器互为交叉验证：都 `off` 才是真出事；只有「在网」掉而「在线」还在，说明是局域网侧问题
> （AP 掉线、IP 冲突之类），而不是设备断网。

---

## 5. 前端面板

> **这一步必须手动做，是 HACS 的机制限制，不是安装失败。**
> HACS 只复制 `custom_components/` 一个目录，仓库根之外的 `www/` 不会被放到 `/config/www/`。
> 因此前端 JS 随包放在 `custom_components/ezviz_lock/www/`，需要复制一次（以后 HACS 升级不会覆盖 `/config/www/` 那份，升级后需重新复制）。

**第 1 步：放好卡片资源**

通过 Advanced SSH & Web Terminal 或文件管理器执行：

```bash
mkdir -p /config/www/ezviz_lock
cp /config/custom_components/ezviz_lock/www/door-lock-view.js /config/www/ezviz_lock/
```

设置 → 仪表盘 → 右上角 `⋮` → **资源** → 添加：

| 字段 | 值 |
|---|---|
| URL | `/local/ezviz_lock/door-lock-view.js` |
| 类型 | **JavaScript 模块** |

**第 2 步：建面板视图**

新建仪表盘视图（或用 YAML 模式），把 [`examples/lovelace_dashboard.yaml`](examples/lovelace_dashboard.yaml) 的内容粘进去。
它含 5 个视图：**总览 / 今日明细 / 抓拍 / 历史记录 / 设备信息**。

> ⚠️ 示例里的 entity_id 是占位符，必须全局替换成自己的：
> `y3000fvx_plus_yourserial` → 你的实体前缀，`your_ezviz_lock` → 你的设备实体名。
> 到「开发者工具 → 状态」搜 `opens_today` 就能查到实际 ID。

改完**浏览器 Ctrl+F5 强刷**。

---

## 6. SD 卡录像补录链路

> 不做也能用集成（开门记录 / 抓拍 / 徘徊都在），只是「视频」列没有录像。

### 6.1 三步配置

**① `configuration.yaml`**：把 [`examples/configuration.yaml`](examples/configuration.yaml) 的 `shell_command:` 块粘到末尾
（已有 `shell_command:` 顶层键就只合并子项，别写第二个）。核心是：

```yaml
shell_command:
  ezviz_sd_pull: >-
    /bin/sh /config/custom_components/ezviz_lock/tools/run_ezviz_pull.sh
    --bg --limit 3 --event-priority --min-interval 1800 --retry-wait 600 --max-attempts 5
```

- `--bg` 让脚本脱离会话后台跑——单段实测要 60~90 秒，而 `shell_command` 有内置 60 秒超时，
  前台跑会被 kill 留下半截文件。包装器用 `setsid`，HA 重启也不打断正在跑的转码。
- `--retry-wait 600`：失败段隔 600 秒（10 分钟）再试；`--max-attempts 5`：累计 5 次仍失败就放弃并写日志；
  `--min-interval 1800`：普通轮次最小取流间隔 30 分钟（到期重试不受它限制）；
  `--limit 3`：每轮最多 3 段（失败即 break，实际一轮通常只打一次取流）。
- **改完 `shell_command` 一定要重载**：`开发者工具 → YAML → 重新加载 shell_command`（或重启 HA）。
  HA 会缓存旧的 `shell_command` 参数，只改 `configuration.yaml` 不重载，定时轮仍会用旧参数启动。

**② `automations.yaml`**：把 [`examples/automation_sd_pull.yaml`](examples/automation_sd_pull.yaml) 粘进去（v2.0.3 起只有一条自动化：每 10 分钟 + 门外开门/徘徊触发），
把里面的 `event.y3000fvx_plus_yourserial_door_open_event` 和
`sensor.your_ezviz_lock_loiter_alerts_today` 换成自己的实体 ID。
（也可以直接在 UI 里导入这段 YAML。）

**③ 检查配置 → 重启 HA**，然后开发者工具 → 动作 → `shell_command.ezviz_sd_pull_check` 做一次自检。

### 6.2 凭据怎么给脚本（不用写进 YAML）

脚本默认读 `/config/.storage/core.config_entries`——那正是本集成 ConfigFlow 写入 AppKey/AppSecret 的地方，
所以**配置完集成，脚本就能用，YAML 里不出现任何密钥**。

如需覆盖，脚本支持环境变量：`EZVIZ_APP_KEY` / `EZVIZ_APP_SECRET` / `EZVIZ_SERIAL` /
`EZVIZ_REGION_HOST` / `EZVIZ_CONFIG_ENTRIES` / `EZVIZ_DEST` / `EZVIZ_STATE_GLOB` /
`FFMPEG_BIN` / `EZVIZ_WORK_DIR`。优先用 `core.config_entries`，避免密钥落到 YAML 里。

### 6.3 为什么要低频

回放通道对短时高频取流很敏感：一次性连拉 13 段会全部拿到 0 字节，
FLV 回放 URL 变 HTTP 404，冷却约 15~20 分钟（确切成因未验证）。
一晚约 12~14 段是实测上限。因此链路自带**四道闸**：

| 闸 | 值 | 作用 |
|---|---|---|
| 定时轮 | 每 10 分钟 tick | 有到期重试段或新段就去补，无待补直接 `rc=6` 退出（不唤醒门锁） |
| 事件触发延迟 | 180 秒 | 等设备把这段写进 SD 并同步回放索引 |
| 最小取流间隔 | 1800 秒（30 分钟） | 挡住密集开门打爆通道；**到期重试不受此限** |
| 失败重试等待 | 600 秒（10 分钟） | 同一段两次尝试之间至少隔 10 分钟（**留 90 秒余量**，慢失败也不会被顺延到 20 分钟后） |
| 成功段间冷却 | 180 秒 | 一段拉完等 3 分钟再拉下一段 |
| 累计失败上限 | 5 次 | 满 5 次写 `.pull_dead.json` + `/config/logs/ezviz_pull_giveup.log`，此后不再拉 |
| 活动合并 | 20 秒 | 相邻锚点（人脸开门 + 紧随的徘徊告警）合并成一次活动，只取一次流 |
| 成片去重 | ±45 秒 | 同一次活动若已有成品（`_sd.mp4` / 历史 `_cloud.mp4`），跳过不再取流 |
| 状态保留 | 7 天 | `.pull_failures.json` / `.pull_dead.json` 超过 7 天的旧键自动清理 |
| **SD 段预筛（v2.0.5）** | 取流前先查段清单 | App 通道 `/v3/streaming/records` **只读**查询当天 SD 段清单（不唤醒门锁），窗口与任何段都不重叠 → 判「该时刻没录像」→ 直接记入放弃清单、**不取流**；查询失败当天 fail-open 回退直接取流；距事件不足 600s（`--prefilter-grace`）的段不预筛，避免段清单还没封口被误杀 |
| **5402 快失败（v2.0.6）** | `result=5402` 只给 2 次 | `5402`（该时刻 SD 卡没有可用回放）是确定性失败：首轮 + 重试 1 次仍 5402 就直接记入放弃清单，不再走默认的 5 次（每次都要唤醒门锁）；`5405`（通道暂满）与网络错误仍走 5 次 |
| 进程锁 | `fcntl.flock` 非阻塞 | 防并发叠加取流 |

**v2.0.3 新语义**（取代 v1.4.0 的 30 分钟兜底 / 600 秒节流）：

- 每轮每段**只尝试一次**，失败计数（`.pull_failures.json`，key 为 `<日期>/<HHMMSS>`）
  跨轮累计；上次失败距今不足 `retry_wait - 90` 秒的段处于冷却，本轮跳过。
- 排序：**新段优先**（最新门外开门先出片）；到期重试段只在 `--limit` 还有空位时补 1 个名额（防旧段一直挤新事件）。失败的段本轮立即 `break`，一轮只打一次取流。
- 失败满 5 次不再尝试，也不再进事件锚点池；日志在 `ezviz_sd_pull.log` 里能看到
  `第 N 次失败（共 5 次），600s 后再拉取该段` / `放弃 ...`。
- 无待补时惰性退出（不建会话、不请求门锁回放地址），避免白白唤醒设备。
- **室内开门 `open_type=5`（`event_type: open_inside`）与关门 `open_type=9`（`open_close`）不取流**——
  门外摄像头没画面；自动化条件与脚本锚点过滤两头都做了。

### 6.4 验收

```bash
# 环境自检（凭据 / ffmpeg 能力 / 目标可写），rc=4 会打印人话原因
sudo python3 /config/custom_components/ezviz_lock/tools/ezviz_sd_pull.py --check

# 只列清单不取流
sudo python3 /config/custom_components/ezviz_lock/tools/ezviz_sd_pull.py --dry-run --hours 24 --event-priority

tail -f /config/logs/ezviz_sd_pull.log
```

看 `/media/tpcamera/door-lock/clean_clips.json`：只有 `green_ratio <= 0.02`、`frames >= 15`、
`usable_for_open=true` 且 size/md5 与真实文件一致的片才会被前端认领。
想换落盘目录，给 `shell_command` 加 `EZVIZ_DEST=/media/你想要的目录`。

退出码：`0` 全成功 / `1` 有段失败且本轮无产出 / `2` 没建起取流会话 /
`3` 已有实例在跑 / `4` 自检不过 / `5` 未到最小间隔被节流 / `6` 没有可补的段 /
`7` 本轮既有产出又有段失败
（v2.0.3 起 rc=1/2/5/6 都**只记日志**：`SD 未产出（rc=N），仅本地取流，不做云端兜底`；rc=7 记为
`SD 有产出但有段失败（rc=7）`，不再兜底）。

### 6.5 云端取流：v2.0.3 起已移除（仅存档）

v1.4.0 曾把**萤石云存储回放**（`type=3`，`ezviz_cloud_pull.py` / `run_ezviz_cloud_pull.sh`）作为
SD 取流失败时的兜底。**v2.0.3 起这条链路与兜底逻辑全部移除**：

- `configuration.yaml` 不再有 `ezviz_cloud_pull` / `ezviz_cloud_pull_check` 两个 `shell_command`；
- `automations.yaml` 里 `门锁云录像补录（慢兜底）` 那条自动化已删除；
- `run_ezviz_pull.sh` 不再在 rc=1/2/5/6 时切云端，只记一行
  `SD 未产出（rc=N），仅本地取流，不做云端兜底` 然后原样退出；
- `ezviz_sd_pull.py` 不再 `import ezviz_cloud_pull` 取参数集，下摄参数集已内置（见 §6.6）。

仓库 `tools/` 与 HAOS `/config/scripts/` 里的 `ezviz_cloud_pull.py` / `run_ezviz_cloud_pull.sh`
**暂时保留**（已被任何配置引用，不再参与取流；删掉也不影响功能），历史产出的
`<HHMMSS>_cloud.mp4` 仍可被集成认领播放。

历史数据供参考：

| 对比 | SD 回放 (`type=2`) | 云回放 (`type=3`，已停用) |
|---|---|---|
| 数据源 | 门锁本地 SD 卡，需设备在线配合 | 云端已存好的事件短片，不打扰设备 |
| 时间点 | 段起点与开门差 1~12 秒，需 ±30 秒窗口校对 | 事件触发即生成，实测多数只差 0~2 秒 |
| 音轨 | AAC 16 kHz mono（v1.4.0 起保留） | AAC 16 kHz mono |
| 产出 | `<HHMMSS>_sd.mp4` | `<HHMMSS>_cloud.mp4` |

### 6.6 双路拼合（`--dual-road`，v2.0.3 起为默认）

SD 回放把**上摄 1504×1968 竖屏**与**下摄 1920×1080 横屏**两路帧奇偶交织进同一条
HEVC 流，却只带一套 1504×1968 的 SPS —— 下摄帧按错误画幅解码必然全绿。这**不是加密、
不是跨路预测**，帧数据本身完好（详见项目知识库 §23）。

`ezviz_sd_pull.py` 内置了从 App 导出样本提取的 VPS/SPS/PPS（`B_ROAD_PARAMS_HEX`，按路号 32/33/34 存），
不再从云脚本 import。包装器 `run_ezviz_pull.sh` 默认 `SD_DUAL=1`，补录调用自动追加
`--dual-road --dual-width 720`，成品是**上摄在上 / 下摄在下**垂直拼合的
`720×1348 @15fps H.264 + AAC`（总宽可用 `--dual-width` 调整），两路逐帧 0% 绿。

```sh
# run_ezviz_pull.sh（tools/ 目录内）
SD_DUAL=1        # 1=双路（默认）；改成 0 即回退单路 A，便于排查
SD_DUAL_WIDTH=720
```

- 脚本层 `--dual-road` 默认关闭；只有包装器在补录时自动追加，`--check` 不注入。
- 双路任一步自检不过会自动回退单路 A，并在日志里写明原因。
- 参数集取自同型号设备的一次 App 导出，**固件升级 / 换分辨率档后需重新提取**。

### 6.7 v2.0.3：仅本地 SD 取流 + 5 次/10 分钟重试（当前默认）

v2.0.3 彻底去掉云端兜底，失败靠**本地重试**解决（详见 §6.3 的闸表）：

```
自动化（每 10 分钟 + 门外开门 + 徘徊，延迟 180s）
        |
        v
run_ezviz_pull.sh --bg --limit 3 --event-priority
                 --min-interval 1800 --retry-wait 600 --max-attempts 5
        |
        v
ezviz_sd_pull.py  --dual-road --dual-width 720
        |
        +-- 无待补段            -> rc=6，不建会话、不请求回放地址（不唤醒门锁）
        +-- 锚点合并（20s）/ 去重（±45s 已有片）-> 同一活动只取一次流
        +-- 方案 A 预筛（v2.0.5 默认开启）-> App 通道只读查当天 SD 段清单（不唤醒门锁）
        |     无段覆盖窗口且距事件 >600s -> 写入 .pull_dead.json，跳过不取流
        |     有段 / 距事件 ≤600s / 查询失败 -> 保留，照常取流
        +-- 本轮成功            -> 成功段写白名单，pop 掉它的失败计数
        +-- 本轮失败            -> 该段 count+1，写 .pull_state.json；立即 break
        |     count < 5        -> 日志「第 N 次失败（共 5 次），600s 后再拉取该段」
        |     count == 5       -> 写 .pull_dead.json + ezviz_pull_giveup.log，此后不再拉
        +-- 未到 min-interval  -> rc=5（到期重试不受此限制）
```

**rc 语义**（v2.0.3 起全部不兜底）：

| rc | 含义 |
|---|---|
| 0 | 有产出，或该事件已有片 |
| 1 | 有段本轮失败（且本轮无产出） |
| 2 | 没建起取流会话（凭据 / 凭据解析失败） |
| 3 | 另一个进程正在跑（进程锁被占） |
| 4 | 环境不可用（python / 目录） |
| 5 | 未到最小取流间隔被节流 |
| 6 | 本轮没有可补的段（`EXIT_NO_CLIP`） / 待补段均在冷却 |
| 7 | 本轮既有产出又有段失败（包装器记「SD 有产出但有段失败」，不再误报未产出） |

**声音**：早期脚本 `-map 0:v:0` + `-an` 把音轨主动丢了，所以 11-13 之前每张 `_sd.mp4` 都没声音。
实测 SD 回放流本身带 **AAC 16kHz mono**（flv / rtmp / hls 三种协议都能拉到），v1.4.0 起保留并重新 mux；
音轨比视频短时用 `-af apad -shortest` 补齐（只加 `-shortest` 会截掉视频尾部帧——实测 144 帧被截成 115 帧）。

**事件锚点**：只认门锁真实开门事件，且**排除室内开门与关门**——
`OUTSIDE_OPEN_TYPES = {0,1,2,3,4,6,7}`；`open_type=5`（`event_type: open_inside`，室内开门）
与 `open_type=9`（`event_type: open_close`）门外没有画面，不取流（自动化条件与脚本过滤两头都挡）。

**自动化时序**（v2.0.3 只剩一条自动化 `门锁录像补录（仅本地 SD 卡，10 分钟重试）`）：

- 触发：`time_pattern minutes: /10` + `event.<锁>_door_open_event`（排除 `open_inside` / `open_close`）
  + `sensor.<锁>_loiter_alerts_today` 计数增加；后两者先 `delay 180s` 再调 `shell_command.ezviz_sd_pull`。
- `mode: queued`、`max: 2`；`automation.reload` 即可生效，不用重启 HA。
- 定时轮每 10 分钟一次，是重试节奏的节拍器（间隔 600 秒 = 10 分钟）。

**一键开关**（改包装器顶部变量，不动 YAML）：

```sh
SD_DUAL=0    # SD 侧只出 A 路（排查用）
```

（`SD_FIRST` / `CLOUD_FALLBACK` / `SD_PULL_ENABLED` / `DUAL_ROAD` 等变量在 v2.0.3 已废弃。）

### 6.8 v2.0.5：SD 段预筛（方案 A，省电）

门锁电池最大的消耗不是取流本身，而是**为「根本没有录像的那一段」反复唤醒门锁**：
历史失败里 95% 是 `result=5402`（该时刻没有可用回放）。v2.0.5 在取流前加一道只读预筛：

```
取流前（只在有可取段、且距事件 >600s 时）
   -> App 账号通道 GET /v3/streaming/records?deviceSerial=..&startTime=YYYY-MM-DD 00:00:00...
        （只查云端段清单：不登录设备、不请求回放地址、不唤醒门锁）
   -> 解析 records[].begin / end（设备本地时间），窗口 [start,tail] 两端放宽 ±5s
        有任意段重叠   -> 保留，照常取流
        与所有段都不重叠 -> 写入 .pull_dead.json（reason=「SD 段预筛…」），本轮不取流
        该天查询失败     -> fail-open：当天全部保留，回退旧行为
        距事件 ≤600s     -> 不预筛（段清单可能还没封口），照常取流
```

- 真机核对（2026-12-31）：当天 4 个锚点全部命中段清单（`12:04:36` 在 `12:04:38` 段开始前 2s，靠 ±5s 容差命中）。
- 近 21 天回测：174 个合并活动里 172 个命中 SD 段，仅 2 个 loiter-only 无段（正是要跳过的）；dry-run 预览确认 12-22 17:04 那条被判「预计跳过」。
- 开关：`--no-prefilter` 关闭（回到旧行为）；`--prefilter-tol`（默认 5s）、`--prefilter-grace`（默认 600s）可调。
- `--dry-run` 也会做一次**只读**预筛预览并打日志，不取流、不改状态文件。
- 兼容性：若段清单接口失败/限流，自动回退为直接取流，不会因为预筛导致漏片。
- 为什么不用开放平台 `video/by/time`：个人版直接回 `10026 设备数量超出个人版限制`，所以预筛改走 App 账号通道。

### 6.9 v2.0.6：5402 快失败（方案 B，省电）

预筛（方案 A）只能挡掉「段清单里本来就没有」的情况；如果段清单显示有、设备回放却仍回
`result=5402`（该时刻没有可用回放），v2.0.5 之前会按默认 `--max-attempts 5` 再试 4 次，
每次都要唤醒一次门锁。但 5402 是**确定性失败**，同一时刻反复请求不会变好。

v2.0.6 把 `5402` 从「通道暂满」里拆出来单独处理：

```
pull_playback 收到 result
  ├─ 5402 -> 抛 VmtNoRecording（VmtBusy 子类，旧 except VmtBusy 仍能捕获）
  │          失败计数在 .pull_failures.json 里带 "kind": "no_recording"
  │          上限 = min(--max-attempts, 2)   ← 首轮 + 重试 1 次（防录像刚写入还没封口）
  │            第 1 次失败：日志「第 1 次失败（5402 无回放只给 2 次机会），600s 后再拉取该段」
  │            第 2 次仍 5402：写 .pull_dead.json（reason 含「5402，确定性失败，上限 2 次」）
  │                            + ezviz_pull_giveup.log「放弃 … 该时刻无可用回放（5402）已试 2 次」
  ├─ 5405 -> VmtBusy（通道暂满，等一会儿可能就好）→ 仍按 --max-attempts 5 次
  └─ 其它网络/解析错误 → 仍按 --max-attempts 5 次
```

- 生效范围：只有**本次失败是 5402**（或该段之前已记 `kind=no_recording`）的段才走 2 次上限；
  旧状态文件里没有 `kind` 的失败记录不会突然被快放弃（它们下一轮若仍是 5402 会打上 `kind`，
  按 2 次上限处理；若变成别的错误则继续按 5 次）。
- 混合情形：一段先 5402（count=1）下一轮变成网络超时，仍按 2 次上限放弃，不会回头给 5 次。
- 与方案 A 的关系：A 是取流前只读预筛（省下绝大多数无效唤醒），B 是取流后的第二道保险
  （清单有段但设备仍回 5402：清单未封口、通道占用、索引偏差等）。
- 实测依据：2026-12-31 历史失败 4673 次里 4450 次（95%）是 5402；预筛上线后残余的 5402
  最多从 5 次唤醒降到 2 次。
- 无新增命令行参数（上限是代码常量 `NO_RECORDING_ATTEMPTS = 2`）；想关闭快失败就改常量
  或回退 v2.0.5。
- 离线单测：`test_run7.py` 覆盖 5402 首次/第 2 次/放弃后不再取流、5405 仍 5 次、旧无 `kind`
  记录、5402→网络错误混合六种情形，全部 PASS；test_run3/4/5/6 回归通过。

### 6.10 v2.0.7：WiFi 信号强度恢复 + 启动期 IO 超时保护

**现象**：门锁 WiFi 信号强度传感器变 `unknown`；HA 重启时整个集成一度全部 `unavailable`。

两个独立原因：

1. `health.py` 的 `signal_pct` 唯一来源是 `POST /api/lapp/device/info → signal`，个人版 AppKey
   对该设备返回 `10026 设备数量超出个人版限制`，`data=null`，即使集成在线也拿不到信号值。
2. `coordinator.async_load_state()` 在 bootstrap 阶段同步遍历 `/media/tpcamera/door-lock` 下
   182 个图片/录像路径做 `Path.is_file()`；网络存储抖动时 stat 阻塞超过 HA Bootstrap stage 2
   的 240s 上限，集成 setup 被 `CancelledError` 取消，17 个实体全部停在恢复态。

修复：

```
health._async_refresh_device()（每 10 分钟）
  ├─ POST /api/lapp/device/status/get  ← 主源，个人版不受 10026 限制
  │     signal=88       → signal_pct（WiFi 信号强度 %）
  │     battryStatus=62 → 仅在 multiPower 无主电池值时兜底电量
  └─ POST /api/lapp/device/info        ← 降级为 ssid / netType / localAddress 补充
        10026 失败不再误判门锁离线，也不再写 last_error

coordinator.async_load_state()
  └─ 媒体迁移/URL 重签/回填放进 _async_restore_media_urls()，
     受 STARTUP_IO_TIMEOUT_S = 8s 的 asyncio.timeout 保护；
     超时仅告警并跳过本次重签，纯内存状态照常上线，后续轮询补齐。
```

- 实测（2027-01-01）：`status/get` 返回 `signal=88`、`battryStatus=62`（与集成电量 62% 一致），
  同账号 `device/info` 仍返回 10026。
- 相关改动：`api.py` 新增 `async_get_device_status()`；`sensor.py` 的 `source` 属性改为
  `/api/lapp/device/status/get → signal`；`const.py` 新增 `STARTUP_IO_TIMEOUT_S = 8`。
- 全部为只读设备状态查询，不涉及任何云视频取流；不新增命令行参数或配置项。

### 6.11 v2.0.8：彻底移除 device/info 常规定时调用

`device/info` 在个人版 AppKey 下恒回 `10026`，v2.0.7 仍每 10 分钟多打一次无效请求
（~144 次/天）。本版把它从运行期链路清掉：

| 文件 | 改动 |
|---|---|
| `health.py` | `_async_refresh_device()` 只调 `status/get`；失败时保持上次 `online` / `signal_pct` 并记 `last_error`；`ssid` / `localAddress` 保留历史持久化值（局域网被动探活照常工作） |
| `config_flow.py` | 添加/重新配置时改用 `status/get` 校验凭据与设备归属（实测错误码：`10030` 密钥不匹配 → `invalid_auth`，`20002` 设备不存在 / `20018` 不拥有 → `device_not_owned`）；设备名用 `DEVICE_MODEL + 序列号` |
| `const.py` | `CODE_DEVICE_NOT_OWNED` 补 `20002`；新增 `DEVICE_MODEL = "Y3000FVX Plus"`；版本 → `2.0.8` |
| `coordinator.py` | 设备显示名从 `ConfigEntry.title` 还原（如 `Y3000FVX Plus(BW4390687) (BW4390687)` → `Y3000FVX Plus(BW4390687)`），不再请求云端 |
| `binary_sensor.py` / `pull_health.py` / `www/door-lock-view.js` | 同步修正仍把在线心跳归于 `device/info` 的注释与文案 |

- `api.py` 保留 `async_get_device_info()` 作为通用封装，但运行期无任何调用点。
- 仍然**全部是只读状态查询，不唤醒门锁、不涉及云取流**；常规定时云请求从 288 次/天降回 144 次/天。

---

## 7. 服务一览

| 服务 | 作用 |
|---|---|
| `ezviz_lock.refresh` | 立即拉一次开门记录，不等轮询 |
| `ezviz_lock.download_clip` | 下载指定开门事件的录像，返回可播放地址 |
| `ezviz_lock.get_playback_url` | 返回指定事件的可播放地址（优先本地 mp4） |
| `ezviz_lock.refetch_loiter` | 把没拿到录像（含被判占位图）的徘徊事件重新排队 |
| `ezviz_lock.delete_loiter` | 删除一条徘徊记录 + 它的录像/抓拍图，留墓碑防云端回看复活 |

`download_clip` / `get_playback_url` / `refetch_loiter` / `delete_loiter` 支持 `supports_response`，
在开发者工具里调用会直接返回结果。多设备时用 `config_entry_id` 指定条目。

---

## 8. 排障

| 现象 | 原因 | 处置 |
|---|---|---|
| 集成里没有「人员 / 开锁方式」 | AppKey 没开 `keylock/open/list` 白名单 | 联系萤石开放平台开通；期间只有告警与抓拍 |
| 录像大片纯绿 | 走的是旧链路 / 未拆流 | 确认 `_sd.mp4` 来自 `ezviz_sd_pull.py`，且 `clean_clips.json` 里 `green_ratio` 为 0 |
| 视频列显示「—」 | 该时段 SD 段还没补到，或偏差超窗（开门 ±30s / 徘徊 ±45s） | 等定时任务补齐；**宁可显示抓拍图也不贴错片** |
| 回放 URL 404 / 0 字节 | 取流太密触发冷却 | 别手动连拉，等 15~20 分钟；脚本会写 `.pull_failures.json` 降权 |
| 拿到 512×288 提示图 | 段还没封口就取流 | 事件触发延迟 180s 就是为此；别调小 |
| `--check` 报 ffmpeg 能力不足 | 容器里 ffmpeg 太旧 | 单文件静态版放 `/config/bin/ffmpeg`，不用重启 HA |
| 面板空白 / 报未知卡片 | 资源没注册或没强刷 | 复查第 5 节两步，Ctrl+F5 |
| 实体 ID 对不上 | 设备名不同 | 开发者工具 → 状态里查实际 ID，替换示例占位符 |

日志：`设置 → 系统 → 日志` 搜 `ezviz_lock`；补录脚本日志在 `/config/logs/ezviz_sd_pull.log`（5MB 轮转）。

---

## 9. 升级 / 卸载 / 回滚

- **升级**：HACS 里点更新 → 重启 HA → **重新执行第 5 节第 1 步的 `cp`**（`/config/www/` 那份不在 HACS 管理范围）。
  HACS 只覆盖 `custom_components/`；若补录脚本是手动放到 `/config/scripts/` 的，**升级后要把
  `tools/` 里的新脚本与包装器重新复制过去**，否则新功能不生效。
- **升级到 v1.3.0**：包装器默认开启双路，只影响**之后新补**的云片；已有 `_cloud.mp4` 不会自动重刷
  （重刷方法见 §6.6）。想维持单路把包装器里 `DUAL_ROAD` 改成 `0`，不用改 YAML、不用重启 HA。
- **升级到 v1.3.1**：SD 包装器默认停用单路产出、改道云双路（见 §6.6）。若 `/config/scripts/`
  里是手动放的旧包装器，需把 `tools/run_ezviz_pull.sh` 重新复制过去，否则旧 SD 链路还会继续产
  单路片。想恢复单路把 `SD_PULL_ENABLED` 改成 `1`（v1.4.0 已换成 `SD_FIRST` / `CLOUD_FALLBACK`）。
- **升级到 v1.4.0**：`tools/` 里的 **三个文件都要**复制到 `/config/scripts/`
  （`run_ezviz_pull.sh`、`ezviz_sd_pull.py`、`ezviz_cloud_pull.py`）——SD 脚本会从同目录
  `import` 云脚本里的下摄参数集，少了它双路会自动降级成单路 A（画面正常、只是没有下半屏）。
  另外把 `automations.yaml` 里 `门锁云录像补录` 的延迟改成 600 秒，否则它会和 SD 链路抢同一事件。
  `automation.reload` 即可生效，不用重启 HA。
- **升级到 v2.0.3（仅本地 SD 取流，去云端兜底）**：
  - `tools/` 里只需复制 **两个文件** 到 `/config/scripts/`：`run_ezviz_pull.sh` 与 `ezviz_sd_pull.py`
    （v2.0.3 起 `ezviz_sd_pull.py` 已内置下摄参数集，不再 `import ezviz_cloud_pull`，少它也不会降级成单路）。
  - `configuration.yaml` 的 `shell_command` 改成
    `--bg --limit 3 --event-priority --min-interval 1800 --retry-wait 600 --max-attempts 5`，
    并删掉 `ezviz_cloud_pull` / `ezviz_cloud_pull_check` 两个子项；改完**必须重载 `shell_command` service**
    （不然 HA 仍按旧参数启动）。
  - `automations.yaml` 删掉 `门锁云录像补录（慢兜底）`（id `1794500000002`）；主自动化改成
    `门锁录像补录（仅本地 SD 卡，10 分钟重试）`：`time_pattern minutes: /10`，开门触发条件加
    `event_type not in ['open_inside','open_close']`。`automation.reload` 即可生效。
  - 已按此在 HAOS 实测：`check_config` valid、自动化列表只剩一条门锁补录、无待补时 `rc=6` 直接退出。
- **升级到 v2.0.3 之后的停用/回退**：停用自动化即可（见下方「停用补录」）；想回退到 v1.4.0 的云端兜底，
  需要同时恢复旧的 `run_ezviz_pull.sh`、`configuration.yaml`（含 `ezviz_cloud_pull`）与
  `automations.yaml`（含 `1794500000002`），仓库旧提交与 `Z:/论文学习/_backup_ezviz_20261231/` 有备份。
- **升级到 v1.5~v1.8（事件源增强 + 降调用量）**：
  - **v1.6.0**：`keylock/open/list` 云端断供时，用 `alarm/list` 的 `17011/10013` 告警兜底补开门；
    室内开门（`open_type=5`）进表但不配图/视频；开门与录像认领窗口 20 秒。
  - **v1.7.0**：新增**第三条数据源**——萤石 App 私有接口 `api.ys7.com/v3/unifiedmsg/list`。
    在开放平台开门记录断供时，用 App 消息里的 17011 开门告警补行。需在
    `/config/ezviz_lock_app.json` 放 App 账号、`password_md5`、`feature_code`（**不含明文密码**），
    首次要短信验证码做终端绑定；无此文件则本通道自动禁用，不影响原有功能。
  - **v1.8.0**：以 `unifiedmsg` 为今日开门实时主源；`keylock` 降到冷启动 1 次 + 每 10 分钟 1 次，
    `alarm/list` 与 `device/info` 也都降到 10 分钟。开放平台日调用量实测从约 14592 降到约 769
    （降 94.7%，进入试用版 1000 次/日额度内）。视频取流仍用开放平台 `live/address/get`（每事件个位数调用）。
    `sensor.<锁>_opens_today` 属性新增 `api_call_stats` 与 `app_msg_status.source`，可直接核对通道状态。
  - 这三个版本**不改 HACS 安装方式**，也不用重新复制 `tools/`。若没有 App 凭据文件，v1.8.0 会自动回退
    开放平台老接口，功能不丢，只是调用量回到降频后的水平（约 576 次/天）。
- **升级到 v1.9（去重 + 配图策略 + 启动加速）**：
  - **v1.9.0**：修复「同一次开门/徘徊显示两条」——开门主键按秒归一化，徘徊按同类型+同时间合并；
    历史数据加载时自动去重。
  - **v1.9.1**：配图改为 **capture 保底 + 云封面兜底**：发现新开门仍立即 `device/capture` 抓拍；
    抓拍失败或同批事件本就无图时，才用云录像 `coverPic` 补图（走 alicloud HTTP，不消耗开放平台配额）。
    传感器属性新增 `cover_stats`。
  - **v1.9.2**：修复冷启动慢（实测 30 段录像全量 MD5 校验耗时 58.6s，触发 HA
    `Waiting for integrations to complete setup`）。已验证的录像索引指纹写入状态文件，冷启动只做 `stat`
    比对，指纹不符时再由启动后的后台任务做全量复核；复核范围限定最近 30 段。
    重载集成实测从 61s 降到 9s，冷启动不再出现该警告。
  - **1.9.2 的回归修正（版本号不递增，仍为 1.9.2）**：首版快路径采取「任一指纹不符即整份判失效」，
    而拉流脚本每新增一段录像都会改写 `clean_clips.json` —— 于是每次新增都把白名单清空，
    前端表现为「录像文件在、却什么都打不开」。现已改为**逐条筛**：指纹一致的片段照常上线，
    新增/变动的片段等后台复核补；复核定时器回调补 `@callback`（否则协程被丢弃、
    日志出现 `was never awaited`）；复核结束后重新认领一次 `clip_url`。
    实测 `sd_clips` 由 0 恢复到 30，开门/徘徊的录像与图片 URL 均返回 HTTP 200。
  - 同版本号内另行并入：App 消息通道入池的开门事件也会后台下载自己的告警原图
    （原先该路径只建行不配图，还先把 uid 写入去重集合，导致整批事件无图）。
    下载走纯 HTTP，不触发设备抓拍，失败只记一次不再重试。
  - **同版本号内并入的又一修复（白名单运行期不刷新）**：旧代码在入口处判断
    「本进程是否已加载过白名单」，一旦加载过就直接返回内存列表，**再也不看**
    `clean_clips.json`。而拉流脚本每补一段就会改写索引，于是运行期新增的录像
    永远进不了匹配池 —— 磁盘上明明有文件，页面上就是匹配不上。
    实测一天：索引 148 条（当天 11 段），集成内存却停在早上那次加载的 30 段（当天仅 2 段）。
    现在改为比对索引指纹（mtime + size），一变就重扫；快路径暂时算不出可信结果时
    **保留上次白名单**等复核，不再清空；复核变化判断由「条数」改为「文件集合」
    （新增一段同时挤掉最旧一段时条数不变，旧写法会漏判）。
    修后实测：当天录像 2 段 → 11 段，门外开门 3/3 有录像、3/3 有图，徘徊 6/7 就绪。
  - 若状态文件已有旧缓存，首次启动会自动补做一次全量复核；之后无需重复。
- **升级到 v1.9.7（新增「门锁在网」局域网被动探活）**：
  - 新实体 `binary_sensor.<slug>_lock_on_lan`。判据是**只听不发**：门锁休眠时仍会每约 55 秒主动发一次
    ARP 探测帧（`who-has 自己 tell 自己`，2026-11-23 实测：连续 11 个采样点间隔全为 55.0 秒），
    集成用 `AF_PACKET + SOCK_RAW + ETH_P_ARP` 旁路监听，按「源 IP = 云端 `localAddress`」认帧。
    连续 3 个周期（180 秒）没见到才判 `off`，启动后给 240 秒宽限避免首帧前误报。
  - **为什么不用 arping**：实测休眠中的门锁对广播 ARP 请求**一封都不回**（`arping` 0 应答、
    `nmap -sn -PR` 判 down），但邻居表里有旧 MAC 时 `ping` 3/3 通 —— 用 arping 当判据会把正常休眠
    误判成掉线。被动监听则完全不打扰设备。
  - 前端面板健康度条同步改为两个胶囊：`云通 / 云断`（云端心跳）与 `在网 / 掉线`（局域网），
    悬停可看「最后一帧 N 秒前 · 间隔 55 秒 · 累计 N 帧」。**升级后需重新执行第 5 节第 1 步的 `cp`**
    才会拿到新面板。
  - 不新增第三方依赖、不改 `configuration.yaml`、不产生额外云调用。
- **停用补录**：在「设置 → 自动化」停用 `门锁录像补录（仅本地 SD 卡，10 分钟重试）` 这一条即可（v2.0.3 只有一条），或删掉 `configuration.yaml` 里的 `shell_command` 块再重启。已经拉好的 mp4 不受影响。
- **卸载集成**：HACS 里移除 → 重启 HA。已生成的抓拍图 / 录像仍在 `/media/tpcamera/door-lock/`，按需自行清理。
- **回滚配置**：改动前先备份 `configuration.yaml` / `automations.yaml`；脚本本身只写媒体文件与 `clean_clips.json`，不改 HA 配置、不重启 HA。

---

## 10. 已知限制

1. HACS 只复制 `custom_components/`，**前端 JS 需一次手动复制**（第 5 节）；没有采用「集成自动注册静态路径」这种未在真机验证过的方案。
2. 录像默认落 `/media/tpcamera/door-lock/`（沿用原系统目录名），可用 `EZVIZ_DEST` 改。
3. SD 回放依赖设备在线 + 云通道可用；偶发 `404` / `20008 设备响应超时`，靠低频 + 降权重试兜底。
4. 转码单段约 60~90 秒占用 CPU；每 30 分钟一次对 HA 整体负载的影响**未量化**（推测较小，但未实测）。
   实际调度是每 10 分钟 tick 一次，但受 `--min-interval 1800` 限制，没有待补时根本不会进入取流。
5. 集成使用 HA 内部存储 `.storage/core.config_entries` 作为脚本凭据来源，若未来 HA 改变该文件结构，请改用 `EZVIZ_APP_KEY` 等环境变量。
6. 徘徊事件没有独立 `event` 实体，自动化靠「计数增加」近似触发，一轮内多条徘徊只触发一次。
7. 质量清单覆盖情况：已具备 `ConfigFlow` + `OptionsFlow`、`ConfigEntry.runtime_data`、
   `strings.json` / `translations/{en,zh-Hans}.json`、`unique_id`、`has_entity_name`、
   服务与实体翻译；**未覆盖** `brand` 官方品牌库收录、完整单元测试集、`config_flow` 的 reauth 流程。

---

## 许可

[MIT](LICENSE) · 欢迎提 Issue / PR。

> 本项目与萤石（EZVIZ）官方无关，是社区自定义集成。使用前请确认遵守萤石开放平台的服务条款。
