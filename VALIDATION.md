# 0.2.9 验证记录

日期：2027-01-02。本地实验版，未部署到用户 MaiBot，未使用真实账号票据。

## 本次回归

| Host | SDK | check_compat.py | check_host_loader.py |
| --- | --- | --- | --- |
| 1.5.1 | 2.25.0 | 17 个组件，69 项单测通过 | 通过 |
| 1.5.0 | 2.24.0 | 17 个组件，契约通过 | 未运行 |
| 1.4.10 | 2.23.0 | 17 个组件，69 项单测通过 | 通过 |
| 1.4.8 | 2.23.0 | 17 个组件，契约通过 | 通过 |

- 插件 ID `local.battlenet` 不变。声明范围为 Host `1.4.8–1.5.99`、SDK `2.23.0–2.99.99`，仅实测表中四组。均通过版本区间、无凭据 HTTP(S) 链接及主机名、本地 SVG、4 个中文配置分区、manifest、WebUI 模型、Runner 注册和协议检查：14 个私有 API、1 个工具、1 个命令、1 个阻塞式 `chat.receive.after_process` Hook。
- 未修改的 Host 1.5.1 `ManifestValidator` 版本矩阵校验通过：Host `1.4.8` / `1.4.10` / `1.5.0` / `1.5.1` / `1.5.99` × SDK `2.23.0` / `2.24.0` / `2.25.0` / `2.99.99` 共 20 组正例全部放行，`1.4.7` / `1.6.0` / `2.22.9` / `3.0.0` 共 4 组越界版本均被拒绝，且 `cryptography>=50.0.0,<51` 与 Host 1.5.1 `cryptography>=50.0.0` 重叠。
- 命令只注册强制前导 `/` 的正则，无别名。四版 Host 的 `find_command_by_text()` 均能匹配 13 种斜杠命令，经命令闭包和 Runner 执行，验证公开查询、黑名单、管理员权限、好友的好友及分类推送。裸发“战网”“战网 状态”“战网 好友”“战网 今天维护吗”“战网 怎么登”均直接返回 `None`。
- 正反例均显式传入 `hook_name=hook.hook, message=message`，使用对应 Host 的 `_invoke_plugin_callable` 调用已注册的 Hook。结构化提及和纯文本布尔信号各验证 `@bot 战网 状态`、`@bot /战网 状态`、`@bot @bot 战网 好友`，6 个用例重写后均匹配并执行。未启动完整 Hook 调度服务。
- 原始单行约束：斜杠命令、结构化提及及纯文本提及均验证 10 种行分隔符（CR、LF、VT、FF、FS、GS、RS、NEL、U+2028、U+2029）。覆盖命令关键字之间、选择器内部、末尾及提及后边界，原文直接传给 Host 匹配器不命中，Hook 不改写。水平空白仅允许普通空格、制表符、不换行空格和全角空格。
- 仅提及他人、先后两种顺序混合提及、好友选择参数中提及他人、后续提及缺失目标 ID 均不改写、不匹配。单测另覆盖缺失消息、停用、双斜杠、非命令、组件与文本不一致等情况。
- 四组均通过真实 SDK 代理检查：插件显式指定 `private` / `group`；`return_details=True` 保留 `post_delivery_errors` 列表，`sent=True` 时插件未误报失败。SDK 2.25.0 另验证省略 `chat_type` 时请求不含该键，保留 Host 推断。
- Host 1.5.1、1.4.10 和 1.4.8 的 PluginLoader 各验证两种目录名、四次加载/卸载、重载清理及全局 `bnet` 模块隔离（使用虚拟环境 Python 3.13.5 `-I -B` 运行隔离子进程入口）。
- Edge / Playwright WebUI 双沙箱检查（使用真实 Host 1.5.1 WebUI SDK、CSP 与真实插件 API，SDK 2.25.0）：默认 `allow-scripts allow-forms`（30 次串行 bridge 调用）与 `--allow-downloads`（32 次串行 bridge 调用）桌面/移动端均通过，无脚本异常并复核渲染截图。
- Host 1.5.1 的 `git apply --check` 通过，未应用下载补丁。`ruff check --select F`、`python -m compileall -q .` 和 `git diff --check` 均通过。

## 既有功能与历史验证

- 回归涵盖帧编码、半包粘包、非法输入、回调密文/state/域名/路径/过期/重复拒绝、本地 HTTP 回调、密码备份跨密钥导入、错误密码保留旧票据、用户及群黑名单、权限、四类通知、默认不选好友、账号隔离、重连基线、未确认游戏状态抑制、重复通知抑制、发送失败隔离和配置更新。
- 0.2.3 回归覆盖旧版数据库选择迁移、独立类别开关、账号隔离、重启持久化、管理员限制、完整 BattleTag、序号越界/过期/会话/用户/账号隔离、名单重排不误选，以及关闭后抑制已排队的该类别通知。保留 0.2.2 精简文案及序号。
- 本机 TCP 模拟战网服务使用生产 `Rpc` / `Frame` / `BnetClient`，只替换 TLS 建连目标。验证保存票据直接登录、服务器拒绝该形式后**另建连接**进行普通登录并 AUTH 7 验证、收到网页挑战后自动提交原票据。验证失败保留票据并要求重新登录，验证期间网络断开保留票据且不提醒失效。
- 导入合成官方回调，收到模拟认证成功后写入加密票据和账号；关闭 Store 并重新打开，确认密钥、票据和账号保留，再用原票据恢复会话。这不是官方真实账号测试。
- 实际 `on_load` / `on_unload` 与 SDK 配置回归，模拟上下文及网络启动。验证旧配置 `auto_connect=false` 但有票据时恢复、重载保留账号/好友/勾选/密钥、主动断开后下次加载保持断开。
- 控制接口回归覆盖连接、断开、退出账号、重新网页登录及并发断开；TLS 对端不完成 `wait_closed()` 时，关闭流程仍在 1 秒内释放 RPC、取消 reader task 并 abort 底层 transport，不再让 Host API 无限等待。保存凭证恢复超过 30 秒时自动切换到网页登录，同时保留旧凭证。
- 0.2.7 Edge / Playwright 使用真实 Host 1.5.0 WebUI SDK、CSP 与 `allow-scripts allow-forms` sandbox，调用真实插件 API，父页面桥接和战网数据模拟。桌面/手机验证三步登录、文件导入、请求清理、搜索/HTML 转义、两个类别独立勾选保存/取消、备份导出/错误密码/成功导入、每分钟刷新回调及对方好友列表交互。**30 次串行 bridge 调用**，无脚本异常，检查截图。
- 在加入 `allow-downloads` 的 sandbox 重做操作，验证请求和备份实际下载、文件名与内容。可选宿主补丁通过 Host 1.5.0（及 1.4.10）`dashboard/src/components/plugin-custom-page.tsx` `git apply --check`，未应用到用户宿主。
- 0.2.5 根据 APK ja1.b / el2 调用与字段独立实现 FRIENDS 7；真实 Rpc/Frame 经本机 TCP 服务验证目标字段、游标字段、分页去重与缺失 BattleTag。回归覆盖首/后续页拒绝、超时、重复游标、20 页上限、空响应、畸形数据、战网会话变化、非直接好友拒绝、公共命令黑名单及不修改自身名单。战网服务端与 QQ 传输模拟。

## 使用边界

- 单行检查针对传给 Hook 和匹配器的原文。Host 1.4.10 的 `get_command_text()` 会裁剪首尾空白及结构化提及后的空白；Hook 按契约返回 `continue` 并不阻断后续分发，因此尾部带换行的斜杠命令或提及与斜杠间带换行的命令仍可能在 Host 归一化后匹配。
- 原版 MaiBot 1.4.8–1.5.1 不授予插件下载权限，直接点击可能被拦截。原版测试验证保存链接内容、备用入口和文件导入，未验证 OS 右键/手机长按保存。可靠的一键下载需应用所附宿主补丁并重建 Dashboard。
- 未验证用户真实服务器的具体错误、官方网页登录/二次认证、真实票据寿命、真实好友和游戏状态变动、QQ 通知实际送达，也未验证真实账号的好友的好友查询权限和结果完整性。
- 未启动完整 MaiBot/Runner/QQ 适配器端到端联调；注册、分发和加载使用官方相关代码及模拟外围上下文。
- 未进行 Linux ARM64/x86_64 实机安装、多天稳定性或多人并发测试。
- 保存票据恢复算法已通过模拟服务回归，不能恢复旧版已删除的票据；需重新登录或导入已有备份。

## 重现

```text
python tools/check_compat.py --host-root /path/to/MaiBot-v1.5.1 --sdk-root /path/to/sdk-v2.25.0 --run-tests
python -I -B tools/check_host_loader.py --child --host-root /path/to/MaiBot-v1.5.1 --sdk-root /path/to/sdk-v2.25.0
python tools/check_compat.py --host-root /path/to/MaiBot-v1.5.0 --sdk-root /path/to/sdk-v2.24.0
python tools/check_compat.py --host-root /path/to/MaiBot-v1.4.10 --sdk-root /path/to/sdk-v2.23.0 --run-tests
python -I -B tools/check_host_loader.py --child --host-root /path/to/MaiBot-v1.4.10 --sdk-root /path/to/sdk-v2.23.0
python tools/check_compat.py --host-root /path/to/MaiBot-v1.4.8 --sdk-root /path/to/sdk-v2.23.0
git -C /path/to/MaiBot-v1.5.1 apply --check /path/to/maibot_battlenet/tools/host-webui-downloads.patch
python -m ruff check --select F
python -m compileall -q .
git diff --check
```
