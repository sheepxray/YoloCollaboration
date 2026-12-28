/**
 * YOLO external availability monitor — Cloudflare Worker + D1.
 *
 * Public routes are read-only. Agents authenticate with per-probe bearer tokens;
 * only SHA-256 fingerprints live in the Worker secret. Cloudflare also performs
 * its own active check from the scheduled handler every minute.
 */

const JSON_HEADERS = {
  'content-type': 'application/json; charset=utf-8',
  'cache-control': 'no-store',
  'x-content-type-options': 'nosniff',
  'referrer-policy': 'no-referrer',
};

const RANGES = {
  '1h': { seconds: 3600, binSeconds: 60 },
  '6h': { seconds: 21600, binSeconds: 300 },
  '24h': { seconds: 86400, binSeconds: 900 },
  '7d': { seconds: 604800, binSeconds: 3600 },
  '30d': { seconds: 2592000, binSeconds: 10800 },
};
const STATUS = { ONLINE: 2, PARTIAL: 1, OFFLINE: 0, NO_DATA: -1 };
const RETENTION_SECONDS = 35 * 86400;
const PRUNE_INTERVAL_SECONDS = 6 * 3600;
const MAX_INGEST_BYTES = 4096;

function json(data, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { ...JSON_HEADERS, ...extraHeaders },
  });
}

function methodNotAllowed(allow) {
  return json({ ok: false, error: 'method_not_allowed' }, 405, { allow });
}

function toHex(buffer) {
  return Array.from(new Uint8Array(buffer), (b) => b.toString(16).padStart(2, '0')).join('');
}

async function sha256Hex(text) {
  return toHex(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text)));
}

function constantTimeEqualHex(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

function bearerToken(request) {
  const auth = request.headers.get('authorization') || '';
  if (!auth.startsWith('Bearer ')) return '';
  return auth.slice(7).trim();
}

async function identifyAgent(request, env) {
  const token = bearerToken(request);
  if (token.length < 24 || token.length > 256) return { error: 'unauthorized', status: 401 };
  let fingerprints;
  try {
    fingerprints = JSON.parse(env.PROBE_TOKEN_HASHES || '{}');
  } catch {
    console.error('PROBE_TOKEN_HASHES is not valid JSON');
    return { error: 'monitor_not_configured', status: 503 };
  }
  if (!fingerprints || typeof fingerprints !== 'object' || Array.isArray(fingerprints)) {
    return { error: 'monitor_not_configured', status: 503 };
  }
  const presented = await sha256Hex(token);
  for (const [probeId, expected] of Object.entries(fingerprints)) {
    if (typeof expected === 'string' && /^[0-9a-f]{64}$/i.test(expected)
        && constantTimeEqualHex(presented, expected.toLowerCase())) {
      return { probeId };
    }
  }
  return { error: 'unauthorized', status: 401 };
}

/** Persist one observation: one state upsert + one atomic per-minute roll-up. */
async function recordSample(env, probeId, result, now = Math.floor(Date.now() / 1000)) {
  const bucket = Math.floor(now / 60) * 60;
  const ok = result.ok ? 1 : 0;
  const latency = Number.isInteger(result.latency_ms) && result.latency_ms >= 0
    ? result.latency_ms : null;
  const httpStatus = Number.isInteger(result.http_status) ? result.http_status : null;
  const error = ok ? null : (result.error || 'check_failed');

  const statements = [
    env.DB.prepare(
      'UPDATE probes SET first_seen=COALESCE(first_seen, ?) WHERE id=? AND enabled=1',
    ).bind(now, probeId),
    env.DB.prepare(
      `INSERT INTO samples (probe_id, bucket, total, success, max_latency_ms)
       VALUES (?, ?, 1, ?, ?)
       ON CONFLICT(probe_id, bucket) DO UPDATE SET
         total = total + 1,
         success = success + excluded.success,
         max_latency_ms = CASE
           WHEN excluded.max_latency_ms IS NULL THEN max_latency_ms
           WHEN max_latency_ms IS NULL THEN excluded.max_latency_ms
           ELSE MAX(max_latency_ms, excluded.max_latency_ms) END`,
    ).bind(probeId, bucket, ok, latency),
    env.DB.prepare(
      `INSERT INTO probe_state
         (probe_id, last_seen, last_ok, last_success, last_latency_ms, last_http_status, last_error, changed_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT(probe_id) DO UPDATE SET
         last_seen = excluded.last_seen,
         last_ok = excluded.last_ok,
         last_success = CASE WHEN excluded.last_ok=1 THEN excluded.last_seen ELSE last_success END,
         last_latency_ms = excluded.last_latency_ms,
         last_http_status = excluded.last_http_status,
         last_error = excluded.last_error,
         changed_at = CASE WHEN probe_state.last_ok != excluded.last_ok THEN excluded.last_seen ELSE probe_state.changed_at END`,
    ).bind(probeId, now, ok, ok ? now : null, latency, httpStatus, error,
      now),
  ];

  const results = await env.DB.batch(statements);
  if (!results[0] || !results[0].meta || Number(results[0].meta.changes) !== 1) {
    throw new Error('probe_not_found_or_disabled');
  }
}

function offlineAfter(intervalSeconds) {
  return Math.max(90, intervalSeconds * 3);
}

async function readStatus(env, now = Math.floor(Date.now() / 1000)) {
  const { results } = await env.DB.prepare(
    `SELECT p.id, p.name, p.subtitle, p.description, p.role, p.interval_seconds, p.first_seen,
            s.last_seen, s.last_ok, s.last_success, s.last_latency_ms,
            s.last_http_status, s.last_error, s.changed_at
     FROM probes p LEFT JOIN probe_state s ON s.probe_id = p.id
     WHERE p.enabled = 1 ORDER BY p.sort_order ASC, p.id ASC`,
  ).all();

  const probes = results.map((row) => {
    const limit = offlineAfter(row.interval_seconds);
    const age = row.last_seen == null ? null : Math.max(0, now - row.last_seen);
    let status;
    if (row.last_seen == null) status = 'waiting';
    else if (age > limit) status = 'offline';
    else status = row.last_ok === 1 ? 'online' : 'offline';
    return {
      id: row.id,
      name: row.name,
      subtitle: row.subtitle,
      description: row.description,
      role: row.role,
      interval_seconds: row.interval_seconds,
      offline_after_seconds: limit,
      status,
      stale: age != null && age > limit,
      last_seen: row.last_seen,
      last_success: row.last_success,
      last_latency_ms: row.last_latency_ms,
      last_http_status: row.last_http_status,
      last_error: row.last_error,
      changed_at: row.changed_at,
    };
  });

  const total = probes.length;
  const online = probes.filter((p) => p.status === 'online').length;
  let overall = 'empty';
  if (total > 0) {
    if (online === total) overall = 'healthy';
    else if (online === 0 && probes.every((p) => p.status === 'waiting')) overall = 'waiting';
    else if (online === 0) overall = 'offline';
    else overall = 'degraded';
  }
  return { overall, online, total, probes };
}

function validateObservation(body) {
  if (!body || typeof body !== 'object' || Array.isArray(body)) return { invalid: 'invalid_body' };
  if (typeof body.ok !== 'boolean') return { invalid: 'invalid_ok' };
  if (Object.keys(body).some((key) => !['ok', 'latency_ms', 'http_status', 'error'].includes(key))) {
    return { invalid: 'unexpected_field' };
  }
  let latency = null;
  if (body.latency_ms !== undefined && body.latency_ms !== null) {
    if (!Number.isInteger(body.latency_ms) || body.latency_ms < 0 || body.latency_ms > 600000) {
      return { invalid: 'invalid_latency_ms' };
    }
    latency = body.latency_ms;
  }
  let httpStatus = null;
  if (body.http_status !== undefined && body.http_status !== null) {
    if (!Number.isInteger(body.http_status) || body.http_status < 100 || body.http_status > 599) {
      return { invalid: 'invalid_http_status' };
    }
    httpStatus = body.http_status;
  }
  let error = null;
  if (body.ok) {
    if (body.error !== undefined && body.error !== null) return { invalid: 'unexpected_error_field' };
  } else {
    error = body.error == null ? 'check_failed' : body.error;
    if (typeof error !== 'string' || !/^[A-Za-z0-9_.:-]{1,64}$/.test(error)) {
      return { invalid: 'invalid_error_code' };
    }
  }
  return { ok: body.ok, latency_ms: latency, http_status: httpStatus, error };
}

async function handleIngest(request, env) {
  if (request.method !== 'POST') return methodNotAllowed('POST');
  const identity = await identifyAgent(request, env);
  if (identity.error) return json({ ok: false, error: identity.error }, identity.status);
  const mediaType = (request.headers.get('content-type') || '').split(';')[0].trim().toLowerCase();
  if (mediaType !== 'application/json') return json({ ok: false, error: 'unsupported_media_type' }, 415);

  const declared = Number(request.headers.get('content-length') || 0);
  if (declared > MAX_INGEST_BYTES) return json({ ok: false, error: 'payload_too_large' }, 413);
  let raw;
  try {
    raw = await request.text();
  } catch {
    return json({ ok: false, error: 'invalid_body' }, 400);
  }
  if (new TextEncoder().encode(raw).length > MAX_INGEST_BYTES) {
    return json({ ok: false, error: 'payload_too_large' }, 413);
  }
  let body;
  try {
    body = JSON.parse(raw);
  } catch {
    return json({ ok: false, error: 'invalid_json' }, 400);
  }
  const observation = validateObservation(body);
  if (observation.invalid) return json({ ok: false, error: observation.invalid }, 400);

  try {
    const probe = await env.DB.prepare(
      "SELECT id FROM probes WHERE id=? AND enabled=1 AND role='agent'",
    ).bind(identity.probeId).first();
    if (!probe) return json({ ok: false, error: 'probe_disabled' }, 403);
    const now = Math.floor(Date.now() / 1000);
    await recordSample(env, identity.probeId, observation, now);
    return json({ ok: true, probe_id: identity.probeId, recorded_at: now });
  } catch (error) {
    console.error('ingest failed', error && error.message ? error.message : 'unknown');
    return json({ ok: false, error: 'storage_unavailable' }, 503);
  }
}

async function handleHistory(url, env) {
  const range = url.searchParams.get('range') || '24h';
  const spec = RANGES[range];
  if (!spec) return json({ ok: false, error: 'invalid_range' }, 400, { 'cache-control': 'no-store' });

  const nowSec = Math.floor(Date.now() / 1000);
  const endMinute = Math.floor(nowSec / 60) * 60;
  const rangeMinutes = spec.seconds / 60;
  const firstMinute = endMinute - (rangeMinutes - 1) * 60;
  const from = firstMinute;
  const to = endMinute + 60;
  const binMinutes = spec.binSeconds / 60;
  const binCount = rangeMinutes / binMinutes;

  const { results: probes } = await env.DB.prepare(
    `SELECT id, name, subtitle, description, interval_seconds, first_seen FROM probes
     WHERE enabled=1 ORDER BY sort_order ASC, id ASC`,
  ).all();

  const probeSeries = [];
  let totalOnlineMinutes = 0;
  let overallFirstSeen = null;
  const allHaveFirstSeen = probes.length > 0 && probes.every((p) => p.first_seen != null);
  if (allHaveFirstSeen) overallFirstSeen = Math.max(...probes.map((p) => p.first_seen));

  for (const probe of probes) {
    const bins = new Array(binCount).fill(STATUS.NO_DATA);
    let availability = null;
    let monitoredMinutes = 0;
    let onlineMinutes = 0;

    const { results } = await env.DB.prepare(
      `WITH per_minute AS (
         SELECT bucket,
                CASE WHEN total>0 AND success>=total THEN 1 ELSE 0 END AS fully_ok,
                CASE WHEN total>0 THEN CAST(success AS REAL)/total ELSE 0 END AS uptime
         FROM samples WHERE probe_id=? AND bucket>=? AND bucket<?
       )
       SELECT CAST((bucket - ?) / ? AS INTEGER) AS bin,
              COUNT(*) AS observed, SUM(fully_ok) AS fully_ok, SUM(uptime) AS uptime,
              SUM(CASE WHEN bucket=? THEN uptime ELSE 0 END) AS current_uptime,
              SUM(CASE WHEN bucket=? THEN 1 ELSE 0 END) AS current_observed
       FROM per_minute GROUP BY bin ORDER BY bin`,
    ).bind(probe.id, from, to, from, spec.binSeconds, endMinute, endMinute).all();
    let currentObserved = false;

    for (const row of results) {
      if (row.bin < 0 || row.bin >= binCount) continue;
      if (Number(row.observed) === 0) continue;
      const isCurrentBin = Number(row.bin) === binCount - 1;
      const hasCurrentReport = Number(row.current_observed) > 0;
      if (isCurrentBin && hasCurrentReport) currentObserved = true;
      // The in-progress minute is provisional: include it only after a report
      // arrives, and do not mark its bin down during normal report cadence.
      const expectedMinutes = binMinutes - (isCurrentBin && !hasCurrentReport ? 1 : 0);
      if (expectedMinutes > 0 && Number(row.fully_ok) >= expectedMinutes) bins[row.bin] = STATUS.ONLINE;
      else if (Number(row.fully_ok) > 0) bins[row.bin] = STATUS.PARTIAL;
      else bins[row.bin] = STATUS.OFFLINE;
    }

    if (probe.first_seen != null) {
      const firstSeenMinute = Math.floor(probe.first_seen / 60) * 60;
      const startMinute = Math.max(firstMinute, firstSeenMinute);
      const completedEndMinute = endMinute - 60;
      monitoredMinutes = Math.max(0, (completedEndMinute - startMinute) / 60 + 1)
        + (currentObserved ? 1 : 0);
      for (const row of results) onlineMinutes += Number(row.uptime) || 0;
      if (monitoredMinutes > 0) {
        availability = Math.min(100, Math.max(0, (onlineMinutes / monitoredMinutes) * 100));
      }
    }
    probeSeries.push({
      id: probe.id, name: probe.name, subtitle: probe.subtitle,
      description: probe.description, interval_seconds: probe.interval_seconds,
      availability, bins,
    });
  }

  let overallBins = new Array(binCount).fill(STATUS.NO_DATA);
  let overallAvailability = null;
  let overallMonitored = 0;
  let allOnlineMinutes = 0;

  if (probes.length > 0) {
    const ids = probes.map((p) => p.id);
    const marks = ids.map(() => '?').join(',');
    const { results } = await env.DB.prepare(
      `WITH per_minute AS (
         SELECT bucket, COUNT(*) AS observed_probes,
                SUM(CASE WHEN total>0 AND success>=total THEN 1 ELSE 0 END) AS ok_probes
         FROM samples WHERE bucket>=? AND bucket<? AND probe_id IN (${marks})
         GROUP BY bucket
       ), classified AS (
         SELECT bucket, observed_probes,
                CASE WHEN observed_probes=? AND ok_probes=? THEN 1 ELSE 0 END AS all_online
         FROM per_minute
       )
       SELECT CAST((bucket - ?) / ? AS INTEGER) AS bin, COUNT(*) AS observed,
              SUM(all_online) AS all_online,
              SUM(CASE WHEN bucket=? THEN all_online ELSE 0 END) AS current_online,
              SUM(CASE WHEN bucket=? THEN observed_probes ELSE 0 END) AS current_probes
       FROM classified GROUP BY bin ORDER BY bin`,
    ).bind(from, to, ...ids, ids.length, ids.length, from, spec.binSeconds, endMinute, endMinute).all();
    let currentComplete = false;

    for (const row of results) {
      if (row.bin < 0 || row.bin >= binCount) continue;
      const online = Number(row.all_online) || 0;
      allOnlineMinutes += online;
      if (Number(row.observed) === 0) continue;
      const isCurrentBin = Number(row.bin) === binCount - 1;
      if (isCurrentBin) {
        currentComplete = Number(row.current_probes) === ids.length;
      }
      const expectedMinutes = binMinutes - (isCurrentBin && !currentComplete ? 1 : 0);
      if (expectedMinutes > 0 && online >= expectedMinutes) overallBins[row.bin] = STATUS.ONLINE;
      else if (online > 0) overallBins[row.bin] = STATUS.PARTIAL;
      else overallBins[row.bin] = STATUS.OFFLINE;
    }

    if (allHaveFirstSeen) {
      const startMinute = Math.max(firstMinute, Math.floor(overallFirstSeen / 60) * 60);
      overallMonitored = Math.max(0, (endMinute - 60 - startMinute) / 60 + 1)
        + (currentComplete ? 1 : 0);
      if (overallMonitored > 0) {
        overallAvailability = Math.min(100, Math.max(0, (allOnlineMinutes / overallMonitored) * 100));
      }
    }
  }

  return json({
    ok: true,
    generated_at: nowSec,
    range,
    from,
    to,
    bin_seconds: spec.binSeconds,
    bin_minutes: binMinutes,
    probes: probeSeries,
    overall: {
      availability: overallAvailability,
      bins: overallBins,
      monitored_minutes: overallMonitored,
      online_minutes: allOnlineMinutes,
    },
  });
}

async function trimRetention(env, now = Math.floor(Date.now() / 1000)) {
  const row = await env.DB.prepare("SELECT value FROM meta WHERE key='last_pruned'").first();
  const last = row ? Number(row.value) : 0;
  if (Number.isFinite(last) && now - last < PRUNE_INTERVAL_SECONDS) return false;
  const cutoff = Math.floor((now - RETENTION_SECONDS) / 60) * 60;
  await env.DB.batch([
    env.DB.prepare('DELETE FROM samples WHERE bucket < ?').bind(cutoff),
    env.DB.prepare(
      "INSERT INTO meta(key,value) VALUES('last_pruned',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
    ).bind(String(now)),
  ]);
  return true;
}

/** Active check originating from Cloudflare's own network. */
async function runEdgeCheck(env, now = Math.floor(Date.now() / 1000)) {
  const started = Date.now();
  let result;
  try {
    const response = await fetch(env.CHECK_URL, {
      method: 'GET',
      redirect: 'follow',
      signal: AbortSignal.timeout(9000),
      headers: { accept: 'text/html', 'user-agent': 'YoloCloudMonitor/1.0' },
    });
    const type = (response.headers.get('content-type') || '').toLowerCase();
    if (response.body) {
      try { await response.body.cancel(); } catch { /* already consumed/closed */ }
    }
    const latency = Math.min(600000, Date.now() - started);
    if (response.status === 200 && type.includes('text/html')) {
      result = { ok: true, latency_ms: latency, http_status: response.status, error: null };
    } else {
      result = {
        ok: false, latency_ms: latency, http_status: response.status,
        error: response.status === 200 ? 'unexpected_content_type' : `http_${response.status}`,
      };
    }
  } catch (error) {
    const latency = Math.min(600000, Date.now() - started);
    const name = error && error.name ? String(error.name) : '';
    const timedOut = name === 'TimeoutError' || name === 'AbortError';
    result = { ok: false, latency_ms: latency, http_status: null, error: timedOut ? 'timeout' : 'network_error' };
  }
  await recordSample(env, env.EDGE_PROBE_ID || 'cloudflare-edge', result, now);
  return result;
}

async function handleApi(request, url, env) {
  if (request.method !== 'GET') return methodNotAllowed('GET');
  try {
    if (url.pathname === '/api/status') {
      const now = Math.floor(Date.now() / 1000);
      return json({ ok: true, generated_at: now, ...(await readStatus(env, now)) });
    }
    if (url.pathname === '/api/history') return await handleHistory(url, env);
    if (url.pathname === '/api/health') {
      const row = await env.DB.prepare('SELECT 1 AS ok').first();
      return json({ ok: !!row && row.ok === 1, service: 'yolo-status' });
    }
    return json({ ok: false, error: 'not_found' }, 404);
  } catch (error) {
    console.error('api failed', error && error.message ? error.message : 'unknown');
    return json({ ok: false, error: 'monitor_temporarily_unavailable' }, 503);
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === '/ingest') return handleIngest(request, env);
    if (url.pathname.startsWith('/api/')) return handleApi(request, url, env);
    const asset = await env.ASSETS.fetch(request);
    const response = new Response(asset.body, asset);
    response.headers.set('x-content-type-options', 'nosniff');
    response.headers.set('referrer-policy', 'no-referrer');
    return response;
  },

  async scheduled(controller, env, ctx) {
    const now = Math.floor(Date.now() / 1000);
    ctx.waitUntil((async () => {
      try {
        await runEdgeCheck(env, now);
      } catch (error) {
        console.error('edge check failed', error && error.message ? error.message : 'unknown');
      }
      try {
        await trimRetention(env, now);
      } catch (error) {
        console.error('retention failed', error && error.message ? error.message : 'unknown');
      }
    })());
  },
};
