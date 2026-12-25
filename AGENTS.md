# 画境拾珍协作入口

与用户用中文沟通。涉及 AstrBot 生命周期、指令、消息链、事件流或配置 Schema 时，先参考 `skill-astrbot-dev`。
仓库有 `.codegraph/` 索引时优先使用 CodeGraph 定位代码。

## 目录与文档

- `main.py` 只负责生命周期、指令注册、配置读取和显式服务装配（零 Mixin）；`async_utils.py` 封装取消安全的线程等待。业务逻辑留在领域模块。
- `pixiv/` 负责查询、选图、下载、去重、发送与结算（13 模块），`group_safety.py` 管理安全策略和特别分组。
- `checkin/` 负责签到、商店、存储、背景、卡片与月历（18 模块），`templates/` 存放模板资源。
- `tools/` 协调模型任务（3 模块），`skills/` 提供使用说明。`plugin_api/`（3 模块）和 `pages/pluginCenter/` 为管理中心后端和前端。
- [使用与高级配置指南](docs/usage.md) 涵盖指令、工具、管理中心、高级配置与升级迁移。

## 硬约束

- 数据目录只用 `StarTools.get_data_dir("astrbot_plugin_get_px")`，禁止依赖或创建 `<plugin>/data`。
- 下载必须异步调用并解包 `path, size = await downloader.download(url, timeout)`。
- 配置统一经 `main.py` 封装读取，禁止分散调用 `self.context.get_config(...)`。
  Schema 只保留五个正式分组，保留 v3.8.0+ 配置迁移桥接。
- SQLite 结构变更在 `checkin/schema.py` 提供版本迁移和备份，禁止直接重建已有库。
- 安全分组使用完整 UMO，单会话单组，R18 默认关闭。全局词和作品黑名单始终生效，策略异常拒绝取图。
- `pixiv/usage.py` 统一维护历史与占用。普通取图 10 分钟，签到 2 个北京时间自然日，分页按业务隔离 24 小时。
- 指令和工具共用选图、发送与结算。指定作品仍检查在途占用。超时或送达未知禁止自动补发。
- 签到主题与日历必须自包含，内联 CSS、base64 字体和图片，禁止外部 URL；无自带 `index.html` 的主题默认复用 `templates/checkin_themes/_shared/`（`artwork.svg` 可选）。
- 日志只用 `from astrbot.api import logger`，中文事件描述配 `snake_case=value`。禁止吞异常或回退到 `logging`。
- 行为或配置变化同步更新 README、相关文档、Schema 与测试。`Progress/` 仅限本地，禁止提交或推送。

## 质量门禁

```sh
python scripts/ci/check_plugin_quality_gate.py
```
