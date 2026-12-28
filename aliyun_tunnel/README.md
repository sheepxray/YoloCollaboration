# YOLO 协作标注站：阿里云 HTTPS 反向隧道

## 已部署入口

- 公网 HTTPS：<https://relaydsh.sadcgame.top/collaboration/>
- 原局域网入口：`http://192.168.3.25:7871/collaboration/`
- 原 Cloudflare 入口：`https://yolo11n.sadcgame.top/collaboration/`

公网流量不经过阿里云 80 端口，也不替换原有 Cloudflare 隧道：

```text
浏览器 HTTPS :443
  -> 阿里云 Nginx（既有 relaydsh.sadcgame.top 证书和站点）
  -> 阿里云回环 127.0.0.1:18871
  -> SSH 反向端口转发（从机房内 Windows 主动外连）
  -> Windows 回环 127.0.0.1:7871
  -> YoloCollaboration 服务 /collaboration/
```

18871 只监听阿里云回环，不开放公网。标注站仍使用原来的数据库和图片，没有复制或切换生产数据。

## Windows 目标机

目录：`C:\ProgramData\YoloCollaboration\aliyun-tunnel`

- `id_ed25519`：仅供 `yolo-tunnel` 的隧道密钥，目录及文件仅 SYSTEM 和 Administrators 可访问。
- `known_hosts`：固定阿里云主机公钥。
- `run-tunnel.ps1`：前台守护循环；断线或监听失败后约 5 秒重试，日志写入同目录 `tunnel.log`。
- `install-task.ps1`：注册并启动 `YoloAliyunTunnel`。任务以 SYSTEM 最高权限运行，开机触发，单实例。

检查与重启（在目标机管理员 PowerShell）：

```powershell
Get-ScheduledTask -TaskName YoloAliyunTunnel
Get-Content C:\ProgramData\YoloCollaboration\aliyun-tunnel\tunnel.log -Tail 20
Stop-ScheduledTask -TaskName YoloAliyunTunnel
Start-ScheduledTask -TaskName YoloAliyunTunnel
```

`install-task.ps1` 先限制目录 ACL，再逐文件 `/reset` 让子文件继承两个受保护 ACE。不要把
`/T` 和目录的 `/inheritance:r` 合在一次调用里：在已测试的 Windows 主机上该组合会让子文件
DACL 变空，导致管理员和 SYSTEM 都无法读取。

## 阿里云 106.14.205.112

- 仅使用现有 Nginx TLS 入口 `relaydsh.sadcgame.top`，没有新增 80 端口站点。
- `/etc/nginx/sites-available/remote-relay` 中 `/collaboration/` 独立反代到
  `http://127.0.0.1:18871`；请求体上限 `210m`、请求不缓冲、长连接/上传超时 600 秒。
- 修改前备份：`/etc/nginx/sites-available/remote-relay.before-yolo-collab-20261227_152238`。
- 专用系统用户 `yolo-tunnel` 的 shell 为 `/usr/sbin/nologin`，密码锁定；其
  `authorized_keys` 仅允许指定回环监听和受限的本地目标，不能分配 PTY、执行用户启动脚本
  或转发 SSH Agent/X11。未修改系统 sshd 配置。

阿里云上检查：

```bash
ss -ltnp | grep 18871
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18871/collaboration/
sudo nginx -t
```

## 回滚

1. 在目标机管理员 PowerShell 执行 `Disable-ScheduledTask -TaskName YoloAliyunTunnel` 和
   `Stop-ScheduledTask -TaskName YoloAliyunTunnel`。
2. 在阿里云恢复备份并校验重载：

   ```bash
   cp /etc/nginx/sites-available/remote-relay.before-yolo-collab-20261227_152238 \
      /etc/nginx/sites-available/remote-relay
   nginx -t && systemctl reload nginx
   ```

3. 确认原 `https://relaydsh.sadcgame.top/` 和局域网标注站仍正常。此操作不触碰标注数据
   或已有 Cloudflare 隧道。
