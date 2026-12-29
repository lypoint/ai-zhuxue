"""Tests for /ops/check, /ops/report, HTTP metrics middleware, host collector, and migration."""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import uuid

import pytest
from sqlalchemy import text

from app import ops_metrics
from app.config import settings
from app.db import SessionLocal
from app.models import (
    AccountDeletionRequest,
    AdminLog,
    AnalyticsEvent,
    Conversation,
    Family,
    FenceEvent,
    FenceFeedback,
    Guardian,
    ImageJob,
    Message,
    Notification,
    OpsHttpMinute,
    StoreAccount,
    StoreEvent,
    StoreSubscription,
    StoreTransaction,
    Student,
    Subscription,
    SubscriptionOrder,
    UsageLog,
)
from app.services import ops_report

OPS_TOKEN = "ops-secret-token-" + "x" * 24


def _auth(token: str = OPS_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_family_records(
    db,
    *,
    phone: str,
    channel: str = "wechat",
    is_review: bool = False,
    access_disabled: bool = False,
    store_token: str | None = None,
    created_at: dt.datetime | None = None,
    user_msg_content: str = "帮我解一元一次方程",
    msg_fence_action: str = "allow",
    msg_count: int = 1,
):
    now = (created_at or dt.datetime.now(dt.timezone.utc)).replace(tzinfo=None)
    fam = Family(
        registration_channel=channel,
        access_disabled=access_disabled,
        created_at=now,
    )
    db.add(fam)
    db.flush()
    gd = Guardian(
        family_id=fam.id,
        phone=phone,
        nickname=f"家长-{phone[-4:]}",
        is_review=is_review,
        created_at=now,
    )
    stu = Student(
        family_id=fam.id,
        nickname=f"孩子-{phone[-4:]}",
        device_id=f"ops-dev-{uuid.uuid4().hex[:12]}",
        created_at=now,
    )
    db.add_all([gd, stu])
    db.flush()
    if store_token:
        db.add(StoreAccount(family_id=fam.id, account_token=store_token))
    conv = Conversation(student_id=stu.id, title="测试会话", created_at=now)
    db.add(conv)
    db.flush()
    msgs = []
    for _ in range(msg_count):
        m = Message(
            conversation_id=conv.id,
            role="user",
            content=user_msg_content,
            fence_action=msg_fence_action,
            created_at=now,
        )
        db.add(m)
        msgs.append(m)
    db.flush()
    return fam, gd, stu, conv, msgs


def test_ops_disabled_when_token_missing(client, monkeypatch):
    monkeypatch.setattr(settings, "ops_report_token", "")
    assert client.get("/ops/check").status_code == 404
    assert client.get("/ops/report").status_code == 404


def test_ops_auth_and_ip_allowlist(client, monkeypatch):
    monkeypatch.setattr(settings, "ops_report_token", OPS_TOKEN)
    monkeypatch.setattr(settings, "ops_allowed_ips", "")

    bad_token = "wrong-token-should-never-appear-in-logs"
    resp = client.get("/ops/check", headers=_auth(bad_token))
    assert resp.status_code == 401
    with SessionLocal() as db:
        latest = db.query(AdminLog).filter_by(action="ops.auth.failed").order_by(AdminLog.id.desc()).first()
        assert latest is not None
        assert bad_token not in latest.detail
        assert OPS_TOKEN not in latest.detail

    # Missing Bearer scheme
    assert client.get("/ops/check", headers={"Authorization": OPS_TOKEN}).status_code == 401

    # Valid token returns 200 with Cache-Control: no-store
    ok = client.get("/ops/check", headers=_auth())
    assert ok.status_code == 200
    assert ok.headers.get("cache-control") == "no-store"

    # IP allowlist blocks non-matching client IP
    monkeypatch.setattr(settings, "ops_allowed_ips", "10.0.0.0/8")
    denied = client.get("/ops/check", headers=_auth())
    assert denied.status_code == 403

    # CIDR matching TestClient ("testclient" is not an IP, so also verify helper directly)
    from app.api.ops import _ip_allowed
    assert _ip_allowed("203.0.113.5", "203.0.113.0/24") is True
    assert _ip_allowed("203.0.113.5", "198.51.100.1,203.0.113.5") is True
    assert _ip_allowed("203.0.113.6", "203.0.113.5") is False


def test_excluded_accounts_separated_and_no_pii_leak(client, monkeypatch):
    test_token_uuid = str(uuid.uuid4())
    monkeypatch.setattr(settings, "ops_report_token", OPS_TOKEN)
    monkeypatch.setattr(settings, "ops_allowed_ips", "")
    monkeypatch.setattr(settings, "store_test_account_tokens", test_token_uuid)
    monkeypatch.setattr(settings, "waffo_test_account_tokens", "")

    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    secret_phone = "13899887766"
    secret_text = "ULTRA_SECRET_STUDENT_QUESTION_XYZ"
    secret_nick = "SECRET_NICKNAME_ABC"

    with SessionLocal.begin() as db:
        # Baseline formal snapshot before inserting our test rows
        fam_ok, gd_ok, stu_ok, conv_ok, _ = _create_family_records(
            db,
            phone=secret_phone,
            channel="googleplay",
            user_msg_content=secret_text,
            msg_count=2,
            created_at=now,
        )
        gd_ok.nickname = secret_nick
        fam_rev, _, _, _, _ = _create_family_records(
            db,
            phone="13800001112",
            is_review=True,
            msg_count=3,
            created_at=now,
        )
        fam_dis, _, _, _, _ = _create_family_records(
            db,
            phone="13800001113",
            access_disabled=True,
            msg_count=4,
            created_at=now,
        )
        fam_tst, _, _, _, _ = _create_family_records(
            db,
            phone="13800001114",
            store_token=test_token_uuid,
            msg_count=5,
            created_at=now,
        )
        # Formal production event vs test event
        db.add(
            AnalyticsEvent(
                key=f"{fam_ok.id}:tx:prod:{uuid.uuid4().hex[:8]}",
                name="payment_confirmed",
                family_id=fam_ok.id,
                source="server",
                occurred_at=now,
                properties=json.dumps({"environment": "production", "provider": "waffo"}),
            )
        )
        db.add(
            AnalyticsEvent(
                key=f"{fam_tst.id}:tx:test:{uuid.uuid4().hex[:8]}",
                name="payment_confirmed",
                family_id=fam_tst.id,
                source="server",
                occurred_at=now,
                properties=json.dumps({"environment": "test", "provider": "waffo"}),
            )
        )

    before_check = client.get("/ops/check?hours=1", headers=_auth())
    assert before_check.status_code == 200
    data = before_check.json()

    excl = data["excluded_accounts"]
    assert excl["review"]["total_families"] >= 1
    assert excl["review"]["messages"] >= 3
    assert excl["disabled"]["total_families"] >= 1
    assert excl["disabled"]["messages"] >= 4
    assert excl["test_payment"]["total_families"] >= 1
    assert excl["test_payment"]["messages"] >= 5
    assert excl["test_payment"]["test_payment_events"] >= 1
    assert excl["total_excluded_families"] >= 3

    # Formal metrics include the formal production payment event, not excluded families
    assert data["key_metrics"]["billing"]["payment_confirmed"] >= 1

    # PII regression checks
    dumped = json.dumps(data, ensure_ascii=False)
    for sensitive in (secret_phone, secret_text, secret_nick, OPS_TOKEN, test_token_uuid):
        assert sensitive not in dumped


def test_http_metrics_middleware_and_5xx_alert(client, monkeypatch):
    monkeypatch.setattr(settings, "ops_report_token", OPS_TOKEN)
    monkeypatch.setattr(settings, "ops_allowed_ips", "")
    ops_metrics.reset_memory_metrics()

    # Record a mix of requests through middleware, plus synthetic 5xx route spikes
    assert client.get("/health").status_code == 200
    # Unmatched 404 should record as UNMATCHED (never raw query string or arbitrary path)
    assert client.get("/nonexistent-ops-probe-999?secret=abc123").status_code == 404

    now_min = (int(dt.datetime.now(dt.timezone.utc).timestamp()) // 60) * 60
    ops_metrics._record("POST", "/chat", 500, 120.5)
    for _ in range(5):
        ops_metrics._record("POST", "/chat", 502, 200.0)
    ops_metrics.flush_http_metrics()

    # Calling /ops/check must not count itself in total_requests
    resp = client.get("/ops/check?hours=1", headers=_auth())
    assert resp.status_code == 200
    payload = resp.json()
    traffic = payload["http_traffic"]
    assert traffic["error_5xx_count"] >= 6
    assert any(r["route"] == "/chat" and r["method"] == "POST" for r in traffic["top_5xx_routes"])
    assert any(a["code"] == "HTTP_5XX_SPIKE" for a in payload["alerts"])

    dumped = json.dumps(payload, ensure_ascii=False)
    assert "secret=abc123" not in dumped
    assert "/nonexistent-ops-probe-999" not in dumped

    # Cleanup synthetic 5xx rows so other tests remain clean
    with SessionLocal.begin() as db:
        db.query(OpsHttpMinute).filter(
            OpsHttpMinute.minute_ts == now_min,
            OpsHttpMinute.route == "/chat",
            OpsHttpMinute.status_class == "5xx",
        ).delete()


def test_full_report_currencies_costs_alerts_and_date(client, monkeypatch):
    monkeypatch.setattr(settings, "ops_report_token", OPS_TOKEN)
    monkeypatch.setattr(settings, "ops_allowed_ips", "")
    monkeypatch.setattr(settings, "ops_host_snapshot_path", "")

    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    today_local = (now + dt.timedelta(hours=settings.tz_offset_hours)).date()

    with SessionLocal.begin() as db:
        fam, gd, stu, conv, msgs = _create_family_records(
            db,
            phone=f"137{uuid.uuid4().int % 10**8:08d}",
            channel="wechat",
            msg_count=12,
            msg_fence_action="failed",
            created_at=now,
        )
        # Domestic CNY order (paid) + stuck pending order
        db.add(
            SubscriptionOrder(
                family_id=fam.id,
                kind="subscription",
                amount=66.0,
                amount_cents=6600,
                status="paid",
                provider="wechat",
                created_at=now,
            )
        )
        db.add(
            SubscriptionOrder(
                family_id=fam.id,
                kind="subscription",
                amount=66.0,
                amount_cents=6600,
                status="pending",
                provider="wechat",
                created_at=now - dt.timedelta(minutes=45),
            )
        )
        # Overseas USD store transaction (must not be mixed with CNY)
        db.add(
            StoreTransaction(
                family_id=fam.id,
                channel="appstore",
                transaction_id=f"tx-{uuid.uuid4().hex[:10]}",
                chain_key=f"chain-{uuid.uuid4().hex[:10]}",
                product_id="monthly_1",
                expires_at=now + dt.timedelta(days=30),
                state="active",
                price_milliunits=9990,
                currency="USD",
                created_at=now,
            )
        )
        # Store callback backlog alert
        db.add(
            StoreEvent(
                event_key=f"ev-{uuid.uuid4().hex[:12]}",
                channel="appstore",
                encrypted_reference="enc-ref-hidden",
                processed=False,
                attempts=4,
                created_at=now - dt.timedelta(minutes=20),
            )
        )
        # Stuck image job
        db.add(
            ImageJob(
                message_id=msgs[0].id,
                student_id=stu.id,
                state="queued",
                snapshot_json="{}",
                error="",
                created_at=now - dt.timedelta(minutes=20),
            )
        )
        # Open message report & pending deletion & blocked admin login
        db.add(
            FenceFeedback(
                student_id=stu.id,
                conversation_id=conv.id,
                message_id=msgs[0].id,
                reporter_role="student",
                reporter_id=stu.id,
                kind="message_report",
                note="举报说明不应泄露",
                status="open",
                created_at=now,
            )
        )
        db.add(AccountDeletionRequest(family_id=fam.id, guardian_id=gd.id, created_at=now))
        db.add(AdminLog(admin="attacker", action="admin.login.blocked", detail="ip=1.2.3.4", created_at=now))
        # UsageLog with zero cost (should estimate from PRICE_PER_MTOK) + explicit cost
        db.add(
            UsageLog(
                student_id=stu.id,
                purpose="chat",
                provider="glm",
                model="glm-4-flash",
                tokens_in=100_000,
                tokens_out=50_000,
                cost=0.0,
                created_at=now,
            )
        )
        db.add(
            UsageLog(
                student_id=stu.id,
                purpose="image_generate",
                provider="image",
                model="wanx",
                tokens_in=0,
                tokens_out=0,
                cost=0.5,
                created_at=now,
            )
        )
        # Security notification & fence event
        db.add(Notification(family_id=fam.id, type="security", title="安全提醒", created_at=now))
        db.add(
            FenceEvent(
                student_id=stu.id,
                conversation_id=conv.id,
                stage="policy",
                decision="reject",
                category="sensitive",
                created_at=now,
            )
        )
        fam_id = fam.id
        stu_id = stu.id

    resp = client.get(
        f"/ops/report?date={today_local.isoformat()}&include_performance=true&include_funnels=true&funnel_days=7",
        headers=_auth(),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["meta"]["window_mode"] == "date"
    assert data["meta"]["target_date"] == today_local.isoformat()
    assert data["status"] == "critical"

    # Separate currencies
    rev = data["subscriptions_and_billing"]["revenue_by_currency_window"]
    assert rev.get("CNY", 0) >= 66.0
    assert rev.get("USD", 0) >= 9.99

    # LLM & image SQL cost aggregation
    cost = data["llm_and_cost"]["window"]
    assert cost["total_calls"] >= 2
    assert cost["estimated_cost_cny"] >= 0.5

    # Host fallback when snapshot path is empty
    assert data["host"]["source"] == "process_fallback"
    assert data["host"]["host_collector_configured"] is False

    # Expected alerts triggered (CHAT_FAILURE_HIGH may be diluted by earlier tests in shared session DB,
    # so assert failed_messages count here and verify alert threshold deterministically below).
    assert data["growth_and_activity"]["current"]["failed_messages"] >= 12
    alert_codes = {a["code"] for a in data["alerts"]}
    for expected in (
        "STORE_CALLBACK_BACKLOG",
        "IMAGE_JOB_STUCK",
        "PENDING_ORDER_STUCK",
        "ADMIN_LOGIN_BLOCKED",
        "MODERATION_BACKLOG",
    ):
        assert expected in alert_codes, f"missing alert {expected} in {alert_codes}"

    chat_status, chat_alerts = ops_report.evaluate_alerts(
        db_health={"ok": True, "latency_ms": 1.0},
        bg_tasks={"skipped_in_test": True, "tasks": {}},
        host={"host_collector_configured": False, "stale": False},
        http_traffic={"error_5xx_count": 0, "error_5xx_rate": 0.0},
        activity={"user_messages": 20, "chat_failure_rate": 0.25},
        billing_health={"alert": False, "channels": []},
        ops_queue={
            "image_jobs": {"stuck_over_10m": 0},
            "pending_orders_stuck_over_30m": 0,
            "admin_login_blocked": 0,
            "open_message_reports": 0,
            "pending_account_deletions": 0,
        },
    )
    assert chat_status == "critical"
    assert any(a["code"] == "CHAT_FAILURE_HIGH" and a["severity"] == "critical" for a in chat_alerts)

    # No sensitive notes/encrypted refs leaked
    dumped = json.dumps(data, ensure_ascii=False)
    assert "enc-ref-hidden" not in dumped
    assert "举报说明不应泄露" not in dumped

    # Performance & funnels sections present
    assert "performance_summary" in data
    assert "funnels_summary" in data
    assert data["funnels_summary"]["activation"]["window_days"] == 7

    # Cleanup backlog test records so rolling checks remain clean
    with SessionLocal.begin() as db:
        db.query(StoreEvent).filter(StoreEvent.encrypted_reference == "enc-ref-hidden").delete()
        db.query(ImageJob).filter(ImageJob.student_id == stu_id).delete()
        db.query(SubscriptionOrder).filter(
            SubscriptionOrder.family_id == fam_id, SubscriptionOrder.status == "pending"
        ).delete()
        db.query(FenceFeedback).filter(FenceFeedback.student_id == stu_id).delete()
        db.query(AccountDeletionRequest).filter(AccountDeletionRequest.family_id == fam_id).delete()
        db.query(AdminLog).filter(AdminLog.admin == "attacker").delete()


def test_host_snapshot_fresh_stale_and_alerts(client, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ops_report_token", OPS_TOKEN)
    monkeypatch.setattr(settings, "ops_allowed_ips", "")
    snap_file = tmp_path / "ops-host-snapshot.json"
    monkeypatch.setattr(settings, "ops_host_snapshot_path", str(snap_file))
    monkeypatch.setattr(settings, "ops_host_snapshot_max_age_seconds", 300)

    # Missing file -> snapshot_error + HOST_SNAPSHOT_STALE
    missing = client.get("/ops/check", headers=_auth()).json()
    assert missing["host"]["source"] == "snapshot_error"
    assert missing["host"]["stale"] is True
    assert any(a["code"] == "HOST_SNAPSHOT_STALE" for a in missing["alerts"])

    # Stale snapshot with unhealthy service, high disk/mem, expiring cert, stale backup
    old_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=20)).isoformat()
    snap_file.write_text(
        json.dumps(
            {
                "generated_at": old_ts,
                "cpu": {"count": 2, "load_avg": [0.5, 0.4, 0.3], "usage_pct": 25.0},
                "memory": {"total_bytes": 1000, "available_bytes": 40, "used_pct": 96.0},
                "disks": [{"path": "/", "total_bytes": 1000, "free_bytes": 100, "used_pct": 90.0}],
                "services": [{"name": "caddy", "active_state": "failed", "n_restarts": 3}],
                "tls_certs": [{"host": "gker.net", "days_remaining": 2.0}],
                "backup": {"configured": True, "stale": True, "age_hours": 30.0, "max_age_hours": 26.0},
            }
        ),
        encoding="utf-8",
    )
    resp = client.get("/ops/check", headers=_auth()).json()
    codes = {a["code"] for a in resp["alerts"]}
    for expected in (
        "HOST_SNAPSHOT_STALE",
        "HOST_SERVICE_DOWN",
        "HOST_DISK_HIGH",
        "HOST_MEM_HIGH",
        "TLS_CERT_EXPIRING",
        "BACKUP_STALE",
    ):
        assert expected in codes, f"missing {expected} in {codes}"


def test_collect_host_ops_script_atomic_and_backup(tmp_path):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    dump_file = backup_dir / "db-latest.dump"
    dump_file.write_bytes(b"PGDMP")
    out_file = tmp_path / "snapshot.json"

    script = pathlib.Path(__file__).resolve().parents[1] / "tools" / "collect_host_ops.py"
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--output",
            str(out_file),
            "--disk-paths",
            str(tmp_path),
            "--backup-dir",
            str(backup_dir),
            "--backup-max-age-hours",
            "26",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert out_file.is_file()
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert "generated_at" in data
    assert data["disks"][0]["path"] == str(tmp_path)
    assert data["backup"]["configured"] is True
    assert data["backup"]["stale"] is False
    assert data["backup"]["latest_file"] == "db-latest.dump"


def test_ops_http_minutes_migration_roundtrip(tmp_path):
    db_file = tmp_path / "mig.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{db_file}", "ENV": "test"}
    server_dir = pathlib.Path(__file__).resolve().parents[1]
    alembic = server_dir / ".venv" / "bin" / "alembic"
    if not alembic.is_file():
        pytest.skip("venv alembic not found")

    up = subprocess.run([str(alembic), "upgrade", "head"], cwd=server_dir, env=env, capture_output=True, text=True)
    assert up.returncode == 0, up.stderr

    down = subprocess.run([str(alembic), "downgrade", "-1"], cwd=server_dir, env=env, capture_output=True, text=True)
    assert down.returncode == 0, down.stderr

    up2 = subprocess.run([str(alembic), "upgrade", "head"], cwd=server_dir, env=env, capture_output=True, text=True)
    assert up2.returncode == 0, up2.stderr

    cur = subprocess.run([str(alembic), "current"], cwd=server_dir, env=env, capture_output=True, text=True)
    assert "e2f4a6b8c0d1" in cur.stdout
