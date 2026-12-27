<div align="center">

# 画境拾珍

<img src="https://count.getloli.com/@astrbot-plugin-get-px?name=astrbot-plugin-get-px&theme=booru-jaypee&padding=6&offset=0&align=top&scale=1&pixelated=1&darkmode=auto" alt="count" />

AstrBot 图片与签到插件，支持 Lolicon / Pixiv 搜图、模型取图、每日签到和金币商店。

![版本 4.3.0](https://img.shields.io/badge/version-4.3.0-blue?style=flat-square)
![许可证 MIT](https://img.shields.io/badge/license-MIT-green?style=flat-square)
[![AstrBot ≥ 4.16](https://img.shields.io/badge/AstrBot-%3E%3D4.16-orange?style=flat-square)](#运行环境)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue?style=flat-square)](#运行环境)
[![NapCat 推荐 4.18.42+](https://img.shields.io/badge/NapCat-推荐%204.18.42%2B-8b5cf6?style=flat-square)](#运行环境)

<a href="https://qm.qq.com/q/cPQnFNtdN6"><img alt="QQ Group" src="https://img.shields.io/badge/QQ%E7%BE%A4-Bot%E6%B5%8B%E8%AF%95%E7%BE%A4-12B7F5?style=flat-square&logo=tencentqq&logoColor=white" /></a>

> 欢迎来 QQ 群 **209949919** 交流、讨论，一起玩耍！

<br>
<img src="logo.png" alt="画境拾珍 Logo" width="180">

</div>

## 目录

- [快速开始（安装、升级、Pixiv Token 获取）](#快速开始)
- [图片获取（指令、模型取图、收费）](#图片获取)
- [签到与商店（每日签到、主题、金币）](#签到与商店)
- [管理与配置（WebUI、常用配置、内容安全）](#管理与配置)
- [常见问题（超时、搜图、画质、反代与代理）](#常见问题)
- [更多文档与致谢](#更多文档)

## 快速开始

### 运行环境

需要 **AstrBot 4.16 及以上版本** 和 **Python 3.10 及以上版本**，支持通过 `aiocqhttp`（OneBot v11）或 `qq_official` / `qq_official_webhook`（QQ 官方 Bot）接入。

> [!TIP]
> 使用 NapCat 时，推荐 **4.18.42 或更高版本**。有用户反馈，搭配 NapCat 4.18.38 时 `/p` 发图出现 `sendMsg` 超时（`retcode=1200`），升级 NapCat 至 4.18.42 后恢复正常。详见 [#36](https://github.com/shitianyaa/astrbot_plugin_get_px/issues/36)。

### 安装与首次使用

1. 在 AstrBot WebUI 插件页安装，粘贴仓库地址：`https://github.com/shitianyaa/astrbot_plugin_get_px`；也可下载仓库 ZIP 后选择「导入压缩包」。
2. 默认使用 Lolicon，无需 Token。需要 Pixiv 搜索、榜单或作者作品时，填写 `pixiv_refresh_token`（[获取方法](#获取-pixiv-token)）。
3. 向 Bot 发送：

```text
/p 初音ミク 3
/签到
/签到状态
/签到日历 2026-08
/刷新背景
/签到帮助
```

支持 QQ OneBot（`aiocqhttp`）与 QQ 官方 Bot（`qq_official` / `qq_official_webhook`），其他平台需自行测试兼容性。QQ 官方 Bot 不支持合并转发与自动读取 QQ 公开生日（需用 `/签到生日 设置` 手动录入），且图片发送受腾讯官方内容审核限制；签到卡头像需 AstrBot 在事件中提供 `sender_avatar`。签到卡和日历依赖 AstrBot T2I 渲染服务，公共服务不稳定时建议[自行部署 T2I](https://docs.astrbot.app/others/self-host-t2i.html)。

全部指令见[使用指南](docs/usage.md)。文档使用默认前缀 `/`，可替换为 AstrBot 配置的其他唤醒前缀。

### 获取 Pixiv Token

使用 Chrome / Edge 浏览器扩展 [pixiv-token-extension](https://github.com/shitianyaa/pixiv-token-extension)：

1. 按扩展仓库说明安装；从源码加载时选择其中的 `extension` 文件夹。
2. 在浏览器登录 Pixiv，点击扩展图标，等待获取 Token。
3. 复制 `refresh_token`，填入本插件配置的 `pixiv_refresh_token`，保存并重载。

### 升级提醒

> [!WARNING]
> 升级前请先备份插件配置和数据目录。支持从已完成迁移的 **v3.8.0 及以上版本** 升级；更早版本须先按顺序经过 v3.0.0 / v3.8.0 完成迁移。新安装默认关闭全局签到开关（已有配置不受影响），代理默认直连。详见[升级与数据迁移](docs/usage.md#升级与数据迁移)及[更新日志](CHANGELOG.md#v430-2026-12-26)。

## 图片获取

### 指令取图

| 指令 | 说明 |
| --- | --- |
| `/p 初音ミク 3` | 按标签取 3 张图片 |
| `/p 5` | 随机取 5 张图片 |
| `/pd 152067485 1` | 下载并发送指定作品的第 1 页，页码可省略 |
| `/pr 周 3` | 按周榜顺序发送 3 张，也支持日／月或 day／week／month |

`/p` 统一随机与空格 AND 组合搜索，按配置优先级选择图源并在失败或无结果时尝试另一源；`/pd`、`/pr` 需要 Pixiv Token 且不跨源回退。普通取图按会话 10 分钟去重，指定作品可重取历史但仍检查在途占用。详见[使用指南](docs/usage.md)。

### 模型原生取图

和模型聊天时，可以直接说：

- 「来三张初音ミク的竖图」
- 「发一张白子，限定蔚蓝档案」
- 「看看 Pixiv 最新周榜」
- 「把这个作品链接的第 2 张发给我」
- 「发几张刚才那张图同作者同类型的」（优先同作品其余页，不足时回退同作者相关图；不含签到卡）
- 「帮我签到」或「看看今天群签到排行 / 商店里有什么主题」

插件提供 **4 个常驻取图与查询工具**（取图、公开与最近发图查询、作者查询、余额与上下文查询），以及 **2 个随全局签到开关条件注册的签到工具**（`get_px_checkin_info` 与 `get_px_checkin`），并随包附带 [get-px-image Skill](skills/get-px-image/SKILL.md) 和 [get-px-checkin Skill](skills/get-px-checkin/SKILL.md)。只读查询免费，发图与指令共用安全规则、去重和结算。

#### 与生图插件同时使用

同时安装生图插件时，模型可能把「找图」「发张图」误判为生成新图片，可在当前人格提示词中加入：

```text
只有用户明确要求生成或创作新图片，例如“生图”“画图”“画一张”或让你“自拍”时，才调用生图插件的工具。
用户说“找图”“搜图”“发张角色图”“来张插画”等时，默认表示查找或发送已有作品，使用画境拾珍 get_px 的工具：直接发图调用 get_px_image，需要先查询或挑选候选时调用 get_px_artworks。
```

### 收费说明

全局签到与当前会话签到均开启且 `p_coin_cost > 0` 时，`/p`、`/pd`、`/pr` 与模型发图按张收费，默认每张 **20 金币**；关闭全局签到、在特别分组中关闭签到或将单价设为 `0` 时免费。正常提交或发送超时均计费（超时不自动补发或退款）；下载、构建失败及其他明确发送失败不扣费。

收费取图会先预留金币，同一用户跨群也只能同时执行一笔。预留期间，商店和刷新背景只能花剩余可用金币。余额不足时指令整单停止，模型工具只取付得起的张数。连一张都不够、无法核实余额或无法预留金币时，两者都停止，不自动创建签到档案。已有收费取图在执行或计费预检未通过时，工具会提示模型说明原因，不重试、不拆单、不代签。送达未知时不扣费、不补发。

## 签到与商店

### 每日签到

| 指令 | 说明 |
| --- | --- |
| `/签到` | 每日签到，领取金币和好感度（也支持纯文本「签到」） |
| `/签到状态` | 查看当前账面金币、好感度和连签 |
| `/签到日历 [YYYY-MM]` | 查看个人月度签到日历 |
| `/签到排行 今日\|月榜\|连签\|累计` | 查看当前群排行 |
| `/签到商店 查看` | 查看加持、背景刷新和主题价格 |
| `/签到主题 查看 <编号>` | 免费预览主题 |
| `/刷新背景` | 更换当天签到背景，成功后提示花费和当前余额 |

QQ 签到卡遇到默认企鹅时，会对支持切换尺寸的头像链接重试一次 100 档。仍未取得自定义头像时显示昵称首字，下次签到会重新尝试。

从 v4.3.0 起，签到卡和纯文本里的**签到时金币**记录当天奖励入账后的余额，后续消费或管理员调账不会改写它。升级前的记录沿用已保存的数值，可能已被当天的消费覆盖。查当前余额请用 `/签到状态`。

新安装默认关闭全局签到。管理员在管理中心「插件配置 → 签到基础」保存开关后，下一次签到、商店操作和取图收费判断就会使用新设置。**重载插件后，模型工具列表才会增加或移除两个签到工具。** 全局开启时，可通过特别分组单独关闭指定会话的签到。

每天按北京时间领取一次奖励，跨群签到可分别上榜不重复发金币。基础金币范围、好感度等级金币加成、连签奖励、背景刷新（默认 100 金币）与主题定价（默认 1500 金币）均可在配置中调整，详见[使用指南](docs/usage.md)。

### 签到卡主题

| `04` · 新柳 | `05` · 荷风 |
| :---: | :---: |
| ![新柳](templates/checkin_themes/spring/preview.png) | ![荷风](templates/checkin_themes/summer/preview.png) |
| `06` · 丹枫 | `07` · 寒梅 |
| ![丹枫](templates/checkin_themes/autumn/preview.png) | ![寒梅](templates/checkin_themes/winter/preview.png) |

签到卡与月历支持 `省流量`（960×540）、`清晰`（1248×702）和 `极致`（1728×972）三档画质。`/签到主题 查看 <编号>` 可免费看预览，不扣金币、不切换主题。

当天切换主题后重发 `签到`，内容安全规则相同就能复用本地缓存的在线背景，包括无需 Pixiv Token 的 Lolicon 背景。清理缓存或安全规则变更后，插件会按当前会话规则重新选图，不收刷新费。

## 管理与配置

### WebUI 插件管理中心

<div align="center">
<img src="Webui.png" alt="插件管理中心配置页面" width="100%">
</div>

上图为管理中心配置页，使用本地演示数据。

<br>

在 AstrBot Plugin Pages 打开「画境拾珍」管理中心，可查看群排行与 7/30 天趋势、搜索和编辑成员数值、维护全局安全规则与作品黑名单、管理特别分组、导入导出签到备份、清理缓存，并在「插件配置」按 **五个正式分组** 导航或搜索修改配置。设置页可直接查看、修改或清空 Pixiv Token 和代理地址，请仅向可信管理员开放。

### 常用配置

| 配置 | 用法 |
| --- | --- |
| `preferred_image_source` | 默认 `Lolicon`，可改为 `Pixiv` 优先；无 Token 时只用 Lolicon |
| `pixiv_refresh_token` | 使用 Pixiv 时填写，保存后需重载 |
| `max_count` | 单次命令／同条模型消息最多取图张数，默认 `5` |
| `p_coin_cost` | 每张图片金币，默认 `20`，`0` 免费 |
| `image_quality` | 默认 `original` 原图，也可选 `large` / `medium` |
| `auto_downgrade_original_mb` | 图片大小软上限，默认 `10` MiB；超限换作品，`0` 关闭 |
| `forward_threshold` | 仅 aiocqhttp：`0` 始终合并，默认 `1` 表示超过 1 张合并 |
| `checkin_card_quality_tier` | 签到卡和日历画质：省流量／清晰／极致，默认省流量 |
| `checkin_avatar_enabled` | 默认显示头像。QQ 官方 Bot 仅读取事件提供的官方头像，获取失败时显示昵称占位，下次签到可重试头像 |
| `lolicon_image_proxy_origins` | Lolicon 图片反代 origin，每行一个，最多 5 个 |
| `onebot_use_framework_send` | 默认关闭；开启后 aiocqhttp 改走 AstrBot 原生发图 |
| `network_proxy_url` | 插件出站代理，默认留空直连，支持 HTTP / SOCKS5 |
| `network_proxy_mode` | 默认「全部走代理」；可选「Lolicon API 不走代理」 |

完整字段、生效时机与升级说明见[使用与高级配置指南](docs/usage.md#高级配置与生效时机)。

### 内容安全

在管理中心或插件配置维护全局屏蔽词、匹配方式（宽松／严格）和作品 ID 黑名单；在目标聊天发送 `/sid` 获取完整 UMO 后加入「特别分组」，按会话独立配置「允许 R18」（默认关闭）、「启用签到功能」与分组附加屏蔽词。每个会话只能属于一个分组，全局词与作品黑名单始终生效，规则异常直接拒绝取图。

## 常见问题

### QQ 能发文字，但发图约 30 秒后提示超时怎么办？

若日志同时出现 `retcode=1200`、`NodeIKernelMsgService/sendMsg` 和 `onMsgInfoListUpdate` 超时，请优先升级协议端（参见[运行环境](#运行环境)），或开启 `onebot_use_framework_send` 改用框架原生发图。

### 为什么标签搜不到图，而其他账号能搜到？

先检查 Token 对应 Pixiv 账号的 **AI 生成作品显示设置**。Lolicon 的 `lolicon_exclude_ai`（默认开启）是独立开关，只控制 Lolicon，不影响 Pixiv 账号设置；两处都不会放宽会话分级与黑名单规则。

### 为什么设置了原图，发出来仍然模糊或频繁换图？

插件按 `image_quality` 下载，不自动降档；设为 `original` 且超过软上限（默认 10 MiB，硬上限 50 MiB）时会换作品。可调大 `auto_downgrade_original_mb` 或将画质切到 `large` / `medium`。签到卡画质请调整 `checkin_card_quality_tier`。

### Lolicon 图片下载失败，反代与出站代理怎么填？

- **反代**：在 `lolicon_image_proxy_origins` 每行填写一个完整 origin（如 `https://i.pixiv.re`，不填路径），最多 5 个，保存后重载。详见[图源、反代与出站代理](docs/usage.md#图源反代与出站代理)。
- **出站代理**：在「运行参数」填写 `network_proxy_url`（如 `http://127.0.0.1:10808` 或 `socks5h://127.0.0.1:10808`），代理失败不自动回退直连；容器内 `127.0.0.1` 指向容器自身。详见[图源、反代与出站代理](docs/usage.md#图源反代与出站代理)。

## 更多文档

| 文档 | 内容 |
| --- | --- |
| [使用与高级配置指南](docs/usage.md) | 全部指令、模型工具、管理中心、高级配置、生效时机与升级迁移 |
| [取图工具 Skill](skills/get-px-image/SKILL.md) | 取图、公开查询、引用反查与同作者联动规则 |
| [签到工具 Skill](skills/get-px-checkin/SKILL.md) | 签到状态、群排行、商店目录、每日签到与日历规则 |
| [更新日志](CHANGELOG.md#v430-2026-12-26) | 各版本变化 |

### 依赖

```text
pixivpy-async
aiohttp
aiohttp-socks==0.12.0
Pillow
lunar-python
```

### 致谢

- 默认图片源由 [Lolicon API](https://api.lolicon.app/) 提供
- Pixiv 图片源基于 [pixivpy-async](https://github.com/Mikubill/pixivpy-async)
- 管理中心设置页参考 ke mi 的 [PR #27](https://github.com/shitianyaa/astrbot_plugin_get_px/pull/27)，在此基础上整理界面与配置安全边界
- 作品黑名单缩略图生成基于 [Pillow](https://python-pillow.org/)
- 签到每日一言由 [Hitokoto API](https://github.com/hitokoto-osc/hitokoto-api) 提供，感谢一言开源社区和公共 API 服务
- 签到卡片内置字体由 [霞鹜文楷轻便版](https://github.com/lxgw/LxgwWenKai-Lite) 生成，采用 SIL Open Font License 1.1 授权
- 每日签到设计参考 [zhenxun_bot](https://github.com/zhenxun-org/zhenxun_bot)
- [PeeGayhub Telegram 表情包系列](https://t.me/addstickers/PeeGayhub)：插件图标借鉴了该系列表情包风格；图标素材由 GPT 生成。
