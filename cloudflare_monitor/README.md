# YOLO 服务可用性监控

公网地址：

- `https://yolo-status.sheepxray.workers.dev/`：Cloudflare Worker + D1，独立于两台源站主机。
- `https://relaydsh.sadcgame.top/yolo-status/`：通过阿里云本机 Nginx 与 HTTP/3 状态中继访问同一个 Worker，适合无法直连 `workers.dev` 的网络。此入口不依赖 Windows 或反向 SSH 隧道；采集仍由 Cloudflare 独立完成。

## 探针与数据

| 探针 | 运行位置 | 目标 | 周期 / 离线阈值 |
| --- | --- | --- | --- |
| `cloudflare-edge` | Cloudflare Cron Trigger | `https://yolo11n.sadcgame.top/collaboration/` | 60s / 180s |
| `aliyun-shanghai` | 阿里云 `yolo-cloud-probe.service` | `https://relaydsh.sadcgame.top/collaboration/` | 30s / 90s |
| `windows-lan` | Windows 计划任务 `YoloCloudMonitorProbe` | `http://127.0.0.1:7871/` | 30s / 90s |
| `frp-six` | 打包文件上传链路的发布主机计划任务 `YoloCloudMonitorProbe` | 本机 `tcp://127.0.0.1:22`（公网入口 `frp-shy.com:51376`） | 30s / 90s |

每个探针使用独立随机的 Bearer token。Worker 只保存 token 的 SHA-256 哈希；不要把真实 token 或 `.dev.vars`、`.test-artifacts/production-tokens.json` 提交或发到聊天中。

Worker 路由：`GET /api/status`、`GET /api/history?range=1h|6h|24h|7d|30d`、`POST /ingest`、`GET /cron`（需 `CRON_SECRET`）。`POST /ingest` 用每个 probe 自己的 token 鉴权并写入该 probe 的观测，`/cron` 由 Worker 主动发起 Cloudflare Edge 探测。所有分钟数据写入 D1 `observations`，当前状态和区间可用性从 D1 聚合。

## 阿里云探针独立直报 Worker

阿里云上海主机出网到 `workers.dev` 的传统 TCP/443 会被重置或超时（且当地 DNS 可能返回错误地址），但 UDP/443 的 QUIC/HTTP3 可直连 Cloudflare。阿里云 agent 因此采用 `"transport": "http3"`：

`https://relaydsh.sadcgame.top/collaboration/` 主动检查 → 阿里云本机直接通过 HTTP/3 将结果 POST 到 `https://yolo-status.sheepxray.workers.dev/ingest`。

这条上报链路不经过 Windows、反向 SSH 隧道、阿里云 Nginx 中继，也不经过 Home。即使 Windows 关机、断网或隧道中断，阿里云仍能独立上报自己的检查结果。`http3_addresses` 固定 Cloudflare 的真实 anycast 地址（避免使用受污染的本地 DNS 结果），TLS 证书仍按 `yolo-status.sheepxray.workers.dev` 校验。HTTP/3 依赖 `agent/requirements-http3.txt` 中的 aioquic，部署时安装到 `/opt/yolo-cloud-probe/vendor`；探测本机公网入口的 HTTP 请求仍使用 Python 标准库，只有上报走 HTTP/3。

Windows 标注主机的探针也使用同一 HTTP/3 直报配置（`C:\ProgramData\YoloCollaboration\monitor\cloud\vendor`，由原任务解释器 `E:\yolo11n\_deps\python.exe` 加载），因为传统 HTTPS 到 `workers.dev` 会间歇 TLS 重置或超时。Windows 的延迟和 HTTP 状态仍然只代表它对本机 `http://127.0.0.1:7871/collaboration/` 的真实检查；它不代替阿里云检查公网入口。

### 阿里云 `/yolo-status/` 页面和上报备用入口

阿里云本机 `yolo-status-relay.service` 以专用低权限用户运行 `cloud_report_relay.py`，只监听 `127.0.0.1:18873`。它通过阿里云已验证可用的 UDP/443 HTTP/3 访问固定 Worker 上游 `https://yolo-status.sheepxray.workers.dev`，不需要 Windows 中转。`/opt/yolo-cloud-probe/vendor` 复用云探针的 aioquic 依赖。

`yolo-status-relay.service` 的启动参数为：

```text
cloud_report_relay.py --listen 127.0.0.1:18873 --transport http3
  --http3-addresses 188.114.96.0 188.114.97.0 --vendor /opt/yolo-cloud-probe/vendor
```

线上 `relaydsh.sadcgame.top` 的 Nginx 路由：

- `location = /yolo-status` → 308 到 `/yolo-status/`；
- `location ^~ /yolo-status/` → 转发同一路径到本机 `127.0.0.1:18873`；
- `location = /yolo-monitor-relay/ingest` → 转发到本机 `18873/monitor-ingest`，上限 8 KiB；仅作兼容备用，阿里云探针自身已改为 HTTP/3 直报。

查看状态：`systemctl status yolo-status-relay --no-pager`、`journalctl -u yolo-status-relay -n 20 --no-pager -o cat`。已验证页面、JS、CSS、`api/health` 和 `api/status` 均返回正确的 Content-Type。

### 旧的 Windows 中继说明

以下链路已退出生产路由，仅保留兼容说明：

`https://relaydsh.sadcgame.top/yolo-monitor-relay/ingest`

阿里云 Nginx → 阿里云回环 `127.0.0.1:18872` → Windows 反向 SSH → Windows 回环 `127.0.0.1:18872` 的 `cloud_report_relay.py` → 固定的 `https://yolo-status.sheepxray.workers.dev/ingest`。

`cloud_report_relay.py` 只监听回环且硬编码唯一上游，不接收任意目标 URL，不记录 token。Nginx 在同一个 `relaydsh.sadcgame.top` HTTPS server 块中配置：

- `location = /yolo-status` → 308 到 `/yolo-status/`；
- `location ^~ /yolo-status/` → 转发同一路径到 18872；
- `location = /yolo-monitor-relay/ingest` → 转发到 18872 的 `/monitor-ingest`，上限 8 KiB。

`yolo-tunnel` 的 authorized_keys 只有两个回环允许监听端口：18871（协作标注站）和 18872（监控中继）。隧道脚本是 `..\aliyun_tunnel\run-tunnel.ps1`，两个 `-R` 转发均在该脚本中。

Windows 中继服务为计划任务 `YoloCloudMonitorRelay`，SYSTEM 启动运行：

```powershell
Start-ScheduledTask -TaskName YoloCloudMonitorRelay
Get-Content 'C:\ProgramData\YoloCollaboration\monitor\cloud\relay.log' -Tail 20
```

阿里云探针：

```bash
systemctl status yolo-cloud-probe --no-pager
tail -n 30 /var/log/yolo-cloud-probe/probe.log
```

配置 `/etc/yolo-cloud-probe/config.json` 归 root:yolo-monitor、权限 0640，请保持 token 私有。

## 修改和验证

- 前端在 `public/`，使用相对资源路径与相对 `api/...`，以兼容 Worker 根路径和 `/yolo-status/` 子路径。
- Worker 在 `src/index.js`，D1 schema 在 `schema.sql`，配置在 `wrangler.toml`。`wrangler.toml` 的 `CHECK_URL` 指向 Cloudflare 代理的公网标注站入口，避免 Worker 从 Cloudflare 边缘访问 `relaydsh` 时自指失败。
- Agent 在 `agent/cloud_probe_agent.py`，默认 HTTPS 上报仅用标准库，阿里云和 Windows 使用可选 HTTP/3 直报；中继在 `agent/cloud_report_relay.py`，默认 HTTPS 用标准库，`--transport http3` 时加载可选 aioquic。
- 阿里云独立 HTTP/3 部署：`/opt/yolo-cloud-probe/cloud_probe_agent.py` 与 root 只读的 `vendor/`，配置 `/etc/yolo-cloud-probe/config.json` 将 `endpoint` 指向 Worker 的 `/ingest`，设置 `"transport":"http3"`、`http3_addresses` 和保持 root:yolo-monitor 0640 的原 token。更新后运行 `python3 -B -s /opt/yolo-cloud-probe/cloud_probe_agent.py --config /etc/yolo-cloud-probe/config.json --once`，成功日志应包含 `sample ... result=ok` 且不带 `report failed`。
- 生产部署后可从阿里云本机验证：`curl --resolve relaydsh.sadcgame.top:443:127.0.0.1 https://relaydsh.sadcgame.top/yolo-status/api/status`。若配置刚重载，旧 Nginx worker 可能短暂继续响应旧路由，重试或等待其退出即可。
- Agent 也支持 `tcp://127.0.0.1:PORT`，用于没有本机 HTTP 服务的主机；TCP 路径上报 `http_status=null`，只记录真实握手的成功或失败，页面显示“TCP 已连通”或对应错误。
- Home 主机是打包文件上传链路：标注数据打包后经 `frp-shy.com:51376` 传到 Home 发布主机，再由 Home 发布主机校验并上传到 GitHub Release。探针位于 `C:\ProgramData\YoloCloudMonitorProbe`，以 `SYSTEM` 登录时启动；凭据只保存在该目录的受限配置中。它从本机发起 TCP 握手并主动上报，因此主机、agent 或到 Cloudflare 的链路中断都会在 90 秒后显示离线。
- 正常四路状态为 `overall=healthy, online=4, total=4`。无有效 token 的代理上报应返回 401；GET 上报路径应为 404。

## 站内「服务监控」与外部状态页的区别

- 管理后台的「服务监控」读取生产数据库 `monitor_probes` / `monitor_heartbeats`，由 `monitor_agent.py` 每 30 秒向 `/collaboration/api/monitor/heartbeat` 发送独立凭证，连续 90 秒无心跳判离线。
- Windows 的 `YoloServiceMonitorProbe` 可直接向本机 `http://127.0.0.1:7871/collaboration/api/monitor/heartbeat` 发送心跳，不依赖公网 TLS；阿里云 `yolo-monitor-probe.service` 继续探测公网入口并发送心跳。这样 Windows 的本机存活和阿里云的公网入口可用性分别反映在站内页。
- 外部 `/yolo-status/` 读取 Cloudflare Worker + D1；它与站内监控是两套独立数据源。Cloudflare Edge 节点若持续报 `http_530/http_1033`，应检查其 `CHECK_URL` 指向的旧入口，而不是站内探针。
