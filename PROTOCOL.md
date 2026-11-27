# 协议移植说明

参考输入：用户提供的 Athena `0.1.0-release-v23-20261124.apk`，SHA-256 为 `c05388920e77ecc25ee6acbf992bb0ecef69f8421db62d6a0c24ce1a24a0e5bf`。

独立 Python 实现仅参考观察到的帧、字段和调用顺序；不打包原 APK、反编译 Java 或资源。Athena 的完整源码许可与公开仓库尚未确认；本地实现的 MIT 声明不覆盖原 APK。后续公开发布前应补充来源、作者与必要授权核实。

- TLS 连接 `cn.actual.battlenet.com.cn:1119`，使用系统 CA 和主机名校验。
- 帧：2 字节大端 header 长度、Protobuf header、body；body 最大 4 MiB。
- header 字段 1/2/3/5/6/11 分别为 service ID、method、token、body 长度、错误码和 fixed32 小端 service hash。
- 请求 token 匹配响应；service ID 254 是响应，其他通知先回空响应，再入队独立分发。
- Connect 导出监听器 ID/hash，Logon 声明 App/Mac/zhCN、17986、Battle.net/2.53.8.17986；这是 APK 的兼容配置，不是检测运行主机系统。
- AUTH `0x0decfc01`：1 登录、7 提交 ST；SESSION `0x7b37d770`：1 创建会话。
- 保存票据先放在 AUTH 1 的字段 12。该形式 RPC 失败时，参考 APK 的 TicketLogon/TicketVerification 状态机：断开并重新建连，普通 AUTH 1 后通过 AUTH 7 字段 1 提交同一票据。普通挑战也可触发保存票据验证，不能仅凭出现网页挑战就删除票据。
- FRIENDS `0x5869be8c`：1 订阅、5 读取；PRESENCE `0x138d200c`：3 订阅、5 查询。
- 0.2.5 FRIENDS 7 查询好友的好友，依据 APK `ja1.b` 的调用与低层字段（同时核对简化反编译控制流）：请求 uint64 字段 1 为目标好友账号，字段 2 为后续页游标；响应字段 1 为重复条目，每项字段 1 为账号 ID、字段 4 为可缺省 BattleTag，响应字段 2 为下页游标。最多 20 页，去重并排除当前登录账号（参考 `el2`）。插件另加 20 秒总时限和每页 5 秒时限，不能取得全部页时标记部分名单。接口返回的 RPC 错误直接展示为拒绝，不绕过服务端限制。不订阅这些间接好友的状态，也不写入自身好友缓存。
- 登录由官方页面交接；state、有效期、Origin、Host、路径及密文内容都校验。辅助程序不监听公网地址。
- Presence 的账号状态、活动游戏句柄与游戏在线属性共同判断游戏状态。部分更新缺少游戏信息不等于退出游戏；只有确认的相邻状态会生成通知。
- 0.2.0 不订阅或使用战网聊天服务，QQ 通知由 MaiBot 的 chat.open_session 和 send.text 能力完成。
- 不包含网易大神战绩、角色查询、群聊、多账号或图片文件传输。

这里使用的是从 APK 观察到的私有社交协议，不是公开 OAuth 游戏数据 API。字段和服务端政策变化都可能使实现失效；没有真实账号联调之前，不能据此认定可用。
