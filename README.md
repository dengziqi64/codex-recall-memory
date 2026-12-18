# codex-换号记忆快捷（拾忆 · ChatGPT / Codex 跨账号云端记忆库）

[部署与换号使用指南](GUIDE.md) · 首次搭建、同机换号、换新电脑重连

> 本仓库为**通用空白分享版**，不包含任何个人数据、密钥或线上绑定。每位使用者都部署在**自己的免费 Cloudflare 账号**下，数据 100% 独立私密、零第三方依赖。

### 朋友 5 分钟快速拥有自己的库

**懒人一键法（推荐）**：下载本仓库 ZIP 解压（或 `git clone`），把文件夹交给你的 Codex，直接发这句话：
> 「帮我按 README 把这个拾忆记忆库部署到我自己的 Cloudflare 免费账号（帮我建一个 `recall-db` D1 数据库、填入 `wrangler.toml`、生成 48 位随机密钥并设置 `MEMORY_API_KEY`，然后 `npx wrangler deploy` 并验收 `/health`）。」

**手动 4 步（约 5 分钟，免费免绑卡）**：
1. 安装 Node.js 并注册一个免费 Cloudflare 账号，在项目目录打开终端运行 `npx wrangler login` 登录；
2. 创建你自己的云端数据库：`npx wrangler d1 create recall-db`，把终端输出的 `database_id` 填进 `wrangler.toml`（替换 `REPLACE_WITH_YOUR_D1_DATABASE_ID`）；
3. 设置你自己的访问密钥：`npx wrangler secret put MEMORY_API_KEY`（任意 32 位以上无空格随机字符，务必妥善保存）；
4. 执行部署：`npx wrangler deploy`，打开生成的 `https://recall-memory.<你的子域>.workers.dev`，登录即可在电脑与手机上跨账号秒级同步记忆。

**双击 [开始使用.html](开始使用.html)**，可以离线复制换号画像、生成密钥和连接配置，也可以测试自己部署的服务。控制台需通过服务地址打开。

拾忆把你主动保存的资料放在独立数据库里。换 ChatGPT 账号或停订后，只要仍能访问库或备份，资料就能带走。它无法找回从未导出的聊天、直接读取 ChatGPT 内置记忆，或接管每个普通对话。请把重要进度及时写入库，定期另存备份。

## 选一条能立即使用的路径

| 场景 | 现在做什么 | 后续如何更新 |
| --- | --- | --- |
| 换个人号、临时号 | 复制 [核心画像](pack/custom-instructions.txt) 到新账号的自定义指令，或在控制台「接力」一键生成开场包 | 把 [脱敏档案](pack/MEMORY_FOR_GPT.md) 或开场包发给新对话，结束时用「接力」快捷批量入库 |
| Windows 本机 | 运行 `python -B local.py serve`，打开本机控制台 | 保存在本目录的 SQLite，可离线使用，也可用 `sync-up` / `sync-down` 与云端双向同步 |
| 手机浏览器（Android / iOS，支持 PWA） | 部署后访问自己的 HTTPS 根地址，可点「添加到主屏幕」像 App 一样使用 | 在控制台直接检索、编辑、查看画像历史，或通过「接力」复制开场包给 ChatGPT App |
| Android ChatGPT App | 在手机控制台「接力」一键复制开场记忆包粘贴进 App，或设置自定义指令 | 结束前发送增量提取口令，复制 ChatGPT 返回的 JSON 回控制台「接力 → Quick Capture」批量预览入库 |
| 支持自定义 MCP 的 ChatGPT 网页工作区 | 开启 OAuth，连接自己的 `/mcp`，选择工具并使用 [助手指令](pack/gpt-instructions.txt) | 模型可调用读写工具，平台权限、确认步骤和实际选用的工具决定结果 |
| 本地支持远程 MCP 的客户端 | 连接 `/mcp`，使用环境变量传入 Bearer 密钥 | 与同一服务的浏览器控制台共享资料 |

**换号前先确认进度已经保存。** 首次配置、上传档案、授权和恢复完整记忆需要额外时间。设置保存在对应账号中，换号后要重新设置。旧账号不可用时只能接续已保存的内容。普通账号不会因为访问过控制台，就自动获得后台工具权限。

## 日常使用速查

| 想做什么 | 发给已连接拾忆的助手 |
| --- | --- |
| 换号继续 | 换号了。只读核对我的画像、置顶和全部活跃记忆。告诉我最近进度和缺项，先不执行旧任务。 |
| 检查同步 | 检查一下拾忆。只读查找【主题】，告诉我云端最后更新时间、已保存的结论和缺少的内容。 |
| 保存进度 | 请把【已确认的结论和下一步】更新到拾忆。先查同一主题，有变化才写，写完回读确认。 |

只有助手已连接并获授权时，才能直接查库或写入。手动粘贴开场包只给当前对话补充背景。日常保存单条进展无需启用后台同步。

### 换号验收

启动摘要若显示「节选」，按 ID、正文前缀和更新时间回查全文。分页按唯一 ID 计数，重复页、提前空页或版本变化时重新核对。

记忆、技能和网站分开验收。记忆可读不代表技能已安装。私有项目登录后核对源码，网页能否公开访问另测，保留原可见性。

## 换号与备份

换号前请打开已连接的拾忆控制台。网站仍使用原有地址和登录方式。

- 先分清三种导出：「换号包」是明文 Markdown，用于完整迁移核心画像与全部活跃记忆；「开场包」（接力页）是明文，按置顶/近期/全部与关键词筛选给新对话提供背景；「加密备份」（`.rclbak`）用独立口令本地加密，用于保留全部记忆、历史版本、归档、附件与加密原文。三者都不会自动同步全部聊天。
- 在记忆库点「一键换号」会先展示范围摘要并确认，或在「换号」先预览。每次下载和复制都先核对最新 `digest` 与已预览版本是否一致；若预览后记忆有更新会暂停导出并刷新预览，需核对新版后再次点击；读取失败时保留旧预览并提供重试。只需恢复技能时可单独下载原格式 `SKILL.md`。
- 「检查换号包」在本机校验文件，再对照同一库的最新快照。文件内容不会上传。完整性校验不能证明文件来源。请仅接收可信文件。新账号可另用「核对新账号的工具与授权」生成回执，回执只报告目标端自查结果，工具授权无法随文件转移。
- 「只读自检」并发发起 5 个只读 GET 比较画像、置顶、归档和活跃总数。指南另检查 MCP 初始化、工具清单和只读画像，均不创建测试记忆。另可点「归档体检」只读核对对话分段编号、普通附件与加密原文关联（不下载附件内容，也不能证明原始对话末尾完整）；复制整段归档对话按对话编号精确筛选。
- 「接力」的快捷批量入库（Quick Capture）使用只读 `POST /api/lookup` 按索引分批查重（每批最多 100 个标识）。有 `key` 的条目仅发送规范化 `key`；无 `key` 的条目仅在手动点击「解析预览」或「应用修改」时发送规范化正文查重，预览不会写入记录。
- 「加密备份」另设至少 10 字符的独立口令，在浏览器本地生成 `.rclbak`。小文件共享最多 3 个并发分片请求，较大文件单独读取，网络异常、超时或服务端 5xx 最多自动重试 2 次；写入顺序与 `RCLBAK01` 格式保持不变。包含当前画像和历史、活跃和归档、记忆历史、附件关联及被引用的文件。按 SHA-256 去重，不包含授权、口令、无关联的孤立文件或未入库的聊天。原有附件密钥和原文口令仍需保留。
- 「本地恢复」也可从登录页离线使用，同样在 15 分钟无操作或切到后台满 5 分钟后自动关闭并清除口令、文件引用与明文；默认核验全部内容，也可勾选「先恢复文字」（此时明确显示「附件尚未核验」），待点击「继续核验全部附件」通过后再提取附件与加密原文。仅当在本次会话重新打开同一 `.rclbak` 文件且全部核验通过时，备份状态才会标记为「已回读核验」。恢复到独立副本，绝不自动调用导入。浏览器支持时可一次提取到全新目录。文字分卷和可读副本为明文，`recall-attachments.json` 按 `memory_id` 与 `media/<sha256>.bin` 保留关联，单独导入文字不会向云端上传附件。
- 备份格式 `RCLBAK01` 的 40 字节头包含标记、PBKDF2-SHA256 迭代数、随机盐、IV 前缀和元数据长度。每个 512 KiB 分段用 AES-256-GCM 与整个头作为附加认证数据。恢复按顺序检查所有分段、长度与文件摘要。支持 `showSaveFilePicker` 的服务页面可分段写盘，其他浏览器使用 Blob 下载，大库建议用桌面端。每个文件读取时仍需要容纳该文件的内存。

### 本机先试一次

在此目录打开 PowerShell。Python 3.10 或更新版本即可，本地服务和同步工具只用标准库。

```powershell
python -B local.py serve
```

1. 保持终端开启，打开 [本机控制台](http://127.0.0.1:8787/)。将终端本次显示的密钥填入登录框。若已设置 `MEMORY_API_KEY`，直接使用它，终端不会回显。
2. 在空库点「导入」，选 [pack/seed.json](pack/seed.json)。这份可审阅的样例含 1 份画像和 6 条通用示例记忆。已有完整备份时，优先导入备份。
3. 搜索“学”“学习”“英语”“复盘”“计算机”或 `Python`。编辑任意测试记录后从「历史」查看旧版。「归档」可恢复。
4. 在指南「连接测试」中选本机地址，填入同一个测试密钥。核对目标后运行六项只读检查。检查不涉及新增、修改或归档记录。
5. 按 `Ctrl+C` 结束。本机库在 `private/local.sqlite3`。下次运行，未指定密钥时会产生新密钥，旧数据仍在。端口冲突可用 `python -B local.py serve --port 8790`。

`127.0.0.1` 只指向当前设备。手机上的同一地址会指向手机，云端 ChatGPT 也无法直接读取电脑硬盘。仿真只绑定电脑回环地址，不开放局域网。**本机库和云端库独立**，不会互相静默复制。可以导出本机 JSON，审阅后在自己的云端空库导入。

## 部署自己的云端库

服务使用 Cloudflare Workers 和 D1，运行时没有第三方包。部署需要自己的 Cloudflare 账号、受支持的 Node.js 和 npm。首次运行 `npx` 会按提示下载 Wrangler。开始前确认账号使用 Free 计划，且 `recall-memory` 与 `recall-db` 没有被其他项目占用。若已占用，请修改 `wrangler.toml` 的名称，并同步调整建库命令。

1. 在项目根目录登录本人账户。

   ```powershell
   npx wrangler login
   ```

2. 创建数据库。若询问是否自动改配置，选否。将输出的 `database_id` 填入 [wrangler.toml](wrangler.toml) 的占位位置，保留 `binding = "DB"`。已有专用库可以使用其 ID。

   ```powershell
   npx wrangler d1 create recall-db
   ```

3. 先部署。成功后在指南生成 256 位密钥，存入密码管理器，再运行第二条命令，按提示粘贴，勿放入代码、命令行参数或聊天。

   ```powershell
   npx wrangler deploy
   npx wrangler secret put MEMORY_API_KEY
   ```

将实际的 `https://…workers.dev` 根地址填入指南。先打开控制台导入审阅过的资料，再运行「连接测试」。没有合格密钥时，私有请求返回 503。首次通过鉴权的数据库请求自动执行 [schema.sql](schema.sql)。页面和 Schema 直接随 Worker 打包，部署不会主动上传 `private/`、换号包或种子数据。

Cloudflare 当前的 [Workers Free](https://developers.cloudflare.com/workers/platform/pricing/) 每日包含 10 万次请求，每次 CPU 时间有限。[D1 Free](https://developers.cloudflare.com/d1/platform/pricing/) 每日读 500 万行、写 10 万行，账号存储合计 5 GB。检索可能扫描多行，历史版本也占容量。免费额度、区域连通性和政策可能变化，无法承诺无限量或永久在线。不要为了测试开启付费套餐。

## 接入 GPT 和其他工具

### 网页端自定义 MCP

按 [OpenAI 自定义 MCP 说明](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)，完整接入面向有权限的 Business、Enterprise 或 Edu 网页工作区。管理员配置和功能开放情况以实际入口为准。请先核实工作区能否处理私人资料。不要向团队发布私人库。

1. 在 [交互指南](开始使用.html#connect) 输入实际域名，将生成的 `OAUTH_ORIGIN` 替换到 `wrangler.toml` 的 `[vars]`，必须是当前 HTTPS 源，不含路径和末尾斜杠。再次运行 `npx wrangler deploy`。留空会关闭 OAuth。本机仿真只支持固定密钥。
2. 网页端在插件管理中添加自定义 MCP 服务器，地址为根地址加 `/mcp`。选择 OAuth 动态客户注册（DCR）、公共客户端、PKCE S256。仅接受 [OpenAI 指定的稳定回调](https://developers.openai.com/plugins/build/auth) `https://chatgpt.com/connector_platform_oauth_redirect`；`resource` 参数可省略，传入时规范化末尾斜杠后必须匹配自己的 `/mcp`。如工作区给出其他回调或要求其他认证方式，保持鉴权，使用控制台接力。
3. 只在自己刚发起的授权流程和自己的 Worker 域名输入库密钥。核对授权范围。读取需要 `memory.read`，写入另需 `memory.write`，后台续期需要 `offline_access`。访问令牌有效 1 小时，续期令牌 30 天且使用后轮换。授权令牌只可调用 MCP。密钥轮换会同时使原有授权和动态客户端失效，需重新添加。
4. 选用已连接的工具，将 [助手指令](pack/gpt-instructions.txt) 放入适用的指令区域。在测试对话中提出“按我的目标安排一次英语复习”，查看工具记录里是否真的调用了 `bootstrap`。再明确一条可删除的测试偏好，确认调用 `saveMemory`，然后在控制台查重。授权确认不可跳过。

### 仍有权限的旧版 Actions

[OpenAI 的说明](https://help.openai.com/en/articles/8554397-creating-and-editing-gpts)显示，个人账号已不能新建 Custom GPT，标准退役日为 2026 年 12 月 11 日。部分获准延期工作区可延至 2027 年 2 月 28 日，延期不保证拥有创建权限。

仅在仍可编辑时，将 `https://你的域名/openapi.json` 按 URL 导入，或从指南复制替换好域名的 [OpenAPI 3.1.0 模板](pack/openapi.json)。认证选择 API Key 和 Bearer。隐私政策地址为根地址加 `/privacy`。使用 [助手指令](pack/gpt-instructions.txt)，保持「仅自己」。公开隐私政策无法保证通过平台审核，也不会隔离不同访客。**有链接的人可能借同一授权读取或修改你的整个库。**

### Codex 连接设置

仅对支持 [Streamable HTTP](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) 与自定义 Bearer 请求头的客户端使用。Codex 可从指南复制下列独立配置。把示例域名换成自己的，密钥通过客户端进程环境或安全凭证管理器提供。只向自己信任的客户端提供访问权限，不要把变量名当作密钥原文。

```toml
[mcp_servers.recall]
url = "https://recall-memory.example.workers.dev/mcp"
bearer_token_env_var = "MEMORY_API_KEY"
```

此工程不修改任何客户端配置，不接管已有的本机记忆工具。新账号、新设备需要重新授权到同一服务。

## 独立模式与可选同步

本机控制台默认独立运行，不会自动读取其他应用的记忆文件。常规换号只需连接自己的拾忆实例。公开仓库中的示例内容用于演示，请把个人数据、配置和备份放在仓库之外。

如需连接自建的兼容记忆服务，启动本机控制台时用 `--local-url` 明确指定带端口的 HTTP 回环地址。仅当服务支持 `/remember`、`/search/memory` 和 `/get_full` 时使用此功能。先选择目录、方向和云端共享标签，预览差异后再确认范围。授权和启动后台是两个独立步骤。

- 本地文件同时需要获准目录和明确的共享标记，例如 Markdown 文件头中的 `sync: allow`。未标记、私密或标记有冲突的记录不会自动上传。来源按目录和标记判断，不验证写入者的身份。
- 云端仅同步带指定共享标签的活跃记忆。未勾选的历史记录默认不补传。目录或预览内容发生变化时需重新确认。
- 支持暂停、撤销、失败重试和冲突对比。已有记录在仅支持追加的服务上更新时需要手动确认。运行 `python -B -m sync.daemon --help` 查看独立后台命令。
- 下方 `sync-up` 与 `sync-down` 是单独的整库合并工具，不受上述逐条筛选规则限制。使用前请备份并核对目标库。

## 脱敏、推送、双向同步和备份

```powershell
python -B local.py sanitize --source "./private/MEMORY.md"
python -B local.py push --source "./private/MEMORY.md" --url https://recall-memory.example.workers.dev
python -B local.py pull --url https://recall-memory.example.workers.dev
python -B local.py sync-up --url https://recall-memory.example.workers.dev
python -B local.py sync-down --url https://recall-memory.example.workers.dev
```

- `sanitize` 和 `push` 均须通过 `--source "路径"` 指定 UTF-8 文件。输出在 `private/sanitized.json` 和 `private/sanitized.md`，已有同名文件时另存。它只匹配预先批准的关键词组并生成固定措辞，不复制任意原文。可能漏掉其他记忆或误判否定句，请人工复核。
- `push`、`pull`、`sync-up`、`sync-down` 默认直连，可加 `--proxy http://127.0.0.1:7897`。仅接受 HTTP 回环代理（主机为 `127.0.0.1` 或 `localhost`，端口 1–65535），访问本机服务始终直连，禁止重定向。
- `push` 重新生成白名单内容，显示准确目标及待发送内容，输入 `YES` 后才推送。它不发送原文、本机数据库或之前手改的文件。要推送自行整理的内容，请用控制台导入或下方 `sync-up`。未提供时间的种子不会覆盖库里已有的同一条记录。
- `pull` 从自己的服务拉取完整 JSON 和便于阅读的 Markdown，保存到 `private/backups/`，文件名含 UTC 时间。两种文件都含归档、画像历史和记忆历史，均为明文。恢复时优先在空库导入 JSON，确认画像、记录数和历史后再切换。
- `sync-up`（可选 `--db private/local.sqlite3`）读取本机 SQLite 完整库，预览画像字数、记忆数、画像历史与记忆历史条数，输入 `YES` 后按更新时间合并推送到云端；`sync-down` 会先在 `private/backups/` 留存远端完整快照，再把远端最新内容安全合并回本机 SQLite，实现电脑离线库与云端/手机端双向互通。
- 同步只允许 HTTPS 或本机回环 HTTP，拒绝跟随重定向。可通过环境变量提供密钥，未设置时会在终端隐藏输入。不要把整个项目连同 `private/` 上传到公共仓库或网盘。

## 接口速查

公开提供 `GET /`、`GET /privacy`、`GET /health`、`GET /openapi.json`、`GET /manifest.webmanifest`、`GET /icon.svg`、`GET /icon-192.png`、`GET /icon-512.png`（支持手机浏览器 PWA 添加到主屏幕）。健康检查只反映服务与密钥格式状态，需通过读取画像确认数据库。其他业务接口统一使用 `Authorization: Bearer <MEMORY_API_KEY>` 或 `X-API-Key`。密钥为 32 至 512 个无空格可打印 ASCII 字符。写请求使用 `application/json`。

| REST | MCP | 行为 |
| --- | --- | --- |
| `GET /api/bootstrap?topic=英语` | `bootstrap` | 画像、最多 10 条置顶、8 条最近、8 条话题相关，分组可交叉。长记忆先展示 1000 字节选 |
| `GET /api/memories?q=学习&limit=30&offset=0` | `searchMemories` | 搜索完整内容。加 `archived=1` 仅查归档（可配合 `transcript=chatlog_<16位十六进制>` 按归档对话编号精确筛选），控制台可追加 `pinned=1` 服务端筛选置顶分页，MCP 用布尔值且不改变参数契约。每页 1 至 100 条 |
| `POST /api/lookup` | 控制台 | 只读按 `dedupe` 索引批量查重（每批 1 至 100 个标识，跨活跃与归档，不含附件元数据） |
| `POST /api/memories` | `saveMemory` | 指定已有 `id` 编辑或恢复，未提供时按稳定 `key` 或规范化正文去重；支持 `expected_updated_at` 乐观锁防覆盖 |
| `DELETE /api/memories/{id}` | `deleteMemory` | 软归档，保留历史；支持 `?expected_updated_at=...` 乐观锁防并发覆盖 |
| `GET /api/memories/{id}/revisions` | 控制台或 REST | 修改前的记忆快照，按时间倒序 |
| `GET /api/profile` 和 `PUT /api/profile` | `getProfile`、`updateProfile` | 读取或替换核心画像，写入对象为 `{"content":"..."}`；修改自动留存旧版画像 |
| `GET /api/profile/revisions` | 控制台或 REST | 读取核心画像的历史版本，支持在控制台一键恢复 |
| `GET /api/handoff` | 控制台 | 同一事务中读取画像、全部活跃记忆与总数，保留正文原格式 |
| `GET /api/export?include_attachments=1` | 控制台 | 文字快照与附件关联表。加密备份按清单读取并核对文件 |
| `GET /api/export` 和 `POST /api/import` | 控制台或 REST | 文字备份和合并恢复，含归档、画像历史、记忆历史和画像，向下兼容不含 `profile_revisions` 的旧备份 |

保存示例

```json
{"key":"language-study","title":"复习习惯","content":"英语复习优先安排短时自测。","tags":["英语","学习"],"pinned":false}
```

检索对标题、正文和标签进行 NFKC 规范化、小写化与参数化子串匹配，支持单字、双字和长词。多词优先完整短语，其次匹配拆出的任一关键词，最多 8 个。开场话题还能反向匹配长度至少为 2 的标签。它不做向量推理、同义词推断或自动事实校正。关键事实沿用相同 `key`。遇到“节选”先检索原文再更新，以免遗漏。

记忆正文最多 12,000 字，画像 24,000 字，标题 160 字，标签最多 16 个、各 40 字。核心画像更新会自动将旧内容留存到 `profile_revisions`，可随时在控制台「核心画像 → 历史版本」一键回滚。历史触发器同时保护记忆编辑、归档和恢复。备份时间使用 UTC，精确到毫秒。按 ID 和规范化标识合并，只接受较新的记录。相同标识与不同显式 ID 冲突会拒绝导入，先分别备份、对照和消解冲突。导入结果只统计当前记忆数。

`POST /mcp` 支持 `initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`。使用无状态 JSON 响应，通知返回 202，客户端可声明 `Accept: application/json, text/event-stream`。支持 `2025-03-26`、`2025-06-18`、`2025-11-25`。无需常驻 SSE 连接。

## 安全与故障处理

- 单人库没有多用户分区。控制台只在当前页面内存使用密钥，不在网站存储区持久保存。明文库和备份依靠设备、账户与文件权限保护。请勿存入证件、账号密码、令牌、实名或未经授权的信息。工具结果只当资料处理。
- 云端 `ALLOWED_ORIGINS = "null,file://"` 允许本地文件指南在各浏览器的无来源或 `file://` 请求，仍须密钥。同源及不带 Origin 的客户端可直接请求。无需离线指南时可改为 `""`，额外可信来源用逗号分隔，不加路径。不要用通配符。浏览器可能另行限制本地文件联网。
- 401 检查密钥或授权，403 检查 Origin，409 先刷新并核对重复标识，413 缩小请求，503 检查 Secret 和 D1 绑定。若凭证泄露，立即重新生成并用 `npx wrangler secret put MEMORY_API_KEY` 轮换。
- 导入请求至多 8 MiB，其他写入至多 160 KiB。全量备份和导入面向个人小库，仍受 [D1 限制](https://developers.cloudflare.com/d1/platform/limits/) 及 Worker CPU、内存约束。大文件可按记忆 ID 分批，每批携带对应历史。模型工具有额外的载荷上限，检索可用较小的 `limit`，整库备份请用控制台或 `pull`。

## 复验

使用标准 Python 和 Node.js 24 以上版本。下面三条命令都在项目根目录执行（也可使用 `package.json` 里的 `npm run validate`、`npm run test:worker`、`npm run test:local`），不需要云账号或真实资料。

```powershell
python -B tests/validate.py
node tests/worker.test.mjs
python -B -m unittest discover -s tests -p test_local.py -v
```

若系统上的 `node` 指向其他应用自带的启动器，使用完整的 Node.js 可执行文件路径，例如 `& 'C:\Program Files\nodejs\node.exe' tests/worker.test.mjs`。静态检查也可追加 `--node` 指定路径。

Worker 测试加载实际模块，使用 Node.js 内置 SQLite 适配 D1 的 prepare 和 batch，执行真实 SQL、事务及历史触发器。Python 测试使用回环 HTTP 和磁盘 SQLite，并以合成文本验证脱敏推拉。它们无法替代真实 Cloudflare 账户部署、OpenAI 平台审核、手机网络或 Android 真机测试。
