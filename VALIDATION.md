# 0.2.7 验证记录

日期：2026-12-21。本地实验版，未部署到用户 MaiBot，也未读取用户真实账号票据。

## 已完成

- 使用从官方仓库拉取的 MaiBot **1.5.0**（含 **1.4.10** 与下界 **1.4.8** 对比）及 SDK **2.24.0**（含下界 **2.23.0** 对比）标签源码，核对 `1.4.10 → 1.5.0` 运行时、能力回执（`send.text` `post_delivery_errors` / `chat.open_session`）、插件配置 Schema 与 WebUI 变更，检查源版本、manifest 声明区间（Host `1.4.8`–`1.5.0`、SDK `2.23.0`–`2.24.0`）、ID `local.battlenet`、分类 `game`、图标、全中文配置标签/描述及依赖。
- 使用未修改的 Host 1.5.0 `ManifestValidator` 校验 Host `1.4.8`/`1.4.9`/`1.4.10`/`1.4.11`/`1.5.0` × SDK `2.23.0`/`2.24.0` 共 10 组组合及 `cryptography` 依赖重叠，全部零错误、零告警。
- 独立 Python 3.13 环境、真实 SDK / Pydantic / cryptography，**61 项 unittest 通过**。
- 回归涵盖帧编码、半包粘包、非法输入、回调密文/state/域名/路径/过期/重复拒绝、本地 HTTP 回调、密码备份跨密钥导入、错误密码保留旧票据、用户及群黑名单、权限、四类通知、默认不选好友、账号隔离、重连基线、未确认游戏状态抑制、重复通知抑制、发送失败隔离和配置更新。
- 0.2.3 回归覆盖旧版数据库选择迁移、独立类别开关、账号隔离、重启持久化、管理员限制、完整 BattleTag、序号越界/过期/会话/用户/账号隔离、名单重排不误选，以及关闭后抑制已排队的该类别通知。保留 0.2.2 精简文案及序号。
- 本机 TCP 模拟战网服务使用生产 `Rpc` / `Frame` / `BnetClient`，只替换 TLS 建连目标。验证保存票据直接登录、服务器拒绝该形式后**另建连接**进行普通登录并 AUTH 7 验证、收到网页挑战后自动提交原票据。验证失败保留票据并要求重新登录，验证期间网络断开保留票据且不提醒失效。
- 导入合成官方回调，收到模拟认证成功后写入加密票据和账号；关闭 Store 并重新打开，确认密钥、票据和账号保留，再用原票据恢复会话。这不是官方真实账号测试。
- 实际 `on_load` / `on_unload` 与 SDK 配置回归，模拟上下文及网络启动。验证旧配置 `auto_connect=false` 但有票据时恢复、重载保留账号/好友/勾选/密钥、主动断开后下次加载保持断开。
- 控制接口回归覆盖连接、断开、退出账号、重新网页登录及并发断开；TLS 对端不完成 `wait_closed()` 时，关闭流程仍在 1 秒内释放 RPC、取消 reader task 并 abort 底层 transport，不再让 Host API 无限等待。保存凭证恢复超过 30 秒时自动切换到网页登录，同时保留旧凭证。
- 执行 Host 实际 manifest / WebUI 模型和文件加载器、Runner 注册方法、协议模型及条目，**16 个组件**注册通过：14 个私有 API、好友查询工具和命令，无 MESSAGE_GATEWAY。
- 执行未修改的 Host matcher、命令闭包和 Runner 调用入口，验证 **26 种带 / 和不带 / 的命令**、公开查询、好友的好友查询与“全部命令”帮助、帮助黑名单限制、管理员控制、类别推送命令、无效类别及换行输入拒绝。上下文、RPC 和战网响应模拟。
- 真实 SDK `ChatCapability` / `SendCapability` 验证 QQ 私聊、群聊参数及发送回执检查，Host 传输响应模拟。
- 实际 Host PluginLoader 隔离导入：两种目录名、四次加载/卸载、重载清理、已有无关全局 `bnet` 模块不冲突。没有把插件目录加入 `sys.path`，未进行网络登录。
- 0.2.7 Edge / Playwright 使用真实 Host 1.5.0 WebUI SDK、CSP 与 `allow-scripts allow-forms` sandbox，调用真实插件 API，父页面桥接和战网数据模拟。桌面/手机验证三步登录、文件导入、请求清理、搜索/HTML 转义、两个类别独立勾选保存/取消、备份导出/错误密码/成功导入、每分钟刷新回调及对方好友列表交互。**30 次串行 bridge 调用**，无脚本异常，检查截图。
- 在加入 `allow-downloads` 的 sandbox 重做操作，验证请求和备份实际下载、文件名与内容。可选宿主补丁通过 Host 1.5.0（及 1.4.10）`dashboard/src/components/plugin-custom-page.tsx` `git apply --check`，未应用到用户宿主。
- `ruff check --select F`、`git diff --check` 通过。包从干净 Git 提交构建，核对成员、逐文件字节、CRC，并生成 SHA-256。

- 0.2.5 根据 APK ja1.b / el2 调用与字段独立实现 FRIENDS 7；真实 Rpc/Frame 经本机 TCP 服务验证目标字段、游标字段、分页去重与缺失 BattleTag。回归覆盖首/后续页拒绝、超时、重复游标、20 页上限、空响应、畸形数据、战网会话变化、非直接好友拒绝、公共命令黑名单及不修改自身名单。战网服务端与 QQ 传输模拟。

## 使用边界

- 原版 MaiBot 1.4.8–1.5.0 不授予插件下载权限，直接点击可能被拦截。原版测试验证保存链接内容、备用入口和文件导入，未验证 OS 右键/手机长按保存。可靠的一键下载需应用所附宿主补丁并重建 Dashboard。
- 未验证用户真实服务器的具体错误、官方网页登录/二次认证、真实票据寿命、真实好友和游戏状态变动、QQ 通知实际送达，也未验证真实账号的好友的好友查询权限和结果完整性。
- 未启动完整 MaiBot/Runner/QQ 适配器端到端联调；注册、分发和加载使用官方相关代码及模拟外围上下文。
- 未进行 Linux ARM64/x86_64 实机安装、多天稳定性或多人并发测试。
- 保存票据恢复算法已通过模拟服务回归，不能恢复旧版已删除的票据；需重新登录或导入已有备份。

## 重现

```text
python tools/check_compat.py --host-root /path/to/MaiBot-v1.5.0 --sdk-root /path/to/sdk-v2.24.0 --run-tests
python tools/check_host_loader.py --host-root /path/to/MaiBot-v1.5.0 --sdk-root /path/to/sdk-v2.24.0
python tools/check_webui.py --host-root /path/to/MaiBot-v1.5.0 --sdk-root /path/to/sdk-v2.24.0 --browser /path/to/chromium --screenshots /path/to/qa
python tools/check_webui.py --host-root /path/to/MaiBot-v1.5.0 --sdk-root /path/to/sdk-v2.24.0 --browser /path/to/chromium --screenshots /path/to/qa-downloads --allow-downloads
python tools/package_plugin.py
```

本地提交、推送、Release 和市场上架是独立状态。项目仓库地址为 https://github.com/sora-maru/maibot_plugin_battlenet；实际上传状态以 Git 远程分支为准。包不含原 APK、反编译文件、真实票据或测试环境。
