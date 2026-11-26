# 国服战网 MaiBot 插件 0.2.0（实验版）

查看国服战网好友、战网在线状态和游戏状态，并将指定好友的状态变动推送到 QQ 私聊或群聊。管理页提供官方登录交接、加密登录凭证 JSON 导出和导入。分类为“游戏”，带战网图标。

本版已移除战网聊天、消息发送、聊天历史及自动回复。查询默认开放，可配置用户和群黑名单。状态通知只推送管理页中主动勾选的好友，默认全部不勾选。

协议参考用户提供的 Athena APK 中可观察到的行为，使用独立 Python 实现。真实服务兼容性仍需账号试用；本地测试范围见 [VALIDATION.md](VALIDATION.md)。

## 安装与更新

- 已核对 MaiBot **1.4.8** 和插件 SDK **2.23.0**，manifest 声明这两个精确版本。
- MaiBot Python Runner 需要 `cryptography>=50,<51`，运行环境需支持对应依赖。
- MaiBot 需能访问 `cn.actual.battlenet.com.cn:1119`，系统时间和 CA 证书应正确。
- 数据目录使用宿主提供的 `ctx.paths.data_dir`，应持久保存。插件不依赖特定设备型号或 Docker 启动方式。

首次安装：解压 `maibot_battlenet-0.2.0.zip`，把顶层 `maibot_battlenet` 文件夹放入当前实例的 `plugins/` 目录，确保 `_manifest.json` 直接位于插件目录下。插件管理器安装的目录可能叫 `local_battlenet`，两种目录名均支持。安装声明的依赖，加载插件，在 WebUI 侧栏打开“战网管理”。

更新：先停用插件，把新版文件覆盖到**原插件目录**，保留原配置和数据目录，随后重新加载。不要同时保留两份 ID 为 `local.battlenet` 的插件。配置版本保持 `1.0.0`，旧版聊天和查询白名单配置不再使用。

0.2.0 修复重启后的登录恢复：保存账号信息及上次连接意图，重载时读取同一份加密票据；服务器不支持携带票据的登录请求时，重新建连并单独验证原票据。普通网络错误和第一次登录请求失败不会删除票据。**若旧版已删除票据，新版无法重建它，需要重新官方登录一次或导入此前备份。**

## 登录时分清两个环境

| 环境 | 执行的工作 |
| --- | --- |
| MaiBot 环境 | 运行插件，连接战网，产生登录请求，接收结果，保存票据并持续读取好友状态 |
| 电脑本地环境 | 运行 `login_helper.py`，打开浏览器，由你完成官方登录，生成结果文件 |

在电脑浏览器打开 MaiBot WebUI，操作的仍然是 MaiBot 环境中的插件。辅助程序在电脑 PowerShell 中运行，`127.0.0.1` 回调也位于这台电脑。不要在远端 MaiBot 容器里执行电脑辅助命令。

电脑准备只做一次：安装 Python 3.11 或以上，将 ZIP 另解压一份到电脑，在包含 `login_helper.py` 的目录打开 PowerShell：

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-helper.txt
```

**不强制安装 Chromium。** 初始登录页默认用 Playwright 打开已有 Edge / Chrome 的临时会话并处理跳转；已到官方交接页时可打开系统默认浏览器。辅助程序需要读取交接结果，所以单纯手动打开初始网址不能替代完整流程。MaiBot 环境不用安装 Playwright 或浏览器。

首次登录或凭证失效时，管理页按三个步骤显示：

1. **MaiBot 管理页：获取请求。** 点击“连接战网”，页面自动检查状态。出现“等待官方网页登录”后，点击“生成登录请求 JSON”，将 `bnet-login-request.json` 保存到电脑上的辅助程序目录。
2. **电脑本地：完成登录。** 在该目录执行下面的命令，按弹出的官方网页完成登录、验证码或二次认证，等待程序生成 `bnet-login-result.json`。
3. **MaiBot 管理页：导入结果。** 选择电脑上的结果文件，点击“导入登录结果”。页面自动检查战网确认结果，显示“已连接”后即可查看好友。

```powershell
.\.venv\Scripts\python.exe login_helper.py bnet-login-request.json --output bnet-login-result.json
```

请求约四分钟过期；过期、连接更换或结果不属于当前请求时，重新连接并生成新请求。文件不用手工复制到 MaiBot 插件目录，管理页会提交结果。辅助程序依赖应提前准备，成功后可关闭辅助程序。

### JSON 保存与宿主下载限制

管理页生成 JSON 后提供保存链接，也保留查看和复制入口；导入可以直接选文件。MaiBot 1.4.8 的插件 iframe 没有 `allow-downloads` 权限，**原版宿主下直接点击链接可能被浏览器拦截**。可尝试右键“链接另存为”或手机长按；仍被禁止时，用备用入口复制到 UTF-8 JSON 文件。

需要可靠的一键下载时，安装包附带仅为本插件增加下载权限的宿主补丁 `tools/host-webui-downloads.patch`。在 MaiBot **1.4.8 源码目录**检查并应用，然后按宿主文档重新构建、部署 Dashboard：

```text
git apply --check /path/to/plugin/tools/host-webui-downloads.patch
git apply /path/to/plugin/tools/host-webui-downloads.patch
```

仅更新插件 ZIP 不会修改宿主 iframe 权限。已在原版 sandbox 验证文件选择及备用入口，并在加上此权限的 sandbox 验证请求和备份的实际点击下载。

### 日常连接与重启

成功登录后票据保存在 MaiBot 数据目录。连接中的插件重载或 MaiBot 重启会恢复连接；以前的安装只要还有票据，也会尝试恢复。主动点击“断开连接”保留票据并记住断开状态，重启后保持断开，下次点击“连接战网”即可恢复。

“退出账号”删除票据。认证验证被拒绝或票据无法解密时，页面提示重新登录，并根据配置通知管理员。下一次点击连接会发起新的官方登录，不会反复使用已被拒绝的票据。网络掉线自动重试，不触发凭证失效通知。

## 登录凭证 JSON 备份

- **导出：** 在“登录凭证备份”填写 8～128 字符的备份密码，生成并保存 `bnet-credentials.json`。票据和账号信息加密保存，不导出本机加密密钥。
- **导入：** 选择备份并输入同一密码，确认替换。校验成功后断开当前连接并保存新票据；点击“连接战网”由服务器验证有效性。密码错误或文件损坏不会替换原凭据。
- 备份不包含黑名单、通知配置或勾选好友，也不会延长票据有效期。密码丢失后需重新登录。

| 文件 | 用途 | 导入位置 |
| --- | --- | --- |
| `bnet-login-request.json` | 本次官方认证请求，约四分钟有效 | 电脑辅助程序 |
| `bnet-login-result.json` | 本次官方登录结果，仅供对应请求使用 | 管理页第 3 步 |
| `bnet-credentials.json` | 密码加密的已保存登录凭证备份 | 管理页“登录凭证备份” |

## 好友状态通知

先在插件配置填写接收目标，再在“战网管理”好友列表勾选“推送”。**默认不勾选任何好友；未勾选好友或未配置接收目标时不推送。** 勾选即时保存，按战网账号隔离，重启保留。

| 配置 | 内容 |
| --- | --- |
| 战网通知接收白名单 | 接收战网上线和离线通知的私聊 / 群聊 |
| 游戏通知接收白名单 | 接收进入游戏和退出游戏通知的私聊 / 群聊 |
| 战网上线 / 离线通知 | 分别控制这两类事件 |
| 游戏上线 / 离线通知 | 分别控制这两类事件 |
| 管理员 QQ | 连接 / 断开命令的管理员，也是凭证失效提醒接收人 |
| 凭证失效通知管理员 | 默认开启；需先填写管理员 QQ |

格式：`qq:123456` 为私聊，`qqgroup:987654` 为群聊；同一项可用空格、逗号或分号分隔。管理员只接受 `qq:123456`。配置字段示例：

```json
{
  "access": {
    "admin_ids": ["qq:123456"],
    "query_blacklist": ["qq:111111", "qqgroup:222222"]
  },
  "notifications": {
    "bnet_targets": ["qq:123456", "qqgroup:987654"],
    "game_targets": ["qqgroup:987654"]
  }
}
```

这是字段示例，使用 WebUI 配置编辑器保存即可。通知使用 MaiBot 当前 QQ 适配器和发送能力，机器人需能向目标发送消息。

通知示例：`战网好友 Friend#9（Friend#9）：战网上线`、`战网好友 Friend#9（Friend#9）：进入游戏 · 魔兽世界`。首次读取及重连建立状态基线，不发送整份名单的上线通知；缓存、未知或未确认的游戏状态不推送。发送失败不自动重发。

后台刷新默认 60 秒，WebUI 打开时默认每分钟更新页面；服务器状态推送也会更新缓存。登录进行中页面约每三秒检查一次。旧配置已有的刷新间隔会保留，可自行改为 60 秒。

## 查询权限与命令

查询默认允许所有会话。黑名单为空时无需授权；`qq:123` 屏蔽某个用户，`qqgroup:123` 屏蔽整个群，命令和模型好友查询均检查。WebUI 管理权限由 MaiBot 控制。

所有命令兼容加或不加 `/`：

| 命令 | 权限 | 返回内容 |
| --- | --- | --- |
| `战网` / `战网 状态` | 默认公开，受黑名单限制 | 连接状态、BattleTag、好友数量 |
| `战网 好友` | 默认公开，受黑名单限制 | 可读的好友名单、在线状态和游戏；离线缓存有标记 |
| `战网 连接` | 配置中的管理员 QQ | 发起连接或官方登录，稍后查询状态 |
| `战网 断开` | 管理员 QQ | 断开并保留票据 |
| `战网 会话` | 管理员 QQ | 当前 MaiBot 会话 ID，供诊断使用 |

也可让模型调用 `battlenet_friends`，例如“查看我的战网好友”，实际调用取决于模型配置和回复策略。好友查询读取缓存；长名单会截断，完整名单可在管理页搜索、按状态筛选和刷新。

## 本地数据与开发

`credential.bin` 保存 AES-GCM 加密票据，默认密钥在同目录 `credential.key`，应同时保留。能读取整个数据目录的人也能解密票据。可选 `BNET_MASTER_KEY` 支持 base64 编码的 32 字节密钥，改变密钥会使旧票据无法解密。

`cache.sqlite3` 保存账号、好友缓存、连接意图和通知选择，缓存不加密。旧聊天表不再读写，更新不会主动删除旧表。退出删除票据并清空内存账号及好友，按账号保存的缓存和勾选仍保留。

```text
python tools/check_compat.py --host-root /path/to/MaiBot-v1.4.8 --sdk-root /path/to/sdk-v2.23.0 --run-tests
python tools/check_host_loader.py --host-root /path/to/MaiBot-v1.4.8 --sdk-root /path/to/sdk-v2.23.0
python tools/check_webui.py --host-root /path/to/MaiBot-v1.4.8 --sdk-root /path/to/sdk-v2.23.0 --browser /path/to/chromium --screenshots /path/to/qa
python tools/package_plugin.py
```

协议来源见 [PROTOCOL.md](PROTOCOL.md)，测试边界见 [VALIDATION.md](VALIDATION.md)。安装包由干净 Git 提交构建，不含 APK、反编译文件、虚拟环境、浏览器或账号凭据。暂无远程仓库；manifest 中 `http://localhost/local.battlenet` 是本地项目标识。

官方依据：[MaiBot 1.4.8](https://github.com/Mai-with-u/MaiBot/tree/v1.4.8)、[SDK 2.23.0](https://github.com/Mai-with-u/maibot-plugin-sdk/tree/v2.23.0)。
