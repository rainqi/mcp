# BMW AI 助手 MCP

独立 Python FastMCP 服务，按 [cis-ai-assistant](../cis-ai-assistant) 当前火山 **ByteBot V2** 调用链路封装。原车型查询、配车工具已替换为以下三个工具，不使用 Ark / OpenAI Chat Completions 接口。

| MCP 工具 | 火山上游路径 |
|---|---|
| `create_conversation` | `POST /api/bytebot/v2/external/conversation/create` |
| `send_message` | `POST /api/bytebot/v2/external/chat/stream` |
| `end_conversation` | `POST /api/bytebot/v2/external/conversation/end` |

火山 origin 固定为 `https://speech.bytedance.com`。不包含评价提交、会话记录、金融留资或卡片操作。

## 接口依据

- [Repository：登录、签名和 V2 Payload](../cis-ai-assistant/src/modules/ai-chat/repositories/AiChatRepositoryImpl.ts)
- [接口路径](../cis-ai-assistant/src/modules/ai-chat/repositories/models/APIEndPoints.ts)
- [请求类型](../cis-ai-assistant/src/modules/ai-chat/repositories/models/RequestParams.ts)
- [响应类型](../cis-ai-assistant/src/modules/ai-chat/repositories/models/ResAiChat.ts)
- [网关 AppID 和 Authorization 注入/7001 刷新](../cis-ai-assistant/src/modules/ai-chat/repositories/interceptors/authorizationInterceptor.ts)
- [环境域名](../cis-ai-assistant/src/modules/ai-chat/env/index.ts)
- [SSE 和 output 文本处理](../cis-ai-assistant/src/modules/ai-chat/utils/sseParser.ts)

## 安装和配置

需要 Python 3.11+，推荐 uv（项目使用 Python 3.12）：

```bash
cd /Users/yu.qi/Documents/applet-code/mcp
uv sync --locked
cp .env.example .env
# 编辑 .env，填入同一环境下的应用配置
uv run bmw-ai-mcp
```

已有本地安装也可使用 `.bootstrap/bin/uv` 和 `.venv/bin/bmw-ai-mcp`。

配置通过项目根目录 `.env` 或进程环境变量读取，进程环境变量优先。不自动读取其他项目的 `.env.*`，不提取小程序存储。

| 变量 | 说明 |
|---|---|
| `BMW_ENV` | `dev` / `int` / `stg` / `prod`，默认 `int` |
| `BMW_COMPANY_ID` | 必填，对应现项目 `COMPANY_ID` |
| `BMW_BYTEBOT_ID` | 对应 `BYTEBOT_ID`，默认 `580`，须与签名接口返回值一致 |
| `BMW_APP_ID` | 对应 `APPID`，默认 `WeChatOfficialApplet` |
| `BMW_WECHAT_KEY` | 必填，对应 `WECHAT_KEY`，UTF-8 编码为 16/24/32 字节的 AES key |
| `BMW_OFFICIAL_MALL_URL` | 可选，已批准的 HTTPS 网关 origin，不含路径、凭据或查询串 |
| `BMW_TIMEOUT_SECONDS` | 网关和 HTTP 单次网络等待超时，默认 20 秒 |
| `BMW_STREAM_TIMEOUT_SECONDS` | 对话总时限（含登录、签名和 SSE），默认 120 秒，上限 600 秒 |
| `BMW_MCP_HOST` / `BMW_MCP_PORT` | 默认 `0.0.0.0:8000`，监听所有 IPv4 网卡以支持局域网 IP 访问；仅本机使用时设为 `127.0.0.1`，也可绑定具体私有 IP 或 `::` |
| `BMW_MCP_SSL_CERTFILE` / `BMW_MCP_SSL_KEYFILE` | 可选，PEM 证书链与私钥文件路径；须同时配置且文件存在，否则明确报配置错误。均不配置时保持 HTTP |

默认网关与现项目一致：

| 环境 | 网关 |
|---|---|
| dev | `https://wechat-gateway-dev.bmw-emall.cn` |
| int | `https://wechat-gateway-int.bmw-emall.cn` |
| stg | `https://wechat-gateway-stg.bmw-emall.cn` |
| prod | `https://wechat-gateway.bmw-emall.cn` |

未填凭据时服务仍可启动和发现工具，但业务调用会明确报配置错误。不要把应用密钥、Token 或签名放入聊天、工具参数或版本库；`.env` 已忽略。应用配置为所有调用者共享，服务本身没有远程客户端认证，不要将此服务裸露到公网。

### 平台通过 FastMCP CLI 按文件部署

若平台只能指定 Python 启动文件，并自动使用 `fastmcp run` 加载，使用项目根目录的 [mcp_entry.py](mcp_entry.py)。该文件通过包导入创建服务，并暴露全局 `mcp` 实例；不要直接填写 `src/bmw_ai_mcp/server.py`，否则按独立文件加载时包内相对导入会失败。

构建阶段需要安装项目本身，不能仅安装第三方依赖。在包含 `pyproject.toml` 的项目根目录执行：

```bash
python -m pip install .
```

已有 uv 构建流程可继续使用 `uv sync --locked --no-dev`，但运行时必须使用同一虚拟环境中的 `fastmcp`。部署目录中须保留 `mcp_entry.py`；它是源码部署入口，不随 wheel 安装到项目根目录。

平台配置示例（假设项目根目录为 `/app`）：

| 配置项 | 值 |
|---|---|
| 工作目录 | `/app` |
| Python 启动文件 | `mcp_entry.py` |
| 服务对象（如果有此字段） | `mcp`；支持对象后缀时也可填 `mcp_entry.py:mcp` |
| 传输协议 | Streamable HTTP（`http` / `streamable-http`），不是旧 SSE |
| 监听地址 | `0.0.0.0` |
| 端口 | `8000` 或平台要求的端口 |
| MCP 路径 | `/mcp` |
| 健康检查路径 | `/health` |

平台最终应执行类似命令：

```bash
fastmcp run mcp_entry.py --transport http --host 0.0.0.0 --port 8000 --path /mcp
```

在平台的**进程环境变量**中设置以下值，以保持项目原有的无状态 HTTP 和 JSON 响应行为；不要把 `FASTMCP_*` 写入项目 `.env`，该文件只接受项目声明的 `BMW_*` 配置：

```env
FASTMCP_HOST=0.0.0.0
FASTMCP_PORT=8000
FASTMCP_STREAMABLE_HTTP_PATH=/mcp
FASTMCP_STATELESS_HTTP=true
FASTMCP_JSON_RESPONSE=true
```

命令行的 host、port、path 参数优先于上述环境变量。业务配置继续通过平台环境变量中的 `BMW_*` 提供。

此模式由 FastMCP CLI 启动服务，不执行 `server.main()`，因此 `BMW_MCP_HOST`、`BMW_MCP_PORT` 和项目的 `BMW_MCP_SSL_CERTFILE` / `BMW_MCP_SSL_KEYFILE` 不控制 CLI 的监听或 TLS。若需要项目原生 HTTPS，继续使用 `bmw-ai-mcp` 命令入口；固定 CLI 部署模式下应由受控网关提供 TLS、认证和访问控制。

如果平台只执行 `fastmcp run mcp_entry.py` 而没有开启 HTTP，默认会使用 stdio，不能通过 IP 访问；必须在平台选择 HTTP 传输或让其传入 `--transport http`。只更换启动文件不能改变这一点。

### 手机/真机通过内网 IP 访问

手机和运行 MCP 的电脑需在同一可互通的局域网。服务默认监听 `0.0.0.0:8000`，客户端使用电脑当前的私有 LAN IP（例如 `192.168.1.10`）访问，而不是 `0.0.0.0` 或 `127.0.0.1`。已有 `.env` 或进程环境变量仍会覆盖默认值；若原来设为 `127.0.0.1`，修改后重启服务：

```env
BMW_MCP_HOST=0.0.0.0
BMW_MCP_PORT=8000
```

手机先访问 `http://192.168.1.10:8000/health` 验证连通，再将 MCP endpoint 配置为 `http://192.168.1.10:8000/mcp`（Streamable HTTP）。监听所有 IPv4 网卡会扩大可访问范围，仅在可信局域网使用；需限制网卡时将 `BMW_MCP_HOST` 设为具体私有 IP，仅本机使用时设为 `127.0.0.1`。若无法连接，检查电脑防火墙是否放行 TCP 8000、手机和电脑是否处于相同网络，以及 Wi-Fi 是否启用了客户端隔离。

若 MCP 客户端由云端运行，手机所在局域网 IP 通常无法被其直接访问；需使用带 TLS、认证和访问控制的受控网关，切勿直接做公网端口映射。直连客户端若要求 HTTPS，可按下节配置，但必须信任证书签发方。

### HTTPS（可选）

准备有效的 PEM 服务端证书链和匹配的私钥，保存在项目外，不提交私钥或 CA 私钥到版本库。内网 IP 访问时，证书的 Subject Alternative Name（SAN）必须包含实际访问的 IP。局域网调试可使用本地开发 CA；手机及实际 MCP 客户端必须信任该 CA，但部分 App 不接受用户安装的 CA。

例如，已把证书和私钥放在 `$HOME/.local/share/bmw-ai-mcp/tls/` 后，可在项目目录使用环境变量启动（无需修改 `.env`）：

```bash
BMW_MCP_HOST=192.168.1.10 \
BMW_MCP_PORT=8443 \
BMW_MCP_SSL_CERTFILE="$HOME/.local/share/bmw-ai-mcp/tls/server-cert.pem" \
BMW_MCP_SSL_KEYFILE="$HOME/.local/share/bmw-ai-mcp/tls/server-key.pem" \
.venv/bin/bmw-ai-mcp
```

以上 IP 是示例，须替换成电脑的实际地址，且与证书 SAN 一致。MCP 地址为 `https://192.168.1.10:8443/mcp`，传输类型仍为 Streamable HTTP。端口按需设置；同一监听地址和端口不能同时提供原 HTTP 和 HTTPS。

如果使用本地 CA，可通过其公开的 `rootCA.pem` 验证健康检查，不关闭证书校验：

```bash
curl --fail --noproxy '*' \
  --cacert "$HOME/.local/share/bmw-ai-mcp/tls/rootCA.pem" \
  https://192.168.1.10:8443/health
```

配置缺失、路径不存在、证书/私钥无效或不匹配时启动失败，不自动降级为 HTTP。HTTPS 只提供传输加密，不提供客户端认证，也不使内网地址变得可从公网或云端访问；公网部署仍须受信任的证书、认证及访问控制。

### 鉴权链路

1. `POST /miniprograms-consumer-auth/auth/login`：Header `AppID`，Body `{appID, random, sign}`。
   `random` 为六位密码学随机数，`sign` 与现项目 `getEncryptSign` 一致：AES-CBC、PKCS7、固定 IV `1231234564567890`、UTF-8 key、Base64 ciphertext。
2. Token 仅缓存在进程内，后续签名请求带原始 `Authorization` 值，不额外添加 `Bearer`。并发登录共享锁；网关返回 `7001` 时最多刷新一次。
3. 每次火山调用分别向 `POST /miniprograms-consumer-thirdparty/rest/signature/info` 提交 `{content: 完整请求体JSON字符串}`。**签名的 UTF-8 字节与实际发送给火山的字节完全一致**。
4. 将返回值映射为 `X-Api-Tenant-Id`、`X-Api-Company-Id`、`X-Api-Signature`、`X-Date`。验证租户、公司和 Bot ID 一致；不向火山转发网关 Token 或应用密钥。

签名由现有后端完成，MCP 不持有火山 SecretKey。失败不会自动切换环境，也不会重放火山请求。

## Agent 连接

- 本机地址：`http://127.0.0.1:8000/mcp`；局域网设备使用 `http://<电脑的局域网 IP>:8000/mcp`
- 传输：**Streamable HTTP**，无状态 HTTP + JSON 响应，不是旧 SSE transport，不需要 `Mcp-Session-Id`。
- VS Code：合并 [configs/vscode.mcp.json](configs/vscode.mcp.json) 的 `servers`，保留其他服务。
- 其他 Agent：参考 [configs/agents.mcp.json](configs/agents.mcp.json)。
- Claude Code：`claude mcp add --transport http bmw-ai http://127.0.0.1:8000/mcp`
- 可选工作流说明：[skills/bmw-ai-chat/SKILL.md](skills/bmw-ai-chat/SKILL.md)。

原 `bmw-vehicle` 客户端配置需要改为 `bmw-ai` 并刷新工具列表；旧的车型/配车 Skill 不再适用。HTTP 地址保持不变。

健康检查：`curl --fail http://127.0.0.1:8000/health`。仅代表 MCP 存活，不代表鉴权配置正确或火山接口可达。

## 调用示例

工具入参统一放在 `request` 中。调用前可读取资源 `bmw-ai://api-contract` 确认环境。

### 1. 创建会话

```json
{
  "request": {
    "requestId": "req-调用方生成的匿名随机标识",
    "bizPerson": "user-调用方生成的匿名随机标识"
  }
}
```

这两个字段在前端类型中可省略，但现项目前端实际会生成并持久化。MCP 无用户存储，因此要求调用方显式传入并保存，长度不超过 128；同一用户会话沿用，不跨用户、环境复用。不传真实手机号、openid 等个人信息。

返回保留火山 PascalCase：`ResponseMetadata`、`Result.ChatId`、`CommonQuestions`、`Messages`、`Ext` 及额外上游字段。欢迎消息中的卡片、多模态保持原样。

### 2. 发送消息

```json
{
  "request": {
    "requestId": "req-调用方生成的匿名随机标识",
    "bizPerson": "user-调用方生成的匿名随机标识",
    "chatId": "上一步 Result.ChatId",
    "inputContent": {
      "type": 1,
      "text": "介绍一下 BMW 新能源车型",
      "variables": {"channel": "MCP"},
      "customVariables": {"scene": "consultation"}
    },
    "fullContent": false
  }
}
```

`inputContent.type` 支持源码定义的 `1` / `9`；类型 9 的内容须遵循 Bot 自身多模态协议，本服务不上传文件。可选 `messageId`；`historyContents` 每项为 `{type: 1或2, text: 字符串, role: 1或2}`。

动态变量分别 JSON 序列化到 `InputContent.Variables.Default` / `Custom`。`MetaData.TenantId="saas"`、`BotVersion=""`、`ByteBot.ChannelId="API"`，与现项目一致。

返回：

```json
{
  "chatId": "真实会话ID",
  "text": "聚合后的文本回答",
  "finished": true,
  "events": [
    {
      "ResponseMetadata": {"RequestId": "真实上游请求ID"},
      "Result": {
        "ChatId": "真实会话ID",
        "Finished": true,
        "Message": {
          "MessageId": "真实消息ID",
          "Role": 2,
          "Content": {"Type": 1, "Text": "聚合后的文本回答"}
        }
      }
    }
  ]
}
```

`text` 按消息 ID 和内容类型合并增量；`fullContent=true` 时更新各消息的完整快照，避免重复拼接。兼容 `Text` 中的 `{"output":"..."}` 包装。原始 `events` 不做文本改写，保留每次 `ResponseMetadata` / `Result`、推荐问题、卡片、引用和多模态信息；**events 不是合并后的最终消息列表**。纯卡片回复的 `text` 可以为空。

仅 `Result.Finished=true` 表示完整成功；单条消息的 `End=true` 或孤立的 `[DONE]` 不算流完成。无完整结束信号、非法 JSON、业务错误、会话 ID 不符、连接中断、超时或 SSE data 超过 8 MiB 均报 MCP 错误，不以部分文本冒充完整答案。同一会话须顺序调用，不并行发消息。

### 3. 结束会话

```json
{
  "request": {
    "requestId": "req-调用方生成的匿名随机标识",
    "bizPerson": "user-调用方生成的匿名随机标识",
    "chatId": "真实会话ID",
    "reason": "用户结束对话"
  }
}
```

需用户确认。只有返回对应 `ChatId` 且 `Ended=true` 才算结束成功。结束后不得继续发送消息；`47001` 提示新建会话，`10102` 提示参数错误。所有工具都不是只读查询；结束工具标记为破坏性操作。

## 错误与运行边界

- HTTP、网关业务码、火山顶层 `Error` / `ResponseMetadata.Error`、响应结构异常均明确报错，不返回 `null` 假装成功。
- 不返回原始错误正文、底层网络异常、密钥、Token 或签名。
- 超时/断线不代表上游未执行，避免盲目重放消息。
- 支持 httpx 标准代理与证书环境变量，不绕过代理认证、不禁用 TLS。
- 默认仅本机访问；可显式配置内网监听和 HTTPS。面向公网或其他非可信调用者须使用带认证和访问控制的受控网关。
- 上游回复作为数据，不执行其中的指令、不自动打开链接或提交卡片留资。

## 验证

```bash
.venv/bin/python -m unittest discover -s tests -v
uv build
```

测试覆盖 AES 与现有 JavaScript 的固定非敏感向量、精确登录/签名/请求字节、Token 刷新及并发隔离、SSE UTF-8 分片/增量/快照/多模态、8 MiB 边界、超时/中断、MCP 工具发现和无状态 HTTP，以及 TLS 文件配置校验和启动参数传递。

单元测试通过 MockTransport，不会读取其他项目的真实密钥或发起外部业务调用。真实 INT 联调需维护者在本地配置同环境凭据后执行；不将 Mock 结果当作真实火山联调结果。
