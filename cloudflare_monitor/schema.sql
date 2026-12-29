PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS probes (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  subtitle TEXT NOT NULL,
  description TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('edge', 'agent')),
  interval_seconds INTEGER NOT NULL CHECK (interval_seconds BETWEEN 10 AND 3600),
  sort_order INTEGER NOT NULL DEFAULT 0,
  enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
  first_seen INTEGER,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS probe_state (
  probe_id TEXT PRIMARY KEY REFERENCES probes(id) ON DELETE CASCADE,
  last_seen INTEGER NOT NULL,
  last_ok INTEGER NOT NULL CHECK (last_ok IN (0, 1)),
  last_success INTEGER,
  last_latency_ms INTEGER,
  last_http_status INTEGER,
  last_error TEXT,
  changed_at INTEGER NOT NULL
);

-- One row is one UTC minute for one probe. Multiple reports in that minute
-- are accumulated atomically, so the dashboard never needs to load raw events.
CREATE TABLE IF NOT EXISTS samples (
  probe_id TEXT NOT NULL REFERENCES probes(id) ON DELETE CASCADE,
  bucket INTEGER NOT NULL,
  total INTEGER NOT NULL DEFAULT 0 CHECK (total >= 0),
  success INTEGER NOT NULL DEFAULT 0 CHECK (success >= 0 AND success <= total),
  max_latency_ms INTEGER,
  PRIMARY KEY (probe_id, bucket)
);

CREATE INDEX IF NOT EXISTS samples_by_bucket ON samples(bucket);

CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

INSERT OR IGNORE INTO probes (id, name, subtitle, description, role, interval_seconds, sort_order, enabled, created_at) VALUES
  ('cloudflare-edge', 'Cloudflare Edge', '全球边缘主动探测', '从 Cloudflare 边缘网络访问标注站公网入口。', 'edge', 60, 10, 1, unixepoch()),
  ('aliyun-shanghai', '阿里云 · 上海', '公网入口与转发链路', '上海节点主动检查后再向 Cloudflare 上报。', 'agent', 30, 20, 1, unixepoch()),
  ('windows-lan', 'Windows · ChromeBook', '标注应用服务节点', '标注主机检查本机应用后再向 Cloudflare 上报。', 'agent', 30, 30, 1, unixepoch()),
  ('frp-six', 'Home · frp-shy.com', '打包文件上传链路', '标注数据打包后经 frp-shy.com:51376 传到 Home 发布主机，再由 Home 发布主机校验并上传到 GitHub Release；探针检查该主机的 SSH 服务。', 'agent', 30, 40, 1, unixepoch());
