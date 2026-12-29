# YOLO 协作标注站

一个面向小团队的图像标注协作站：管理员集中上传原图，标注员从公共资源池领取图片，在浏览器里画框、分类、保存和导出 YOLO 标注。项目主要使用 **Python + Flask + SQLite + 原生 JavaScript**，不依赖前端构建工具，也没有外部 CDN 资源。

> 这是协作标注工具，不包含 YOLO 模型训练代码。项目源码不含生产数据库、用户密码、上传图片、TLS 私钥或探针令牌。

## 功能

- **账号与权限**：管理员 / 标注员两种角色；密码使用 Werkzeug 哈希；停用账号、修改密码和会话校验。
- **资源池与领取**：上传后的图片先进入公共资源池；标注员随机领取一批，只能操作自己的图片。
- **可视化标注**：浏览器内拖拽画框、移动、缩放、删除、切换类别；支持触摸板/滚轮缩放与平移，支持连续保存并切下一张。
- **自动保存与并发保护**：编辑后自动保存并对保存请求串行化；每次写入递增版本号，防止过期页面静默覆盖新增标注。
- **分级清理与恢复**：
  - 标注员可将自己的图片移入回收池，原图、框和原领取记录保留，不再计入有效标注。
  - 管理员可预览、恢复或永久删除回收池照片，也可一次清空回收池。
  - 「清除资源池」只清理尚未领取的照片；「全部放回资源池」会清空全部现有标注框，管理台会明确二次确认。
- **类别与统计**：管理员可配置类别列表和顺序；按类别统计有效标注的图片数、框数及占比。一张图可同时计入多个已存在的类别。
- **数据集打包与三种输出方式**：管理后台并列提供「发布到 GitHub（FRP 优先）」「仅经 FRP 发布」「打包下载 ZIP」。在 ChromeBook 后台生成只包含有效已标定图片的快照包；默认先经 FRP 发送到 Home 发布节点上传 GitHub，失败时自动由 ChromeBook 直传兜底，也可以确认后只走 FRP，或只打包到服务器供浏览器下载。软删除、未标定和空框不计入数据集。
- **大列表体验**：管理台「全部照片」由服务端分页和状态筛选，默认每页 50 条，可切换每页数量；统计数字不受当前页影响。
- **大批量上传**：浏览器按文件数和字节数自动分批上传，后台逐张校验图片内容与大小。
- **服务监控**：可选的站内监控页和 Cloudflare Workers + D1 独立可用性监控。
- **远程训练（服务端）**：管理端独立「远程训练」页生成一次性配对码；YoloTrain（GPU 训练端）与通用远程训练节点服务均以出站长轮询连接注册接入；管理端直接下发任务（读取 YoloTrain 本机标注数据集或上传数据集 ZIP），支持「一键训练到最佳」自动寻优（至少 300 轮上限、按验证集指标早停并保留最优权重），训练端回传进度/指标/结果；任务列表下方的「训练端资源监控」窗口随节点心跳实时显示在线训练端的 CPU 占用、内存占用与 GPU 显存占用（无 GPU 时明确提示，采样超过 45 秒未更新显示为过期），支持任务取消与令牌吊销。已吊销的配对码、训练节点和标注站可手动彻底删除：删除训练节点会保留历史任务但解除关联，删除标注站会级联清理其名下任务与事件。详见 [`remote_training/README.md`](../remote_training/README.md)。
- **部署适配**：可直接本机运行，也可通过 Windows 服务适配器、现有 HTTPS 反向代理或受限 SSH 隧道发布。

## 目录

```text
YoloCollaboration/
├─ app.py                       Flask 应用、SQLite schema、业务 API 与回收策略
├─ run_local.py                 推荐的本地启动入口（Waitress）
├─ static/
│  ├─ app.js                    工作台、回收池、管理后台和服务监控前端
│  └─ style.css
├─ templates/index.html         单页应用外壳
├─ monitor_admin.py             可选：本地数据库探针登记 CLI
├─ monitor_agent.py             可选：标准库 HTTP 探测上报器
├─ test_*.py                    隔离数据目录的正式回归脚本
├─ wsgi.py                      WSGI 入口（适配器配置见 collab_service.py）
├─ collab_service.py            Cloudflare 受限入口适配
├─ relocatable_*.py             可迁移部署适配与进程入口
├─ service_wsgi_entry.py        Windows 打包服务适配参考（可选）
├─ release_pipeline.py          打包队列、磁盘快照、发布主机传输与任务状态
├─ release_receiver.py          校验与幂等 GitHub Release 发布器（直传与 frp 回退共用）
│  ├─ remote_training.py       远程训练服务端：配对码、令牌、训练节点注册、任务下发/数据集上传与进度回传
├─ cloudflare_monitor/          Worker + D1 + 静态监控页 + 上报探针/中继
└─ aliyun_tunnel/               Windows 计划任务与反向 SSH 隧道示例
```

注：`aliyun_tunnel/` 是当前部署的反向 SSH 隧道脚本；其中域名、IP、远端用户名和计划任务名是部署默认值，复用到其他服务器时请改为自己的配置。

## 快速开始

需要 Python 3.10 或更高版本（推荐 3.11/3.12）。安装依赖：

```bash
python -m pip install -r requirements.txt
```

启动：

```bash
python run_local.py
```

默认地址为 <http://127.0.0.1:7871/>，可直接访问根路径。

首次启动会在数据目录生成：

- `secret.key`：随机会话签名密钥；
- `ADMIN_INITIAL_PASSWORD.txt`：管理员 `admin` 的随机初始密码；
- SQLite 数据库及上传文件目录。

请立即登录修改管理员密码，并妥善保管数据目录。不要在公开仓库、工单或聊天中粘贴这些运行文件。

### 配置环境变量

`.env.example` 是配置参考，应用本身不自动载入 `.env`；请在 shell、进程管理器或服务定义中设置变量。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `YOLO_DATA_DIR` | `./data` | SQLite、上传原图与运行密钥目录 |
| `YOLO_SECRET_KEY` | 自动生成 | 会话签名密钥；生产环境建议显式配置并持久化 |
| `YOLO_HOST` | `127.0.0.1` | 监听地址；局域网使用可设为 `0.0.0.0` 并限制防火墙来源 |
| `YOLO_PORT` | `7871` | 本地 HTTP 监听端口 |
| `YOLO_THREADS` | `4` | Waitress 工作线程数 |
| `YOLO_COOKIE_SECURE` | 默认关闭 | 全程 HTTPS 部署时开启，防止 Cookie 经明文发送 |
| `YOLO_MAX_UPLOAD_MB` | `200` | 每批请求体上限（MiB） |
| `YOLO_PUBLIC_UPLOAD_MB` | `100` | `collab_service.py` 的 Cloudflare 受限入口每批上限 |
| `YOLO_MAX_UPLOAD_FILES` | `1000` | 每批文件数上限；浏览器端会自动分批 |
| `YOLO_RELEASE_CONFIG` | `<数据目录>/release_config.json` | 发布开关、目标仓库与 frp 发布主机配置 |
| `YOLO_RELEASE_REPO` | `sheepxray/YoloCollaboration` | 默认 GitHub 发布仓库，可由发布配置覆盖 |
| `YOLO_RELEASE_HOST` / `YOLO_RELEASE_PORT` | `frp-shy.com` / `51376` | 打包文件上传链路的 SSH 入口 |
| `YOLO_RELEASE_USER` / `YOLO_RELEASE_REMOTE_ROOT` | `shwx52` / `C:/ProgramData/YoloRelease` | 发布主机账号与接收目录 |
| `YOLO_RELEASE_IDENTITY` / `YOLO_RELEASE_KNOWN_HOSTS` | 未配置 | 只用于发布主机的 SSH 私钥与固定主机指纹文件 |
| `YOLO_RELEASE_SCP` | Windows OpenSSH `scp.exe` | 上传可执行文件；其他系统可改为 PATH 中的 `scp` |
| `YOLO_GITHUB_DIRECT` | `0` | 设为 `1` 时允许 FRP 失败后从 ChromeBook 直传 GitHub 兜底；默认链路始终先走 FRP |
| `YOLO_GH_PATH` / `YOLO_GH_TOKEN_FILE` | 见下方直传部署 | 本机 `gh.exe` 与 ACL 保护的令牌文件，仅由后台子进程读取 |

如果使用已有的 `/collaboration/` 子路径反向代理，可参考 `collab_service.py` 的受限入口适配，或使用兼容该前缀的服务器入口；根路径本地运行不需要额外前缀或代理。

## 使用流程

1. 管理员登录 →「管理后台」→ 上传原图、配置标注类别、创建标注员账号。
2. 标注员登录 →「标注工作台」→ 选择领取数量 → 领取图片 → 画框并保存。
3. 对误领、质量不佳或需要重做的图片，标注员可将其移入回收池，避免继续出现在私人列表和导出中。
4. 管理员在「回收池」查看原图、标注框、原领取者和回收操作人，再决定恢复或永久删除。
5. 管理员在管理后台的打包区按需选择：
   - **发布到 GitHub（FRP 优先）**：后台生成有效已标定数据的快照，默认先经 FRP 发送到 Home 发布节点；FRP 失败时自动由 ChromeBook 直传 GitHub 兜底。
   - **仅经 FRP 发布**：二次确认后固定通过 FRP 接收主机发布到 GitHub Release，不启用直传兜底。
   - **打包下载 ZIP**：二次确认后只在服务器上生成 ZIP，不调用 GitHub；完成后浏览器自动开始下载，也可在保留期内点击「下载 ZIP」再次获取。软删除、未标定和回收池照片不在快照内。
6. 管理员可配置监控账号提供的只读探针令牌后查看「服务监控」，或仅使用独立的 Cloudflare 状态页。

## 测试与质量检查

正式测试都在临时目录创建独立数据库和生成的测试图片，不会修改 `data/` 中的实际内容。它们使用各自隔离的固定测试口令，不是生产凭证。

Linux / macOS / Git Bash：

```bash
for t in test_*.py; do python -X utf8 -B "$t" || exit 1; done
```

Windows PowerShell：

```powershell
Get-ChildItem .\test_*.py | ForEach-Object {
  python -X utf8 -B $_.FullName
  if ($LASTEXITCODE -ne 0) { throw "测试失败：$($_.Name)" }
}
```

覆盖范围：

| 回归脚本 | 重点 |
| --- | --- |
| `test_trash.py` | 软删除、原标注保留、恢复、永久删除、导出与回收池隔离 |
| `test_upload_limits.py` | 文件数、字节上限和分批上传边界 |
| `test_clear_policy.py` | 清理未领取资源池、清空回收池、恢复与不误删 |
| `test_admin_pagination.py` | 服务端分页、状态筛选、旧版本冲突与管理台列表数据量 |
| `test_class_stats.py` | 按类别统计有效已标定图片、框数、占比及回收/重置后的更新 |
| `test_monitor.py` | 监控凭据哈希、窗口可用性、时间范围聚合、命令执行与异常边界 |
| `test_release_pipeline.py` | 快照内容、任务并发、传输/校验、发布机接收、重试与失败恢复 |
| `test_release_modes.py` | 三种打包模式、强制 FRP 路由、确认对应的服务端参数、管理员下载鉴权与下载包保留清理 |

浏览器端还使用 Playwright 在隔离副本中做过实际交互验证，覆盖工作台框选/保存、回收与恢复、永久清理、管理分页、批量上传、按类别统计展示及窄屏布局；这些依赖浏览器的验收脚本不属于本仓库的离线单元回归入口。

## 数据、备份与安全

- 建议备份整个 `YOLO_DATA_DIR`，包括 SQLite 数据库和上传文件；只备份代码无法恢复业务数据。
- SQLite 使用外键并处理事务；不要在服务运行时直接替换数据库文件。
- 上传图片在浏览器和服务端均验证；但标注工具用于可信团队，不应将接口描述为面向恶意公网用户的通用图床。
- 默认只监听回环地址。若需要互联网访问，推荐前置可信的 HTTPS 反向代理，设置合理的上传体上限/超时，并保护管理账号与监控接口。
- 数据集快照包含标注原图和标签，可能含业务敏感内容；打包目标仓库及其可见性需按数据管理要求设置。生产 SSH 私钥与 GitHub CLI 登录态只存放在各自主机，不进入源码仓库。
- 仓库不包含许可证文件；如需分发给第三方或商业使用，请先由仓库所有者明确授权条款。

## 可选组件

### Cloudflare 独立可用性监控

`cloudflare_monitor/` 可独立部署到 Cloudflare Workers，使用 D1 保存分钟级观测并汇总 1 小时、6 小时、24 小时、7 天、30 天可用性。外部探针通过独立 `yhp_` Bearer token 上报，Worker 只保存 SHA-256 哈希；静态资源与 API 同时兼容根路径和 `/yolo-status/` 子路径。

部署和探针说明见 [cloudflare_monitor/README.md](cloudflare_monitor/README.md)。需要 `wrangler` 和 `node_modules` 作为本地开发依赖，但本仓库不提交这些依赖目录、`.dev.vars`、`.wrangler/` 或任何生产探针令牌。

### 阿里云反向 SSH 隧道示例

`aliyun_tunnel/` 保存了 Windows 主动外连、把本机 HTTP 服务发布到已有 HTTPS 域名的示例：

1. 公网只暴露阿里云现有 Nginx 的 443；
2. Nginx 反代到阿里云回环地址；
3. SSH 反向转发到 Windows 回环的标注站端口；
4. 专用低权限 SSH 账号、强制命令/端口限制、独立密钥与每 5 秒重连脚本。

部署与回滚说明见 [aliyun_tunnel/README.md](aliyun_tunnel/README.md)。这不是通用免配置隧道一键包，使用前要准备自己的域名、TLS 证书、防火墙、SSH 账号和访问控制。

### 打包文件上传与 GitHub Release

管理后台把三个操作并列展示，服务端用 `mode` 显式区分；只有后两个操作在浏览器弹出二次确认。默认发布链路为 FRP 优先、ChromeBook 直传兜底，并把“标注数据”和“发布凭据”分开：

1. ChromeBook 在磁盘生成已标定数据的 ZIP 与 SHA-256 清单；浏览器只提交任务、轮询进度，不在浏览器内存中同步打包。
2. 自动模式默认把同一 ZIP 经专用 SSH 密钥发送到 Home（FRP 主机）的接收目录，任务状态显示 `transferring / frp`。
3. Home 接收端的 `release_receiver.py` 校验清单、ZIP 与 SHA-256 后发布并写回状态，ChromeBook 轮询到最终链接。若同任务已创建 Release 但资产未完成，接收端通过 `gh release upload --clobber` 续传；资产补齐后若 Release 仍是草稿，再显式正式发布并复核状态和链接，不创建第二个 Release。
4. FRP 传输/接收失败时，自动模式会记录精简的 `frp_error`；若 `github_direct_enabled=true` 且 GitHub 凭据已配置，再由 ChromeBook 用专用 `gh.exe` 和受限令牌文件直传 GitHub Release 兜底（状态 `uploading / direct`），令牌只通过子进程环境变量传递。直传也失败才标记为 `failed`，错误中同时保留两段原因。FRP 成功与直传兜底共用同一幂等发布核心和发布说明标记。
5. 选择 `mode=frp` 时仅走 FRP，不启用直传兜底。选择 `mode=download` 时不需要 GitHub/FRP 凭据：任务完成后状态为 `ready_download`，浏览器自动下载，管理员也可通过鉴权下载接口再次获取；服务端按 `keep_download_packages`（默认保留最近 2 个）清理旧的浏览器下载包，不会上传或删除 GitHub Release。未携带 `mode` 的旧客户端按自动模式兼容，始终先尝试 FRP。

标注服务器的 `release_config.json` 示例（实际私钥、指纹与 GitHub 凭据不要提交）：

```json
{
  "enabled": true,
  "repository": "your-account/your-dataset-releases",
  "frp_host": "your-frp-host",
  "frp_port": 51376,
  "frp_user": "release-user",
  "remote_root": "C:/ProgramData/YoloRelease",
  "identity_file": "C:/path/to/dedicated_release_key",
  "known_hosts_file": "C:/path/to/pinned_known_hosts",
  "github_direct_enabled": true,
  "gh_path": "C:/ProgramData/YoloCollaboration/release-transport/gh.exe",
  "github_token_file": "C:/ProgramData/YoloCollaboration/release-transport/github_token",
  "github_timeout_seconds": 600,
  "keep_download_packages": 2
}
```

Windows 直传部署：将官方 `gh.exe` 与最小权限的细粒度 GitHub 令牌分别保存到仅 `SYSTEM` / `Administrators` 可读写的专用目录；令牌文件不要带扩展名推测的文档关联或提交到 Git。没有本地 `gh` 登录态也可运行，因为服务会显式设置 `GH_TOKEN`。回退用的 frp 主机仍独立运行接收器，例如 `python release_receiver.py --root C:/ProgramData/YoloRelease --loop --interval 2`；其 `config.json` 包含 `repository`、`gh_path`、重试次数与超时，或由该主机的 `gh` 登录态提供发布凭据。接收目录为 `incoming/`、`ready/`、`status/`、`published/`、`processed/`、`rejected/` 和 `logs/`。接收器支持 `once`、`status <job_id>`、`check` 子命令。两端均应以专用低权限账号和受 ACL 保护的目录运行；不要复用登录密码。

## 技术说明与边界

- **框架**：Flask 3.1、Werkzeug、Waitress、Pillow；服务端不依赖 ORM 或外部缓存。
- **数据库**：单机 SQLite。使用 WAL 模式和事务支持小团队协作；迁移到多实例横向扩展需要替换状态存储与防并发机制。
- **登录保护**：会话 Cookie、CSRF 校验、角色与对象归属检查、关键修改的版本并发保护；部署到公网时仍应配合 HTTPS、可靠密码、访问控制与备份。
- **前端**：无打包、无第三方远程脚本，便于在内网和受限网络运行。页面最小宽度并非为手机触屏优先设计，窄屏下以可读和可操作优先。
- **监控**：站内监控依赖管理员提供的只读令牌；独立外部监控的探针需要 Cloudflare 账号、D1、Worker 与相应密钥。没有配置监控令牌时，不影响标注、回收和管理功能。
