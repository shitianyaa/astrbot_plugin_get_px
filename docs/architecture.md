# 架构与维护

[使用指南](usage.md) · [配置与升级](configuration.md) · [仓库约束](../AGENTS.md)

## 模块分工

| 入口 | 职责 |
| --- | --- |
| `main.py` | AstrBot 生命周期、指令装饰器、配置访问、装配与释放资源 |
| `group_safety.py` | `SessionSafetyService` 校验完整会话、解析策略、保存规则并归档旧策略 |
| `pixiv/` | 解析查询、访问图源、过滤和占用作品页、下载、发送与结算 |
| `checkin/` | 签到奖励、个人资料、群榜、商店、背景、卡片与月历、SQLite 和备份 |
| `tools/` | 原生工具定义、消息内任务协调、预算和重复调用控制 |
| `skills/` | 随包工具使用说明，权限和安全检查由后端执行 |
| `plugin_api/` | Plugin Pages 的排行、成员、安全、配置、备份和缓存接口 |
| `pages/pluginCenter/` | 原生 HTML、CSS 和 JS 管理中心，静态资源随插件分发 |
| `templates/` | 签到主题和日历的 HTML、样式、字体与预览资源 |

### 启动与卸载

`initialize()` 通过 `StarTools.get_data_dir("astrbot_plugin_get_px")` 获取运行目录。
统一在该目录下保存数据库、备份、临时下载、卡片与节假日缓存。禁止依赖或创建 `<plugin>/data`。

| 数据目录内的路径 | 内容 |
| --- | --- |
| `checkin.sqlite3` | 个人资料、每日奖励与基础背景、群签到、事件、主题和称号 |
| `image_index.sqlite3` | 图片历史、在途占用、分页位置及黑名单辅助元信息 |
| `checkin_card_cache/` | 按北京时间日期组织的 JPEG 和背景摘要，默认仅保留当天 |
| `temp/`、`holiday_calendar.json` | 临时下载和在线节假日缓存 |
| `checkin_backups/`、`safety_legacy_backups/` | 签到快照与旧安全策略归档，恢复边界不同 |

初始化迁移配置、装配客户端和存储，准备安全服务后注册管理接口与工具。
全局签到关闭时只注册取图、作品查询、作者查询和上下文查询，开启时再注册查询与执行签到的两个工具。
卸载时停止接收工具调用，取消并等待在途任务，注销接口，释放客户端、后台任务和数据库资源。

## 配置与安全策略

配置入口遵循[五组 Schema](../_conf_schema.json)。领域代码通过 `main.py` 的 `_cfg_*` 封装读取。
`plugin_api/settings.py` 将签到子组展开为表单字段，保存时按原路径写回，排除隐藏迁移字段。
设置页可读写真实 Token 和代理地址，不记录其原值。全局安全规则与特别分组交给专用服务处理。

保存先校验补丁，再同步调用根配置的 `save_config()`，失败时恢复内存值并保留嵌套容器引用。
具备原子保存能力的宿主直接走 SDK。旧式原生配置的单次同步写盘失败可用同目录暂存文件恢复。
该保护不覆盖跨进程并发写入或进程崩溃。不要在配置保存的临界区插入 `await`。

### 会话与过滤

- 使用 `event.unified_msg_origin` 的完整 UMO，包含 Bot 实例。拒绝重复组名、重复组 ID 或会话多重归属。
- 未分组会话和新分组默认关闭 R18。每组可独立允许该分级、添加屏蔽词或关闭签到。
  全局签到关闭优先于分组，分组不能绕过全局开关。
- `content_dedupe` 是有效安全规则的来源。无内置词，分组词与全局词取并集，所有会话共用一种匹配方式。
  宽松匹配完整原标签和翻译标签，严格再检查标题包含。全局 PID 黑名单覆盖同作品全部页面。
- 一次请求用不可变 `ContentSafetyPolicy` 贯穿选源、候选过滤、复核与缓存判断。
  策略读取或校验失败时拒绝取图。禁止降级到空规则，也不能读取旧表替代当前策略。
- 缓存的安全标识只取实际规则，不含会话 ID。相同规则允许复用，跨组规则变化时须重新核对背景。
  黑名单缩略图和作品元信息只辅助展示，不能据其存在与否决定是否拦截。

## 取图链路

`pixiv/commands.py` 解析 `/p`、`/pd`、`/pr`。`tools/service.py` 将模型请求交给相同的查询与执行逻辑。
自动选源依优先级尝试可用客户端，保留全部 AND 条件。指定作品、榜单等显式 Pixiv 查询不跨源。
只读查询不占发送历史。最近作品摘要按会话记录普通发图，签到卡、刷新和日历不进入反查。

`pixiv/search.py` 为一次执行建立收费快照，`pixiv/execution.py` 的 `SearchExecution` 负责执行。
先检查准入、张数、余额和安全策略，再取候选、占用、下载、组装消息、发送，最后结算和清理。
调用基础下载接口须显式解包 `path, size = await downloader.download(url, timeout)`。
普通取图固定质量，缺少地址、下载失败或超限时换候选。指定页失败不得替换为其他页。

### 历史、占用与分页

`pixiv/usage.py` 集中维护窗口、事务和清理条件，`pixiv/index.py` 封装索引访问与分页参数。
同一业务、同一会话、同一作品页跨图源、标签、指令和工具共享历史。不同业务各自判断。

| 数据 | 窗口 | 键与边界 |
| --- | --- | --- |
| `normal`、`normal_pending` | 滚动 10 分钟 | 以发送或占用时间为准，跨午夜仍有效 |
| `checkin`、`checkin_pending` | 北京时间 2 个自然日 | 仅今天和昨天，含每日背景与刷新 |
| `source_page_cursor` | 滚动 24 小时 | 按会话、业务前缀与来源查询键保存续页参数 |

1. `usage_id()` 将 `pid:0` 归一为 `pid`，其他页保留页号。历史按页去重，黑名单按整个 PID 过滤。
2. `claim()` 在 `BEGIN IMMEDIATE` 中检查并占用。显式指定作品可忽略已完成历史，仍要检查同页在途占用。
3. 按本次占用的 `owner` 记账或释放，避免误删并发任务的占用。失败与未知送达的处理见下表。
4. 游标使用 `normal:` 或 `checkin:` 前缀，保存上游实际续页参数。不读取旧共享键，不用历史窗口推算游标。
5. 读取时排除过期状态，清理任务删除过期行。三个窗口均为内部常量，禁止新增配置开关。

### 送达与结算

`pixiv/delivery.py` 的 `send_once()` 在提交前确定 OneBot 直连或框架发送。
直连文件路径明确读取失败时可切换 base64。优先识别超时，不能把超时误判成文件读取失败。
下表说明普通取图的状态。扣费一栏仅适用于收费请求。

| 状态 | 判断 | 历史、占用与扣费 |
| --- | --- | --- |
| `CONFIRMED` | 正常返回，未落入下列受理情形 | 写历史、释放占用、扣费 |
| `ACCEPTED` | 直连文件发送正常返回但无有效消息 ID | 写历史、保留占用与文件读取窗口、扣费 |
| `TIMED_OUT` | 调用发送后超时 | 写历史、保留占用、扣费，不自动补发 |
| `UNKNOWN` | 提交后其他异常，送达无法判断 | 保留占用，不计入已发历史和扣费，不自动补发 |
| `FAILED` | 构建失败，未提交 | 释放占用，不写历史、不扣费 |

正常返回只说明发送调用的结果。`TIMED_OUT` 和 `UNKNOWN` 都可能稍后出图，禁止重发或换链路补发。
需要保留的路径文件交给下载器延迟清理，普通临时文件在收尾时释放。

- 每次执行只读取一次 `ImageCharge`，余额预检、可负担张数与最终结算共用同一单价和钱包。
- 收费请求用 `_paid_image_users` 按用户互斥。检查与登记之间无 `await`，锁覆盖预检到收尾，免费请求跳过。
- 指令余额不足即终止，工具按可负担数量收缩。按计费状态下的作品页集合结算，避免重复计数。
- 结算和清理由独立任务执行，外层用 `asyncio.shield` 保护，取消时等待收尾再释放用户锁。
  结算失败或结果不明要留下诊断并提示核对，不能因账单发送失败再次扣费或发图。

## 签到与 T2I

`checkin/application.py` 按用户串行处理每日签到。奖励按用户和北京时间日期幂等，群榜按实际签到群记录。
先完成签到结算，再准备卡片。重复签到复用当天奖励与记录档位，跨群按当前安全策略选择背景变体。
卡片未提交且无法生成时可返回文字。已提交后即使辅助写入失败，也不撤销背景或再发文字。
`checkin/shop.py` 处理加持、主题和背景刷新。免费解锁仍登记所有权，刷新不重算签到奖励。

### 画布和画质

`checkin/card.py` 与 `checkin/calendar.py` 生成模板数据，`checkin/artwork.py` 准备图片并调用渲染器。
生产 HTML 必须自包含，内联 CSS、base64 字体和图片 data URL，不依赖外链、系统字体或脚本。
模板输出前转义动态文本，特别是昵称、事件名和作品署名。不要假设 T2I 端开启了自动转义。

| `checkin/quality.py` 档位 | 背景 | 缩放级别 | 签到卡输出 | 月历输出 |
| --- | --- | --- | --- | --- |
| 省流量 | `medium` | 默认 | 960×540 | 1600×900 |
| 清晰 | `large` | `high` | 1248×702 | 2080×1170 |
| 极致 | `large` | `ultra` | 1728×972 | 2880×1620 |

固定 `viewport` 与 `clip` 为各自设计画布，用 `device_scale_factor_level` 缩放输出。JPEG 质量 95，禁用动画。
签到卡设计画布 960×540，左侧展示身份、问候、奖励和进度，右侧 3∶4 相框用 `contain` 完整展示作品。
在线竖图宽高比限定 0.60–0.90。背景不可用时用占位图。渲染或尺寸校验失败从所选档逐级降至省流量。
月历使用当前选定档位和对应尺寸，背景失败可无图生成，渲染失败返回提示，不套用签到卡逐级重试。

### 日历模板契约

生产文件位于 `templates/checkin_calendar/`。`get_checkin_calendar_template()` 把 `style.css` 注入
`/*__CHECKIN_CALENDAR_CSS__*/`，将默认主题的 WOFF2 字体写入 `__CHECKIN_CALENDAR_FONT_DATA__`。
模板、样式或字段变化须递增 `CALENDAR_TEMPLATE_VERSION`，同步校验缓存和模板测试。

- **构图**　1600×900，横图 `cover` 靠右居中，保留清晰原图。左侧白色渐变上放 600 px 半透明毛玻璃卡。
  右侧留给插画，右下仅在 `background_credit` 非空时显示署名。无图用暖白渐变，模糊失效仍须可读。
- **数据**　`build_checkin_calendar_data()` 提供 `month_label`、`as_of_date`、`checked_days`、`coins_earned`、
  `today_key`、`empty`、`background_url` 和署名。空月保留网格与提示。
- **网格**　`weeks` 周一开始，固定 6 行 × 7 列。每格含 `day`、`date_key`、`state`、`state_label` 和 `coins_label`。
  `checked` 显示勾章与金币，`missed` 弱化，`future` 浅色，`outside` 留空。今天额外叠加描边。
- **事件**　收集节气、农历节日、法定假日与年度或单次事件，排除调休上班日。同名折叠后按首日排序。
  当月仅留首日不早于今天的事件，历史月保留全部。`events` 最多展示 6 项，其余计入 `events_hidden_count`。
- **背景**　请求横图并本地复核 16∶9 ± 0.10。日历只读去重信息，不抢占签到背景。

### 缓存与并发

`CheckinCardCache` 按日期和键使用 `asyncio.Lock`，进入锁后再次查缓存。写临时文件、校验 JPEG 和尺寸后原子替换。
活动计数由线程锁保护，覆盖渲染和后台写入。手动清理跳过活动卡片与背景摘要，过期目录遇到活动写入时延后删除。
月历键包含月份、记录摘要、实际事件列表、规则标识、背景质量和输出尺寸。模板版本或输入变化后重新生成。
清理卡片与临时下载不会删除签到记录，也不会重置图片去重窗口。

## 迁移与维护

- SQLite 结构变更在 `checkin/schema.py` 维护版本，DDL 前使用 SQLite backup API 备份，禁止直接重建已有库。
- 过渡版签到 schema 3 在安全配置保存成功后备份，仅将 `user_version` 收敛到 2，保留历史表。
  图片索引版本 0 只执行一次固定窗口切换，版本 1 升至 2 时保留已有记录并补齐续页参数列。
- 导入在同一存储锁内先备份再覆盖签到快照。安全规则、归档和凭据不随导入恢复。详见[升级基线](configuration.md#升级基线)。
- 日志仅用 `from astrbot.api import logger`，中文事件说明后跟 `snake_case=value`。异常须可诊断，测试替身留在测试侧。
- 行为、配置或协议变化时同步文档、Schema 和回归测试。仓库级约束变化同步 [AGENTS.md](../AGENTS.md)。

## 本地验证

从仓库根目录运行质量门禁，覆盖页面资源引用、Python 编译、配置 JSON、前端语法、JS 测试和 pytest。

```sh
python scripts/ci/check_plugin_quality_gate.py
```

生命周期检查需要对应版本的 AstrBot 源码与依赖。以下为 Bash 示例，临时根目录必须为空且与源码互不包含。
脚本在隔离目录内通过官方管理器加载、重载和卸载插件，检查资源释放。不同 SDK 版本使用独立进程。

```sh
python scripts/ci/check_plugin_lifecycle.py \
  --astrbot-source "$ASTRBOT_SOURCE" --astrbot-version "$ASTRBOT_VERSION" \
  --plugin-dir . --plugin-name astrbot_plugin_get_px --astrbot-root "$EMPTY_ASTRBOT_ROOT"
```

在能访问测试 T2I 服务的 AstrBot 环境中运行画质探针，比较三档 JPEG 与 `report.json` 中的尺寸和耗时。

```sh
python scripts/probe_checkin_t2i_quality.py --output-dir Temp/checkin-quality
```
