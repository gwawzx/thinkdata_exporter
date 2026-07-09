# ThinkingData 私有化 SQL 全量 CSV 导出器

该工具复用网页账号已有权限，自动完成：

1. 使用账号密码登录并取得短期 Bearer Token；
2. 通过网页端 WebSocket 协议执行 SQL；
3. 从查询响应中取得 `queryId`；
4. 创建全量 CSV 异步导出任务；
5. 通过 WebSocket 等待导出完成；
6. 根据 `taskId` 下载服务器生成的完整 CSV。

仅限在公司授权范围内使用。它不是官方 OpenAPI，平台升级后内部接口可能变化。长期生产使用优先申请只读服务账号或官方查询密钥。

## 1. 已确认的请求流程

```text
POST /v1/oauth/loginForToken
  Content-Type: application/x-www-form-urlencoded
  ↓
  data.oAuthLoginInfo.accessToken

WebSocket 发送 ["data", queryPayload, {"channel":"ta"}]
  ↓
  查询成功（result.data.queryId 是 Trino 查询号，仅用于追踪）

POST /v1/ta/taIde/sqlSearchDownloadAsync
  Authorization: Bearer <accessToken>
  Content-Type: multipart/form-data
  projectId=<项目ID>
  qp=<查询参数JSON字符串>
  reportId=<网页导出请求中的数字 reportId>
  ↓
  data.taskId

WebSocket 接收 ["task_info", {...}]
  status=async_running → async_ok

GET /v1/ta/auth/manage/task/taskFileDownload
  ?access_token=<accessToken>&projectId=<项目ID>&taskId=<taskId>
  ↓
  Content-Disposition: attachment; filename*=UTF-8''....csv
  ↓
  本地保存为 YYYYMMDD_HHMMSS_mmm.csv
```

SQL 页面响应中的 `rows` 可能只有 20,000 行预览；本工具下载的是异步任务生成的全量 CSV。

下载后的本地文件名默认使用保存时刻的时间戳，精确到毫秒，例如 `20260709_142315_128.csv`。如果同一毫秒内出现重名，会自动追加 `_1`、`_2` 等后缀，避免覆盖已有文件。

### 日期字段类型

TA 的 `$part_date` 在当前集群中是 `varchar`，而 Trino 的 `current_date` 是 `date`，不能直接比较。应显式转换：

```sql
WHERE p."$part_date" = CAST(current_date AS VARCHAR)
```

日期范围同理：

```sql
WHERE p."$part_date" BETWEEN '2026-07-01' AND CAST(current_date AS VARCHAR)
```

## 2. 安装

要求 Python 3.9 或更高版本。

```powershell
cd C:\path\to\thinkdata_csv_exporter
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item config.example.json config.json
```

## 3. 配置

编辑 `config.json`：

- `base_url`：平台 HTTPS 根地址；
- `project_id`：项目 ID；
- `ws_url`：开发者工具 Network → WS → Headers 中的 Request URL；当前环境路径末尾使用登录返回的 `accessToken`，请写成 `{access_token}` 占位符；
- `origin`：网页根地址；
- `login.username_field/password_field`：登录请求“载荷”中的真实字段名；当前版本为 `loginName` 与 `enPassword`；
- `login.username_env/password_env`：保存账号与明文密码的环境变量名；代码会在本地实时生成网页登录需要的 `enPassword`；
- `login.public_key_env/public_key_file/public_key`：网页登录 RSA 公钥来源，三选一，推荐使用环境变量或只读文件；
- `export.report_id`：下载按钮创建任务时 Payload 中的数字 `reportId`；它不是 WS 响应里的 Trino `queryId`；
- `login.extra_fields`：登录请求要求的其他固定字段。

当前环境中，WS 路径末尾和请求头里的 Bearer Token 是同一个登录令牌，配置中使用 `{access_token}`。程序每次登录后会自动替换为最新 token：

```json
"ws_url": "wss://ta.example.internal/v1/ta-websocket/query/{access_token}"
```

程序会把登录响应中的 Cookie 带入 WS 握手。若实际环境要求 WS 额外发送 Bearer Token，可将 `ws_send_authorization` 设为 `true`。

### `enPassword` 生成方式

网页登录提交的是前端加密后的 `enPassword`，不能直接把明文密码填入该字段。本项目现在只读取明文 `TA_PASSWORD`，然后使用配置中的 RSA 公钥在本地实时生成 `enPassword`。

当前实现使用常见的网页登录方式：

```text
RSA 公钥加密 + PKCS#1 v1.5 padding + Base64 输出
```

公钥配置方式任选一种：

```json
"public_key_env": "TA_RSA_PUBLIC_KEY"
```

或：

```json
"public_key_file": "C:\\path\\to\\ta_public_key.pem"
```

或直接写入配置：

```json
"public_key": "-----BEGIN PUBLIC KEY-----\\n...\\n-----END PUBLIC KEY-----"
```

推荐不要把公钥以外的任何敏感凭证写入配置。明文密码只通过环境变量或系统凭据管理器传入。

### 如何补齐尚未提供的配置

登录网页后打开开发者工具：

1. Network → WS → 选中连接 → Headers；
2. 如果 `Request URL` 末尾和 HTTP 请求头里的 `Authorization: bearer ...` 一致，将末尾替换为 `{access_token}` 后填入 `ws_url`；
3. 退出并重新登录，打开 `/v1/oauth/loginForToken` 的 Payload；
4. 将账号和密码对应的字段名填入配置；
5. 在前端源码中搜索 `enPassword`、`JSEncrypt`、`setPublicKey`、`publicKey` 或 `encrypt(`，找到登录使用的 RSA 公钥；
6. 其余表单字段放入 `extra_fields`。

不要把真实密码、Token 或 Cookie 写入 `config.json`。

### 从打包后的 JS 中定位公钥

如果登录页只有压缩后的 `umi.*.js`，可以在该文件里搜索：

```text
setPublicKey
default_key_size
enPassword
```

常见代码形态如下：

```js
var publicKey = "MIGfMA0GCSqGSIb3DQEBAQUAA4GN..."
encryptor.setPublicKey(publicKey)
var enPassword = encryptor.encrypt(password)
```

把这段以 `MIGf...` 开头的 Base64 公钥填入 `TA_RSA_PUBLIC_KEY` 即可；程序会自动补 PEM 头尾。不要把真实账号密码、Token、Cookie 写进源码或提交到仓库。

## 4. 运行

凭证通过环境变量传入：

```powershell
$env:TA_USERNAME = "你的账号"
$env:TA_PASSWORD = "你的明文密码；不要写入文件"
$env:TA_RSA_PUBLIC_KEY = "-----BEGIN PUBLIC KEY-----`n...`n-----END PUBLIC KEY-----"
python .\thinkdata_exporter.py --config .\config.json --sql-file .\example.sql
```

直接传 SQL：

```powershell
python .\thinkdata_exporter.py --config .\config.json --sql "SELECT 1"
```

从管道读取：

```powershell
Get-Content .\example.sql -Raw | python .\thinkdata_exporter.py --sql-file -
```

默认文件保存至 `downloads/`，也可以指定：

```powershell
python .\thinkdata_exporter.py --sql-file .\example.sql --output-dir D:\ta_exports
```

程序标准输出的最后一行是下载文件的绝对路径，可供调度脚本使用。

默认文件名格式为：

```text
YYYYMMDD_HHMMSS_mmm.csv
```

## 5. Windows 定时任务

建议创建一个只允许当前用户读取的 PowerShell 启动脚本，并从 Windows 凭据管理器或公司密钥系统取密码。不要将密码明文保存在任务参数、源码或 Git 中。

任务操作示例：

```text
程序：C:\path\to\.venv\Scripts\python.exe
参数：C:\path\to\thinkdata_exporter.py --config C:\path\to\config.json --sql-file C:\path\to\query.sql --output-dir D:\ta_exports
起始目录：C:\path\to\thinkdata_csv_exporter
```

## 6. 故障排查

### 登录返回 200，但找不到 Token

默认读取：

```text
data.oAuthLoginInfo.accessToken
```

若实际结构不同，在配置中指定：

```json
"access_token_path": "实际.字段.路径"
```

### WebSocket 401/403

- 确认 WS URL 是否包含动态 Token；
- 确认 `origin` 与网页地址一致；
- 对比浏览器 WS 握手是否还有额外请求头，并填入 `ws_headers`；
- 如果需要登录 Cookie、SSO、验证码或动态签名，应改用浏览器自动化，不要绕过安全机制。

### SQL 成功但没有 queryId

保存脱敏后的 WS 完成帧，确认 `queryId` 实际路径。当前实现依据已抓取响应使用 `result.data.queryId`。

### 导出任务一直不完成

- 确认创建任务和查询使用同一登录会话；
- 确认 WebSocket 保持连接；
- 检查是否收到同一 `taskId` 的 `task_info`；
- 增大 `timeouts.export_seconds`。

### 下载文件为空或返回 JSON

检查 HTTP 状态和响应头。真正的文件响应应包含 `Content-Disposition: attachment`。Token 失效时重新运行即可，程序每次都会重新登录。

## 7. 安全注意事项

- 截图前遮盖 `Authorization`、`access_token`、Cookie、密码和内部 SQL；
- 不在日志中打印 Token；
- `.gitignore` 已排除 `config.json` 和下载目录；
- 建议使用只读账号，并限制其项目与数据权限；
- 高频执行可能增加集群负载，应设置合理调度频率；
- 若公司禁止自动化调用网页内部接口，应停止使用并申请官方权限。

## 8. 离线测试

```powershell
python -m unittest discover -s tests -v
```

测试只验证协议解析与文件名处理，不会连接公司平台。
