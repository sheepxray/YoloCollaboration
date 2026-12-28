# YOLO 服务可用性监控

公网地址：

- `https://yolo-status.sheepxray.workers.dev/`：Cloudflare Worker + D1，独立于两台源站主机。
- `https://relaydsh.sadcgame.top/yolo-status/`：通过现有阿里云 HTTPS 与受限反向 SSH 隧道访问同一个 Worker，适合无法直连 `workers.dev` 的网络。此入口的展示依赖阿里云和 Windows 中继在线；采集仍由 Cloudflare 独立完成。

## 探针与数据

| 探针 | 运行位置 | 目标 | 周期 / 离线阈值 |
| --- | --- | --- | --- |
| `cloudflare-edge` | Cloudflare Cron Trigger | `https://yolo11n.sadcgame.top/collaboration/` | 60s / 180s |
| `aliyun-shanghai` | 阿里云 `yolo-cloud-probe.service` | `https://relaydsh.sadcgame.top/collaboration/` | 30s / 90s |
| `windows-lan` | Windows 计划任务 `YoloCloudMonitorProbe` | `http://127.0.0.1:7871/` | 30s / 90s |
| `frp-six` | 打包文件上传链路的发布主机计划任务 `YoloCloudMonitorProbe` | 本机 `tcp://127.0.0.1:22`（公网入口 `frp-six.com:51376`） | 30s / 90s |

每个探针使用独立随机的 Bearer token。Worker 只保存 token 的 SHA-256 哈希；不要把真实 token 或 `.dev.vars`、`.test-artifacts/production-tokens.json` 提交或发到聊天中。

Worker 路由：`GET /api/status`、`GET /api/history?range=1h|6h|24h|7d|30d`、`POST /ingest`、`GET /cron`（需 `CRON_SECRET`）。`POST /ingest` 用每个 probe 自己的 token 鉴权并写入该 probe 的观测，`/cron` 由 Worker 主动发起 Cloudflare Edge 探测。所有分钟数据写入 D1 `observations`，当前状态和区间可用性从 D1 聚合。

## 阿里云探针的上报中转

阿里云主机到 `workers.dev` 的 443 连接超时，因此其 agent 配置的上报端点为：

`https://relaydsh.sadcgame.top/yolo-monitor-relay/ingest`

路径为：阿里云 Nginx → 阿里云回环 `127.0.0.1:18872` → Windows 反向 SSH → Windows 回环 `127.0.0.1:18872` 的 `cloud_report_relay.py` → 固定的 `https://yolo-status.sheepxray.workers.dev/ingest`。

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
- Agent 在 `agent/cloud_probe_agent.py`，标准库实现；中继在 `agent/cloud_report_relay.py`，标准库实现。
- 生产部署后可从阿里云本机验证：`curl --resolve relaydsh.sadcgame.top:443:127.0.0.1 https://relaydsh.sadcgame.top/yolo-status/api/status`。若配置刚重载，旧 Nginx worker 可能短暂继续响应旧路由，重试或等待其退出即可。
- Agent 也支持 `tcp://127.0.0.1:PORT`，用于没有本机 HTTP 服务的主机；TCP 路径上报 `http_status=null`，只记录真实握手的成功或失败，页面显示“TCP 已连通”或对应错误。
- frp 主机是打包文件上传链路：标注数据打包后经 `frp-six.com:51376` 传到发布主机，再由发布主机校验并上传到 GitHub Release。探针位于 `C:\ProgramData\YoloCloudMonitorProbe`，以 `SYSTEM` 登录时启动；凭据只保存在该目录的受限配置中。它从本机发起 TCP 握手并主动上报，因此主机、agent 或到 Cloudflare 的链路中断都会在 90 秒后显示离线。
- 正常四路状态为 `overall=healthy, online=4, total=4`。无有效 token 的代理上报应返回 401；GET 上报路径应为 404。
