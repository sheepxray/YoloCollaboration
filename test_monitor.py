"""Monitoring API, credential, availability-window, and range regression checks."""
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
import app as application
from app import (
    create_app, connect_db, merge_online_intervals, interval_coverage,
    intersect_intervals, monitor_history_snapshot, monitor_status_snapshot,
    MONITOR_RANGES, MONITOR_OFFLINE_AFTER_SECONDS, MONITOR_RETENTION_SECONDS,
)


def provision(db, probe_id, name, location):
    result = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).with_name("monitor_admin.py")),
         "--db", str(db), "provision", "--id", probe_id, "--name", name, "--location", location],
        check=True, capture_output=True, text=True, encoding="utf-8",
    )
    return json.loads(result.stdout.strip())


with tempfile.TemporaryDirectory(prefix="yolo-monitor-test-") as td:
    root = Path(td)
    server = create_app(data_dir=root, admin_password="Monitor-admin-pass-91")
    server.config["TESTING"] = True
    db = Path(server.config["DB_PATH"])
    http = server.test_client()

    # Browser-session endpoints require a real login; no probe payload is public.
    assert http.get("/api/monitor/status").status_code == 401
    assert http.get("/api/monitor/history?range=24h").status_code == 401
    assert http.get("/api/monitor/history?range=invalid").status_code == 401
    login = http.post("/api/login", json={"username": "admin", "password": "Monitor-admin-pass-91"})
    assert login.status_code == 200
    csrf = login.get_json()["csrf"]
    login.close()

    alpha = provision(db, "alpha", "Windows 标注服务器", "局域网 192.168.3.25")
    token_a = alpha["token"]
    assert token_a.startswith("yhp_") and len(token_a) > 40
    with closing(sqlite3.connect(db)) as con:
        stored = con.execute("SELECT token_hash FROM monitor_probes WHERE id='alpha'").fetchone()[0]
    assert stored == hashlib.sha256(token_a.encode()).hexdigest() and token_a not in stored
    listed = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).with_name("monitor_admin.py")),
         "--db", str(db), "list"], check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout
    listed_rows = json.loads(listed)
    assert token_a not in listed and "token_hash" not in listed
    assert listed_rows[0]["name"] == "Windows 标注服务器" and listed_rows[0]["enabled"] == 1
    duplicate = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).with_name("monitor_admin.py")),
         "--db", str(db), "provision", "--id", "alpha", "--name", "dup", "--location", "dup"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert duplicate.returncode != 0

    # A probe authenticates by machine bearer token; it needs neither cookie nor CSRF.
    fresh = server.test_client()
    assert fresh.post("/api/monitor/heartbeat").status_code == 401
    assert fresh.post("/api/monitor/heartbeat", headers={"Authorization": "Bearer " + "x" * 50}).status_code == 401
    for _ in range(2):
        beat = fresh.post("/api/monitor/heartbeat", headers={"Authorization": "Bearer " + token_a})
        assert beat.status_code == 200 and beat.get_json()["probe_id"] == "alpha"
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT count(*) FROM monitor_heartbeats WHERE probe_id='alpha'").fetchone()[0] == 1
    waiting = http.get("/api/monitor/status").get_json()
    assert waiting["summary"] == {"total": 1, "online": 1, "offline": 0, "waiting": 0, "state": "online"}
    assert waiting["heartbeat_interval_seconds"] == 30 and waiting["offline_after_seconds"] == 90
    assert "token" not in json.dumps(waiting)
    assert http.get("/api/monitor/history?range=2h").status_code == 400
    assert http.get("/api/monitor/history?range=7d").status_code == 200

    # Stable timestamp tests for coverage, simultaneous availability, and unknown time.
    now = 1_800_000_000
    with closing(sqlite3.connect(db)) as con:
        con.execute("DELETE FROM monitor_heartbeats")
        con.execute("DELETE FROM monitor_probes")
        con.executemany(
            "INSERT INTO monitor_probes(id,name,location,description,token_hash,created_at,enabled) VALUES(?,?,?,?,?,?,?)",
            [("alpha", "甲", "上海", "", "a" * 64, now - 3600, 1),
             ("beta", "乙", "机房", "", "b" * 64, now - 3540, 1)],
        )
        con.executemany(
            "INSERT INTO monitor_heartbeats(probe_id,ts) VALUES(?,?)",
            [("alpha", now - 3600), ("alpha", now - 3570),
             ("beta", now - 3540), ("beta", now - 3510)],
        )
        con.commit()
    con = connect_db(str(db))
    exact = monitor_history_snapshot(con, "1h", now)
    by_id = {item["id"]: item for item in exact["probes"]}
    assert by_id["alpha"]["availability"] == 3.33 and by_id["alpha"]["online_seconds"] == 120.0
    assert by_id["alpha"]["buckets"][0]["availability"] == 100.0
    assert by_id["alpha"]["buckets"][1]["availability"] == 100.0
    assert by_id["alpha"]["buckets"][2]["availability"] == 0.0
    assert by_id["beta"]["availability"] == 3.39 and by_id["beta"]["online_seconds"] == 120.0
    assert by_id["beta"]["buckets"][0]["availability"] is None
    assert by_id["beta"]["buckets"][1]["availability"] == 100.0
    assert by_id["beta"]["buckets"][2]["availability"] == 100.0
    assert by_id["beta"]["buckets"][3]["availability"] == 0.0
    assert exact["overall"]["online_seconds"] == 60.0 and exact["overall"]["observed_seconds"] == 3540.0
    assert exact["overall"]["availability"] == 1.69
    assert exact["overall"]["buckets"][0]["availability"] is None
    assert exact["overall"]["buckets"][1]["availability"] == 100.0
    assert exact["overall"]["buckets"][2]["availability"] == 0.0
    con.execute("UPDATE monitor_probes SET created_at=?", (now - 31 * 86400,))
    con.commit()
    assert monitor_history_snapshot(con, "24h", now)["bucket_count"] == 96
    assert monitor_history_snapshot(con, "7d", now)["bucket_count"] == 168
    assert monitor_history_snapshot(con, "30d", now)["bucket_count"] == 120
    con.close()

    assert merge_online_intervals([100, 120, 130], 0, 300, 90) == [(100.0, 220.0)]
    intervals = merge_online_intervals([100, 130, 250], 0, 300, 90)
    assert intervals == [(100.0, 220.0), (250.0, 300.0)]
    assert interval_coverage(intervals, 0, 300) == 170.0
    assert intersect_intervals([intervals, [(150.0, 225.0), (260.0, 280.0)]]) == [(150.0, 220.0), (260.0, 280.0)]

    # Two probes with no samples are waiting; a stale sample is offline, not waiting.
    with closing(sqlite3.connect(db)) as con:
        con.execute("DELETE FROM monitor_probes WHERE id='beta'")
        con.execute("UPDATE monitor_probes SET created_at=? WHERE id='alpha'", (now - 3600,))
        con.execute("DELETE FROM monitor_heartbeats")
        con.execute("INSERT INTO monitor_heartbeats VALUES('alpha', ?)", (now - 91,))
        con.commit()
    con = connect_db(str(db))
    stale = monitor_status_snapshot(con, now)
    assert stale["summary"] == {"total": 1, "online": 0, "offline": 1, "waiting": 0, "state": "offline"}
    con.execute("DELETE FROM monitor_heartbeats")
    pending = monitor_status_snapshot(con, now)
    assert pending["summary"] == {"total": 1, "online": 0, "offline": 0, "waiting": 1, "state": "waiting"}
    assert monitor_history_snapshot(con, "1h", now)["overall"]["availability"] == 0.0
    con.close()

    # Disabled credentials stop working immediately, and history/polling retention runs.
    beta = provision(db, "beta", "备用主机", "沙箱")
    with closing(sqlite3.connect(db)) as con:
        con.execute("INSERT INTO monitor_heartbeats VALUES('alpha', ?)", (now - MONITOR_RETENTION_SECONDS - 1,))
        con.commit()
    disable = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).with_name("monitor_admin.py")),
         "--db", str(db), "disable", "--id", "alpha"], check=True, capture_output=True, text=True, encoding="utf-8"
    )
    assert json.loads(disable.stdout) == {"probe_id": "alpha", "enabled": False}
    assert fresh.post("/api/monitor/heartbeat", headers={"Authorization": "Bearer " + token_a}).status_code == 401
    retention_now = now + (40 - now % 40)
    assert retention_now % 40 == 0
    with patch.object(application.time, "time", return_value=float(retention_now)):
        ok = fresh.post("/api/monitor/heartbeat", headers={"Authorization": "Bearer " + beta["token"]})
        assert ok.status_code == 200
    with closing(sqlite3.connect(db)) as con:
        rows = con.execute("SELECT probe_id,ts FROM monitor_heartbeats ORDER BY probe_id").fetchall()
        assert rows == [("beta", retention_now)], rows
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    print("monitor backend, auth, availability math, retention, admin CLI OK")
