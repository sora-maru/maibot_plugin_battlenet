# 0.1.3 验证记录

日期：2026-11-26。状态：本地实验版，可安装试用，真实账号业务尚未验证。

0.1.3 修复聊天命令读取正则捕获参数的位置：MaiBot 通过 `matched_groups` 传入子命令，旧版读取独立的 `operation` 参数而总是返回状态。此次沿用登录协议、认证逻辑和管理页操作；0.1.2 的登录环境说明保留。

## 已实际完成

- GitHub 官方 latest API 查询：Mai-with-u/MaiBot `v1.4.8`，Mai-with-u/maibot-plugin-sdk `v2.23.0`；下载并使用相同标签的源码验证。
- Python 3.13 独立虚拟环境，实际 SDK 2.23.0 源码、Pydantic 2.14.4、cryptography 50.0.2。
- **26 项 unittest 全部通过**：固定字节帧、半包粘包、非法编码、回调密文/state/域名/过期/路径/重复拒绝、本地真实 HTTP 回调服务、加密票据、账号隔离、持久出站去重、Presence 删除版本、未知时间抑制、模拟流会话、断线认证失败、重连取消、历史分页、发送前会话重查、白名单和配置热更新；新增命令捕获参数优先级、默认状态及直接参数兼容回归。
- 会话流测试使用本机 TCP 服务器和生产 Rpc/Frame 读写；只替换 TLS 建连目标。**并非战网真实账号集成测试**。
- 执行 Host 1.4.8 未修改的 manifest/WebUI 模型、WebUI 文件加载器、Runner 的 `_build_plugin_registration_payload` 方法和协议模型；实际构造 COMMAND/TOOL/MESSAGE_GATEWAY 组件条目。仅从源码提取相关定义以避免启动完整 Host；配置/按钮引导助手由测试提供。
- 0.1.3 新增 Host 1.4.8 命令分发回归：执行原样提取的 `ComponentRegistry.find_command_by_text`、`ComponentQueryService._build_command_executor` 和 `PluginRunner._invoke_plugin_callable`。六种命令（含无子命令）正确分流，六种未授权调用均被拒绝，连接/断开各仅执行一次，额外参数不匹配。Host 权限查询、消息序列化与 RPC 传输及战网客户端由测试模拟。修复前同一检查复现“连接”返回状态；修复后通过。
- 0.1.1 增加实际 Host `PluginLoader` 的隔离子进程回归：插件目录不加入 `sys.path`，两种目录名共四次加载/卸载及缓存清理；已有无关顶层 `bnet` 模块也不影响插件。实际运行插件 `on_load` / `on_unload`，只模拟 Host 上下文，不进行网络登录。此前 0.1.0 的检查加入了插件根目录，漏掉了此加载路径问题。
- manifest 分类设为 `game`，并加入插件内的 `icon/battlenet.svg` 本地图标；图标值、路径和 Host 本地资源规则已通过 1.4.8 manifest 模型校验。
- 真实 SDK 生成并注册 **17 个组件**；管理页全部 API 绑定为私有，并验证参数签名与 Host 参数校验。
- 0.1.2 浏览器 QA：Edge Chromium + Playwright，Host 1.4.8 的真实 SDK 注入代码、CSP 和 `allow-scripts allow-forms` iframe。父页面转发被模拟，调用真实插件管理 API；战网数据模拟。桌面 1440×1050、手机 390×844，搜索、转义、确认发送、白名单错误、登录请求显示与清理、历史分页共 **16 次串行 bridge 调用**通过，无脚本异常。检查桌面/手机截图。0.1.3 仅更新管理页版本显示，未重复浏览器 QA。
- `ruff check --select F` 通过。
- 先前版本的**无账号真实服务器探测通过**：`cn.actual.battlenet.com.cn:1119` TLS 连接、Connect/Logon 以及官方 `account.battlenet.com.cn` 网页登录挑战。探测未读取已有票据、未打开网页登录、未完成身份认证，也未查询好友或发送消息。此次命令修复未重复服务器探测。

## 尚未验证

- 官方页面真实交互、验证码、二次认证、ST 换取及持久登录恢复；浏览器的本地网络授权提示也取决于系统环境。
- 真实账号创建在线会话、好友列表及游戏状态正确性、双向消息、战网历史分页。
- 完整 MaiBot Host/Runner 生命周期和 Platform IO 到模型自动回复的端到端流程。
- Linux ARM64/x86_64 的实机安装；未修改用户运行环境或部署配置。
- 第三方服务长期兼容性、风控策略、票据寿命，以及多天运行稳定性。

## 重现

```text
python tools/check_compat.py --host-root /path/to/MaiBot-v1.4.8 --sdk-root /path/to/sdk-v2.23.0 --run-tests
python tools/check_host_loader.py --host-root /path/to/MaiBot-v1.4.8 --sdk-root /path/to/sdk-v2.23.0
python tools/check_webui.py --host-root /path/to/MaiBot-v1.4.8 --sdk-root /path/to/sdk-v2.23.0 --browser /path/to/chromium --screenshots /path/to/qa
python tools/probe_connection.py
```

最后一个命令会发起一次不带凭据的真实战网连接，只输出布尔值和错误类型，不输出登录 URL、state 或票据。完整协议来源记录在 `PROTOCOL.md`。

安装包使用干净 Git 提交的 blob 构建，打包脚本核对 ZIP 成员、逐文件字节和 CRC，并输出 SHA-256。安装包中不包含原 APK、反编译文件、缓存、凭据、浏览器或虚拟环境。Git 本地提交、远程推送、公开 Release 和市场上架是独立状态；本地项目没有配置远程仓库。
