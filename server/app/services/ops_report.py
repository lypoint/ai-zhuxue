"""Read-only operations check and daily report aggregation service.

All output strictly contains aggregate counts, distributions, latency quantiles,
and health flags; no PII, message content, phone numbers, tokens, or raw logs.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import shutil
import time
from collections import Counter, defaultdict

from fastapi import HTTPException
from sqlalchemy import case, func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .. import ops_metrics
from ..config import settings
from ..local_time import as_utc
from ..models import (
    AccountDeletionRequest,
    ActiveTime,
    AdminLog,
    AnalyticsEvent,
    ChannelTeacherDefault,
    Conversation,
    Family,
    FenceEvent,
    FenceFeedback,
    Guardian,
    HeartbeatReport,
    ImageJob,
    LLMGroup,
    MediaAsset,
    Message,
    Notification,
    OpsHttpMinute,
    StoreAccount,
    StoreSubscription,
    StoreTransaction,
    Student,
    StudentDevice,
    Subscription,
    SubscriptionOrder,
    UsageLog,
)
from .llm import PRICE_PER_MTOK
from .store_billing import notification_health

# Default alert thresholds
DB_SLOW_MS = 500.0
DISK_WARN_PCT = 85.0
DISK_CRIT_PCT = 95.0
MEM_WARN_PCT = 85.0
MEM_CRIT_PCT = 95.0
TLS_WARN_DAYS = 14
TLS_CRIT_DAYS = 3
HTTP_5XX_MIN_COUNT = 5
HTTP_5XX_WARN_RATE = 0.02
HTTP_5XX_CRIT_RATE = 0.10
CHAT_FAIL_MIN_MESSAGES = 10
CHAT_FAIL_WARN_RATE = 0.05
CHAT_FAIL_CRIT_RATE = 0.20
IMAGE_STUCK_SECONDS = 600
PENDING_ORDER_STUCK_SECONDS = 1800
STORE_STALE_REFRESH_SECONDS = 86400


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _db_dt(value: dt.datetime, db: Session) -> dt.datetime:
    utc_val = as_utc(value)
    if db.get_bind().dialect.name == "sqlite":
        return utc_val.replace(tzinfo=None)
    return utc_val


def _delta_pct(current: float, previous: float) -> float | None:
    if previous == 0:
        return None
    return round((current - previous) / previous, 4)


def _rate(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def _test_account_tokens() -> set[str]:
    return {
        token.strip().lower()
        for raw in (settings.store_test_account_tokens, settings.waffo_test_account_tokens)
        for token in raw.split(",")
        if token.strip()
    }


def classify_excluded_families(db: Session) -> dict[str, set[int]]:
    """Return family ID sets for review, disabled, and test-payment accounts."""
    review_ids = {
        row[0]
        for row in db.query(Guardian.family_id)
        .filter(Guardian.is_review.is_(True))
        .distinct()
        .all()
    }
    disabled_ids = {
        row[0]
        for row in db.query(Family.id)
        .filter(Family.access_disabled.is_(True))
        .all()
    }
    tokens = _test_account_tokens()
    test_payment_ids: set[int] = set()
    if tokens:
        test_payment_ids = {
            row[0]
            for row in db.query(StoreAccount.family_id)
            .filter(func.lower(StoreAccount.account_token).in_(tokens))
            .all()
        }
    return {
        "review": review_ids,
        "disabled": disabled_ids,
        "test_payment": test_payment_ids,
        "all": review_ids | disabled_ids | test_payment_ids,
    }


def _apply_include(query, col, included_ids: set[int]):
    if not included_ids:
        return query.filter(text("1 = 0"))
    return query.filter(col.in_(included_ids))


def _apply_exclude(query, col, excluded_ids: set[int]):
    if not excluded_ids:
        return query
    return query.filter(~col.in_(excluded_ids))


def _days_in_window(start_utc: dt.datetime, end_utc: dt.datetime) -> list[str]:
    offset = dt.timedelta(hours=settings.tz_offset_hours)
    first = (as_utc(start_utc) + offset).date()
    last = (as_utc(end_utc) - dt.timedelta(microseconds=1) + offset).date()
    days = []
    cur = first
    while cur <= last:
        days.append(cur.isoformat())
        cur += dt.timedelta(days=1)
    return days


def check_database(db: Session) -> dict:
    dialect = db.get_bind().dialect.name
    start = time.monotonic()
    try:
        db.execute(text("SELECT 1")).scalar()
        latency_ms = round((time.monotonic() - start) * 1000.0, 2)
    except SQLAlchemyError as exc:
        return {
            "ok": False,
            "dialect": dialect,
            "latency_ms": round((time.monotonic() - start) * 1000.0, 2),
            "error": type(exc).__name__,
        }

    info: dict = {"ok": True, "dialect": dialect, "latency_ms": latency_ms}
    if dialect == "postgresql":
        try:
            size_bytes = db.execute(text("SELECT pg_database_size(current_database())")).scalar()
            total_conns, active_conns = db.execute(
                text(
                    "SELECT COUNT(*), COUNT(*) FILTER (WHERE state = 'active') "
                    "FROM pg_stat_activity WHERE datname = current_database()"
                )
            ).one()
            max_conns_raw = db.execute(text("SHOW max_connections")).scalar()
            info.update(
                size_bytes=int(size_bytes) if size_bytes is not None else None,
                connections_total=int(total_conns or 0),
                connections_active=int(active_conns or 0),
                max_connections=int(max_conns_raw) if max_conns_raw is not None else None,
            )
        except SQLAlchemyError:
            pass
    return info


def check_background_tasks() -> dict:
    from .. import main as app_main

    if settings.env == "test":
        return {
            "skipped_in_test": True,
            "tasks": {name: "skipped_in_test" for name in app_main.BACKGROUND_TASKS},
        }
    tasks: dict[str, str] = {}
    for name, task in app_main.BACKGROUND_TASKS.items():
        if task is None:
            tasks[name] = "not_started"
        elif task.done():
            tasks[name] = "cancelled" if task.cancelled() else "stopped"
        else:
            tasks[name] = "running"
    return {"skipped_in_test": False, "tasks": tasks}


def read_host_metrics(now_utc: dt.datetime) -> dict:
    path_str = settings.ops_host_snapshot_path.strip()
    if path_str:
        snap_path = pathlib.Path(path_str)
        try:
            data = json.loads(snap_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("snapshot root must be a JSON object")
            gen_raw = data.get("generated_at")
            age_seconds: int | None = None
            stale = True
            if isinstance(gen_raw, str):
                gen_at = as_utc(dt.datetime.fromisoformat(gen_raw.replace("Z", "+00:00")))
                age_seconds = max(0, int((as_utc(now_utc) - gen_at).total_seconds()))
                stale = age_seconds > settings.ops_host_snapshot_max_age_seconds
            return {
                **data,
                "source": "snapshot",
                "host_collector_configured": True,
                "snapshot_age_seconds": age_seconds,
                "stale": stale,
            }
        except (OSError, ValueError, TypeError) as exc:
            return {
                "source": "snapshot_error",
                "host_collector_configured": True,
                "snapshot_age_seconds": None,
                "stale": True,
                "error": type(exc).__name__,
            }

    load_avg: list[float] | None = None
    if hasattr(os, "getloadavg"):
        try:
            load_avg = [round(v, 2) for v in os.getloadavg()]
        except OSError:
            load_avg = None
    disks = []
    try:
        usage = shutil.disk_usage(".")
        disks.append(
            {
                "path": ".",
                "total_bytes": usage.total,
                "free_bytes": usage.free,
                "used_pct": round((usage.total - usage.free) / usage.total * 100.0, 2) if usage.total else 0.0,
            }
        )
    except OSError:
        pass
    return {
        "source": "process_fallback",
        "host_collector_configured": False,
        "stale": False,
        "snapshot_age_seconds": None,
        "cpu": {"count": os.cpu_count(), "load_avg": load_avg, "usage_pct": None},
        "memory": None,
        "disks": disks,
        "services": None,
        "timers": None,
        "journal_errors": None,
        "backup": None,
        "tls_certs": None,
    }


def query_http_traffic(db: Session, start_utc: dt.datetime, end_utc: dt.datetime) -> dict:
    ops_metrics.flush_http_metrics(db)
    start_ts = (int(as_utc(start_utc).timestamp()) // 60) * 60
    end_ts = int(as_utc(end_utc).timestamp())

    rows = (
        db.query(
            OpsHttpMinute.status_class,
            func.sum(OpsHttpMinute.count),
            func.sum(OpsHttpMinute.latency_sum_ms),
            func.max(OpsHttpMinute.latency_max_ms),
        )
        .filter(OpsHttpMinute.minute_ts >= start_ts, OpsHttpMinute.minute_ts <= end_ts)
        .group_by(OpsHttpMinute.status_class)
        .all()
    )
    by_status = {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0}
    total = 0
    lat_sum = 0.0
    lat_max = 0.0
    for s_cls, cnt, s_lat, m_lat in rows:
        c = int(cnt or 0)
        if s_cls in by_status:
            by_status[s_cls] += c
        else:
            by_status[s_cls] = c
        total += c
        lat_sum += float(s_lat or 0.0)
        lat_max = max(lat_max, float(m_lat or 0.0))

    top_5xx_rows = (
        db.query(
            OpsHttpMinute.method,
            OpsHttpMinute.route,
            func.sum(OpsHttpMinute.count).label("cnt"),
        )
        .filter(
            OpsHttpMinute.minute_ts >= start_ts,
            OpsHttpMinute.minute_ts <= end_ts,
            OpsHttpMinute.status_class == "5xx",
        )
        .group_by(OpsHttpMinute.method, OpsHttpMinute.route)
        .order_by(func.sum(OpsHttpMinute.count).desc())
        .limit(5)
        .all()
    )
    err_5xx = by_status.get("5xx", 0)
    return {
        "total_requests": total,
        "by_status_class": by_status,
        "error_5xx_count": err_5xx,
        "error_5xx_rate": _rate(err_5xx, total),
        "avg_latency_ms": round(lat_sum / total, 2) if total else None,
        "max_latency_ms": round(lat_max, 2) if total else None,
        "top_5xx_routes": [
            {"method": method, "route": route, "count": int(cnt or 0)}
            for method, route, cnt in top_5xx_rows
        ],
    }


def _activity_counts(
    db: Session,
    start_dt: dt.datetime,
    end_dt: dt.datetime,
    start_utc: dt.datetime,
    end_utc: dt.datetime,
    *,
    excluded_ids: set[int] | None = None,
    included_ids: set[int] | None = None,
) -> dict:
    def filter_fam(q, col):
        if included_ids is not None:
            return _apply_include(q, col, included_ids)
        return _apply_exclude(q, col, excluded_ids or set())

    fam_q = filter_fam(
        db.query(Family.registration_channel, func.count(Family.id)).filter(
            Family.created_at >= start_dt, Family.created_at < end_dt
        ),
        Family.id,
    )
    by_channel = {
        (ch or "unknown"): int(cnt or 0)
        for ch, cnt in fam_q.group_by(Family.registration_channel).all()
    }
    new_families = sum(by_channel.values())

    new_students = int(
        filter_fam(
            db.query(func.count(Student.id)).filter(
                Student.created_at >= start_dt, Student.created_at < end_dt
            ),
            Student.family_id,
        ).scalar()
        or 0
    )

    new_devices = int(
        filter_fam(
            db.query(func.count(StudentDevice.id))
            .join(Student, Student.id == StudentDevice.student_id)
            .filter(StudentDevice.created_at >= start_dt, StudentDevice.created_at < end_dt),
            Student.family_id,
        ).scalar()
        or 0
    )

    msg_rows = filter_fam(
        db.query(Message.role, Message.fence_action, func.count(Message.id))
        .join(Conversation, Conversation.id == Message.conversation_id)
        .join(Student, Student.id == Conversation.student_id)
        .filter(Message.created_at >= start_dt, Message.created_at < end_dt),
        Student.family_id,
    ).group_by(Message.role, Message.fence_action).all()

    user_messages = 0
    assistant_messages = 0
    failed_messages = 0
    pending_messages = 0
    for role, action, cnt in msg_rows:
        c = int(cnt or 0)
        if role == "user":
            user_messages += c
            if action == "failed":
                failed_messages += c
            elif action == "pending":
                pending_messages += c
        elif role == "assistant":
            assistant_messages += c

    msg_active_pairs = filter_fam(
        db.query(Student.family_id, Student.id)
        .join(Conversation, Conversation.student_id == Student.id)
        .join(Message, Message.conversation_id == Conversation.id)
        .filter(Message.role == "user", Message.created_at >= start_dt, Message.created_at < end_dt)
        .distinct(),
        Student.family_id,
    ).all()
    msg_active_families = {r[0] for r in msg_active_pairs}
    msg_active_students = {r[1] for r in msg_active_pairs}

    hb_rows = filter_fam(
        db.query(Student.family_id, Student.id, func.sum(HeartbeatReport.seconds))
        .join(Student, Student.id == HeartbeatReport.student_id)
        .filter(HeartbeatReport.ended_at >= start_dt, HeartbeatReport.ended_at < end_dt)
        .group_by(Student.family_id, Student.id),
        Student.family_id,
    ).all()
    hb_active_families = {r[0] for r in hb_rows}
    hb_active_students = {r[1] for r in hb_rows}
    hb_seconds = sum(int(r[2] or 0) for r in hb_rows)

    # Also read legacy ActiveTime when business window covers full days and heartbeat_reports has no rows
    at_seconds = 0
    if hb_seconds == 0:
        days = _days_in_window(start_utc, end_utc)
        if days:
            at_seconds = int(
                filter_fam(
                    db.query(func.coalesce(func.sum(ActiveTime.seconds), 0))
                    .join(Student, Student.id == ActiveTime.student_id)
                    .filter(ActiveTime.day.in_(days)),
                    Student.family_id,
                ).scalar()
                or 0
            )
    learning_seconds = hb_seconds if hb_seconds > 0 else at_seconds

    return {
        "new_families": new_families,
        "new_families_by_channel": by_channel,
        "new_students": new_students,
        "new_devices": new_devices,
        "active_families": len(msg_active_families | hb_active_families),
        "active_students": len(msg_active_students | hb_active_students),
        "active_families_chat": len(msg_active_families),
        "active_students_heartbeat": len(hb_active_students),
        "user_messages": user_messages,
        "assistant_messages": assistant_messages,
        "failed_messages": failed_messages,
        "pending_messages": pending_messages,
        "chat_failure_rate": _rate(failed_messages, user_messages),
        "learning_minutes": round(learning_seconds / 60.0, 1),
    }


def _analytics_event_counts(
    db: Session,
    start_dt: dt.datetime,
    end_dt: dt.datetime,
    excluded_ids: set[int],
    *,
    production_only: bool = True,
) -> dict[str, int]:
    rows = _apply_exclude(
        db.query(AnalyticsEvent.name, AnalyticsEvent.properties)
        .filter(
            AnalyticsEvent.source == "server",
            AnalyticsEvent.name.in_(["payment_confirmed", "subscription_activated", "entitlement_revoked"]),
            AnalyticsEvent.occurred_at >= start_dt,
            AnalyticsEvent.occurred_at < end_dt,
        ),
        AnalyticsEvent.family_id,
        excluded_ids,
    ).all()
    counts = {"payment_confirmed": 0, "subscription_activated": 0, "entitlement_revoked": 0}
    for name, raw_props in rows:
        if production_only and name in {"payment_confirmed", "subscription_activated"}:
            try:
                props = json.loads(raw_props or "{}")
            except (ValueError, TypeError):
                props = {}
            if props.get("environment") != "production":
                continue
        counts[name] = counts.get(name, 0) + 1
    return counts


def _ops_queue_snapshot(
    db: Session,
    start_dt: dt.datetime,
    end_dt: dt.datetime,
    now_dt: dt.datetime,
    excluded_ids: set[int],
) -> dict:
    # Fence events (policy stage, formal families)
    fence_rows = _apply_exclude(
        db.query(FenceEvent.decision, func.count(FenceEvent.id))
        .join(Student, Student.id == FenceEvent.student_id)
        .filter(
            FenceEvent.stage == "policy",
            FenceEvent.created_at >= start_dt,
            FenceEvent.created_at < end_dt,
        ),
        Student.family_id,
        excluded_ids,
    ).group_by(FenceEvent.decision).all()
    fence_by_decision = {dec: int(cnt or 0) for dec, cnt in fence_rows}

    security_notifications = int(
        _apply_exclude(
            db.query(func.count(Notification.id)).filter(
                Notification.type == "security",
                Notification.created_at >= start_dt,
                Notification.created_at < end_dt,
            ),
            Notification.family_id,
            excluded_ids,
        ).scalar()
        or 0
    )

    open_fb_rows = (
        db.query(FenceFeedback.kind, func.count(FenceFeedback.id))
        .filter(FenceFeedback.status == "open")
        .group_by(FenceFeedback.kind)
        .all()
    )
    open_fb = {kind: int(cnt or 0) for kind, cnt in open_fb_rows}

    pending_deletions = int(
        db.query(func.count(AccountDeletionRequest.family_id))
        .filter(AccountDeletionRequest.completed_at.is_(None))
        .scalar()
        or 0
    )

    admin_rows = (
        db.query(AdminLog.action, func.count(AdminLog.id))
        .filter(
            AdminLog.created_at >= start_dt,
            AdminLog.created_at < end_dt,
            AdminLog.action.in_(["admin.login.failed", "admin.login.blocked", "admin.session.invalid", "ops.auth.failed", "ops.auth.ip_denied"]),
        )
        .group_by(AdminLog.action)
        .all()
    )
    security_admin = {action: int(cnt or 0) for action, cnt in admin_rows}

    # Image jobs backlog & window counts
    stuck_cutoff = now_dt - dt.timedelta(seconds=IMAGE_STUCK_SECONDS)
    active_job_counts = dict(
        db.query(ImageJob.state, func.count(ImageJob.id))
        .filter(ImageJob.state.in_(["queued", "running"]))
        .group_by(ImageJob.state)
        .all()
    )
    stuck_jobs = int(
        db.query(func.count(ImageJob.id))
        .filter(
            ImageJob.state.in_(["queued", "running"]),
            func.coalesce(ImageJob.started_at, ImageJob.created_at) < stuck_cutoff,
        )
        .scalar()
        or 0
    )
    window_job_counts = {
        state: int(cnt or 0)
        for state, cnt in _apply_exclude(
            db.query(ImageJob.state, func.count(ImageJob.id))
            .join(Student, Student.id == ImageJob.student_id)
            .filter(ImageJob.created_at >= start_dt, ImageJob.created_at < end_dt),
            Student.family_id,
            excluded_ids,
        )
        .group_by(ImageJob.state)
        .all()
    }

    # Pending payment orders stuck
    order_cutoff = now_dt - dt.timedelta(seconds=PENDING_ORDER_STUCK_SECONDS)
    pending_orders_stuck = int(
        _apply_exclude(
            db.query(func.count(SubscriptionOrder.id)).filter(
                SubscriptionOrder.status == "pending",
                SubscriptionOrder.provider.in_(["wechat", "waffo"]),
                SubscriptionOrder.created_at < order_cutoff,
            ),
            SubscriptionOrder.family_id,
            excluded_ids,
        ).scalar()
        or 0
    )

    return {
        "fence_window": fence_by_decision,
        "security_notifications_window": security_notifications,
        "open_false_positive_feedback": open_fb.get("false_positive", 0),
        "open_message_reports": open_fb.get("message_report", 0),
        "pending_account_deletions": pending_deletions,
        "admin_login_failed": security_admin.get("admin.login.failed", 0),
        "admin_login_blocked": security_admin.get("admin.login.blocked", 0),
        "admin_session_invalid": security_admin.get("admin.session.invalid", 0),
        "ops_auth_failed": security_admin.get("ops.auth.failed", 0) + security_admin.get("ops.auth.ip_denied", 0),
        "image_jobs": {
            "queued_backlog": int(active_job_counts.get("queued", 0)),
            "running_backlog": int(active_job_counts.get("running", 0)),
            "stuck_over_10m": stuck_jobs,
            "ready_window": window_job_counts.get("ready", 0),
            "failed_window": window_job_counts.get("failed", 0),
        },
        "pending_orders_stuck_over_30m": pending_orders_stuck,
    }


def build_excluded_accounts(
    db: Session,
    excluded: dict[str, set[int]],
    start_utc: dt.datetime,
    end_utc: dt.datetime,
    *,
    full: bool = False,
) -> dict:
    start_dt = _db_dt(start_utc, db)
    end_dt = _db_dt(end_utc, db)
    result: dict = {"total_excluded_families": len(excluded["all"])}

    for bucket in ("review", "disabled", "test_payment"):
        fam_ids = excluded[bucket]
        if not fam_ids:
            entry: dict = {
                "total_families": 0,
                "new_families": 0,
                "active_families": 0,
                "messages": 0,
                "learning_minutes": 0.0,
            }
        else:
            act = _activity_counts(db, start_dt, end_dt, start_utc, end_utc, included_ids=fam_ids)
            entry = {
                "total_families": len(fam_ids),
                "new_families": act["new_families"],
                "active_families": act["active_families"],
                "messages": act["user_messages"],
                "learning_minutes": act["learning_minutes"],
            }

        if bucket == "test_payment":
            # Also count non-production payment/subscription events across all families.
            ev_rows = (
                db.query(AnalyticsEvent.name, AnalyticsEvent.properties)
                .filter(
                    AnalyticsEvent.source == "server",
                    AnalyticsEvent.name.in_(["payment_confirmed", "subscription_activated"]),
                    AnalyticsEvent.occurred_at >= start_dt,
                    AnalyticsEvent.occurred_at < end_dt,
                )
                .all()
            )
            test_events = 0
            for _, raw_props in ev_rows:
                try:
                    props = json.loads(raw_props or "{}")
                except (ValueError, TypeError):
                    props = {}
                if props.get("environment") != "production":
                    test_events += 1
            entry["test_payment_events"] = test_events
            if full:
                demo_orders = int(
                    db.query(func.count(SubscriptionOrder.id))
                    .filter(
                        or_(
                            SubscriptionOrder.provider.in_(["demo", "mock"]),
                            SubscriptionOrder.family_id.in_(fam_ids) if fam_ids else text("1 = 0"),
                        ),
                        SubscriptionOrder.kind.in_(["subscription", "seat_add"]),
                        SubscriptionOrder.status == "paid",
                        SubscriptionOrder.created_at >= start_dt,
                        SubscriptionOrder.created_at < end_dt,
                    )
                    .scalar()
                    or 0
                )
                test_store_subs = (
                    int(
                        db.query(func.count(StoreSubscription.id))
                        .filter(
                            StoreSubscription.family_id.in_(fam_ids),
                            StoreSubscription.state.in_(["active", "trialing", "grace"]),
                        )
                        .scalar()
                        or 0
                    )
                    if fam_ids
                    else 0
                )
                entry["test_orders_paid"] = demo_orders
                entry["store_subscriptions_active"] = test_store_subs

        result[bucket] = entry
    return result


def evaluate_alerts(
    *,
    db_health: dict,
    bg_tasks: dict,
    host: dict,
    http_traffic: dict,
    activity: dict,
    billing_health: dict,
    ops_queue: dict,
) -> tuple[str, list[dict]]:
    alerts: list[dict] = []

    def add(severity: str, code: str, message: str, value=None, threshold=None):
        alerts.append(
            {
                "severity": severity,
                "code": code,
                "message": message,
                "value": value,
                "threshold": threshold,
            }
        )

    # 1. Database health & latency
    if not db_health.get("ok"):
        add("critical", "DB_UNHEALTHY", "数据库连通性检查失败", db_health.get("error"), "ok")
    elif (db_health.get("latency_ms") or 0) >= DB_SLOW_MS:
        add("warning", "DB_SLOW", "数据库探活延迟偏高", db_health.get("latency_ms"), DB_SLOW_MS)

    # 2. Background tasks
    if not bg_tasks.get("skipped_in_test"):
        stopped = [k for k, v in bg_tasks.get("tasks", {}).items() if v != "running"]
        if stopped:
            add("critical", "BACKGROUND_TASK_STOPPED", "后台任务未处于运行状态", stopped, "running")

    # 3. Store callback backlog
    if billing_health.get("alert"):
        add(
            "critical",
            "STORE_CALLBACK_BACKLOG",
            "商店支付回调存在积压或连续失败",
            billing_health.get("channels"),
            "no alert",
        )

    # 4. Host snapshot freshness & host resources
    if host.get("host_collector_configured") and host.get("stale"):
        add(
            "warning",
            "HOST_SNAPSHOT_STALE",
            "宿主机监控快照缺失或已过期",
            host.get("snapshot_age_seconds"),
            settings.ops_host_snapshot_max_age_seconds,
        )

    services = host.get("services")
    if isinstance(services, list):
        down = [s.get("name") for s in services if s.get("active_state") not in ("active", None)]
        if down:
            add("critical", "HOST_SERVICE_DOWN", "关键 systemd 服务非 active 状态", down, "active")

    disks = host.get("disks")
    if isinstance(disks, list):
        for disk in disks:
            pct = disk.get("used_pct")
            if isinstance(pct, (int, float)):
                if pct >= DISK_CRIT_PCT:
                    add("critical", "HOST_DISK_HIGH", f"磁盘空间严重不足 ({disk.get('path')})", pct, DISK_CRIT_PCT)
                elif pct >= DISK_WARN_PCT:
                    add("warning", "HOST_DISK_HIGH", f"磁盘空间使用率偏高 ({disk.get('path')})", pct, DISK_WARN_PCT)

    mem = host.get("memory")
    if isinstance(mem, dict):
        mem_pct = mem.get("used_pct")
        if isinstance(mem_pct, (int, float)):
            if mem_pct >= MEM_CRIT_PCT:
                add("critical", "HOST_MEM_HIGH", "宿主机内存使用率严重偏高", mem_pct, MEM_CRIT_PCT)
            elif mem_pct >= MEM_WARN_PCT:
                add("warning", "HOST_MEM_HIGH", "宿主机内存使用率偏高", mem_pct, MEM_WARN_PCT)

    tls_certs = host.get("tls_certs")
    if isinstance(tls_certs, list):
        for cert in tls_certs:
            days = cert.get("days_remaining")
            host_label = cert.get("host", "unknown")
            if isinstance(days, (int, float)):
                if days < TLS_CRIT_DAYS:
                    add("critical", "TLS_CERT_EXPIRING", f"TLS 证书即将过期 ({host_label})", days, TLS_CRIT_DAYS)
                elif days < TLS_WARN_DAYS:
                    add("warning", "TLS_CERT_EXPIRING", f"TLS 证书剩余有效期不足 ({host_label})", days, TLS_WARN_DAYS)

    backup = host.get("backup")
    if isinstance(backup, dict) and backup.get("configured") and backup.get("stale"):
        add(
            "warning",
            "BACKUP_STALE",
            "数据库备份已超过预期周期未更新",
            backup.get("age_hours"),
            backup.get("max_age_hours"),
        )

    # 5. HTTP 5xx spike
    err_5xx = http_traffic.get("error_5xx_count", 0)
    err_5xx_rate = http_traffic.get("error_5xx_rate") or 0.0
    if err_5xx >= HTTP_5XX_MIN_COUNT:
        if err_5xx_rate >= HTTP_5XX_CRIT_RATE:
            add("critical", "HTTP_5XX_SPIKE", "HTTP 5xx 错误率严重偏高", err_5xx_rate, HTTP_5XX_CRIT_RATE)
        elif err_5xx_rate >= HTTP_5XX_WARN_RATE:
            add("warning", "HTTP_5XX_SPIKE", "HTTP 5xx 错误率偏高", err_5xx_rate, HTTP_5XX_WARN_RATE)

    # 6. Chat failure rate
    user_msgs = activity.get("user_messages", 0)
    fail_rate = activity.get("chat_failure_rate") or 0.0
    if user_msgs >= CHAT_FAIL_MIN_MESSAGES:
        if fail_rate >= CHAT_FAIL_CRIT_RATE:
            add("critical", "CHAT_FAILURE_HIGH", "聊天失败率严重偏高", fail_rate, CHAT_FAIL_CRIT_RATE)
        elif fail_rate >= CHAT_FAIL_WARN_RATE:
            add("warning", "CHAT_FAILURE_HIGH", "聊天失败率偏高", fail_rate, CHAT_FAIL_WARN_RATE)

    # 7. Image job stuck
    stuck_jobs = ops_queue["image_jobs"]["stuck_over_10m"]
    if stuck_jobs > 0:
        add("warning", "IMAGE_JOB_STUCK", "存在超时未完成的图片任务", stuck_jobs, 0)

    # 8. Pending orders stuck
    stuck_orders = ops_queue["pending_orders_stuck_over_30m"]
    if stuck_orders > 0:
        add("warning", "PENDING_ORDER_STUCK", "存在超过 30 分钟未结算的支付订单", stuck_orders, 0)

    # 9. Admin login blocked
    if ops_queue["admin_login_blocked"] > 0:
        add("warning", "ADMIN_LOGIN_BLOCKED", "管理后台触发暴力登录限流封禁", ops_queue["admin_login_blocked"], 0)

    # 10. Moderation backlog
    open_reports = ops_queue["open_message_reports"]
    pending_del = ops_queue["pending_account_deletions"]
    if open_reports > 0 or pending_del > 0:
        add(
            "warning",
            "MODERATION_BACKLOG",
            "存在待处理学生举报或待完成账号注销请求",
            {"open_message_reports": open_reports, "pending_account_deletions": pending_del},
            0,
        )

    if any(a["severity"] == "critical" for a in alerts):
        status = "critical"
    elif any(a["severity"] == "warning" for a in alerts):
        status = "warning"
    else:
        status = "ok"
    return status, alerts


def _resolve_report_window(
    target_date: dt.date | None, hours: int, now_utc: dt.datetime
) -> tuple[dt.datetime, dt.datetime, str]:
    if target_date is not None:
        offset = dt.timedelta(hours=settings.tz_offset_hours)
        local_start = dt.datetime.combine(target_date, dt.time.min)
        start_utc = (local_start - offset).replace(tzinfo=dt.timezone.utc)
        end_utc = start_utc + dt.timedelta(days=1)
        return start_utc, end_utc, "date"
    end_utc = as_utc(now_utc)
    start_utc = end_utc - dt.timedelta(hours=hours)
    return start_utc, end_utc, "rolling_hours"


def build_check(db: Session, *, hours: int = 1, now: dt.datetime | None = None) -> dict:
    from .. import main as app_main

    now_utc = as_utc(now or _utcnow())
    start_utc = now_utc - dt.timedelta(hours=hours)
    start_dt = _db_dt(start_utc, db)
    end_dt = _db_dt(now_utc, db)
    now_dt = _db_dt(now_utc, db)

    excluded = classify_excluded_families(db)
    db_health = check_database(db)
    bg_tasks = check_background_tasks()
    host = read_host_metrics(now_utc)
    http_traffic = query_http_traffic(db, start_utc, now_utc)
    activity = _activity_counts(db, start_dt, end_dt, start_utc, now_utc, excluded_ids=excluded["all"])
    billing_health = notification_health(db, now_dt)
    billing_events = _analytics_event_counts(db, start_dt, end_dt, excluded["all"], production_only=True)
    ops_queue = _ops_queue_snapshot(db, start_dt, end_dt, now_dt, excluded["all"])
    excluded_summary = build_excluded_accounts(db, excluded, start_utc, now_utc, full=False)

    status, alerts = evaluate_alerts(
        db_health=db_health,
        bg_tasks=bg_tasks,
        host=host,
        http_traffic=http_traffic,
        activity=activity,
        billing_health=billing_health,
        ops_queue=ops_queue,
    )

    uptime_seconds = max(0, int((now_utc - as_utc(app_main.PROCESS_STARTED_AT)).total_seconds()))
    return {
        "meta": {
            "kind": "check",
            "generated_at": now_utc.isoformat(),
            "window_start": start_utc.isoformat(),
            "window_end": now_utc.isoformat(),
            "window_hours": hours,
            "env": settings.env,
            "performance_node": settings.performance_node,
            "tz_offset_hours": settings.tz_offset_hours,
        },
        "status": status,
        "alerts": alerts,
        "service_health": {
            "api": {
                "ok": True,
                "uptime_seconds": uptime_seconds,
                "fence_mode": settings.fence_mode,
                "image_features_enabled": settings.image_features_enabled,
            },
            "database": db_health,
            "background_tasks": bg_tasks,
        },
        "host": host,
        "http_traffic": http_traffic,
        "key_metrics": {
            "activity": activity,
            "billing": {
                **billing_events,
                "callback_health": billing_health,
                "pending_orders_stuck_over_30m": ops_queue["pending_orders_stuck_over_30m"],
            },
            "image_jobs": ops_queue["image_jobs"],
            "safety_and_ops": {
                "fence_window": ops_queue["fence_window"],
                "security_notifications_window": ops_queue["security_notifications_window"],
                "open_false_positive_feedback": ops_queue["open_false_positive_feedback"],
                "open_message_reports": ops_queue["open_message_reports"],
                "pending_account_deletions": ops_queue["pending_account_deletions"],
                "admin_login_failed": ops_queue["admin_login_failed"],
                "admin_login_blocked": ops_queue["admin_login_blocked"],
                "admin_session_invalid": ops_queue["admin_session_invalid"],
                "ops_auth_failed": ops_queue["ops_auth_failed"],
            },
        },
        "excluded_accounts": excluded_summary,
    }


def _build_scale_totals(db: Session, excluded_ids: set[int]) -> dict:
    by_channel = {
        (ch or "unknown"): int(cnt or 0)
        for ch, cnt in _apply_exclude(
            db.query(Family.registration_channel, func.count(Family.id)),
            Family.id,
            excluded_ids,
        )
        .group_by(Family.registration_channel)
        .all()
    }
    guardians = int(
        _apply_exclude(db.query(func.count(Guardian.id)), Guardian.family_id, excluded_ids).scalar() or 0
    )
    student_rows = (
        _apply_exclude(
            db.query(Student.active, func.count(Student.id)),
            Student.family_id,
            excluded_ids,
        )
        .group_by(Student.active)
        .all()
    )
    students_active = 0
    students_released = 0
    for active, cnt in student_rows:
        if active:
            students_active += int(cnt or 0)
        else:
            students_released += int(cnt or 0)
    conversations = int(
        _apply_exclude(
            db.query(func.count(Conversation.id)).join(Student, Student.id == Conversation.student_id),
            Student.family_id,
            excluded_ids,
        ).scalar()
        or 0
    )
    messages = int(
        _apply_exclude(
            db.query(func.count(Message.id))
            .join(Conversation, Conversation.id == Message.conversation_id)
            .join(Student, Student.id == Conversation.student_id),
            Student.family_id,
            excluded_ids,
        ).scalar()
        or 0
    )
    return {
        "families": sum(by_channel.values()),
        "families_by_channel": by_channel,
        "guardians": guardians,
        "students_active": students_active,
        "students_released": students_released,
        "conversations": conversations,
        "messages": messages,
    }


def _build_subscriptions_and_billing(
    db: Session,
    start_dt: dt.datetime,
    end_dt: dt.datetime,
    now_dt: dt.datetime,
    excluded_ids: set[int],
    billing_health: dict,
    pending_orders_stuck: int,
) -> dict:
    soon_cutoff = now_dt + dt.timedelta(days=3)
    stale_refresh_cutoff = now_dt - dt.timedelta(seconds=STORE_STALE_REFRESH_SECONDS)

    # Legacy/domestic subscriptions (excluding families covered by active store_subscriptions)
    dom_rows = _apply_exclude(
        db.query(Subscription.provider, Subscription.plan, Subscription.expires_at),
        Subscription.family_id,
        excluded_ids,
    ).all()
    dom_counts = {"active": 0, "trial": 0, "expired": 0, "expiring_within_3d": 0}
    for _, plan, expires_at in dom_rows:
        exp = _db_dt(expires_at, db) if expires_at else None
        if exp and exp > now_dt:
            if plan == "free_trial":
                dom_counts["trial"] += 1
            else:
                dom_counts["active"] += 1
            if exp <= soon_cutoff:
                dom_counts["expiring_within_3d"] += 1
        else:
            dom_counts["expired"] += 1

    store_rows = (
        _apply_exclude(
            db.query(
                StoreSubscription.channel,
                StoreSubscription.state,
                func.count(StoreSubscription.id),
                func.sum(
                    case(
                        (
                            StoreSubscription.state.in_(["active", "trialing", "grace"])
                            & (StoreSubscription.expires_at > now_dt)
                            & (StoreSubscription.expires_at <= soon_cutoff),
                            1,
                        ),
                        else_=0,
                    )
                ),
                func.sum(
                    case(
                        (
                            StoreSubscription.state.in_(["active", "trialing", "grace"])
                            & (StoreSubscription.checked_at < stale_refresh_cutoff),
                            1,
                        ),
                        else_=0,
                    )
                ),
            ),
            StoreSubscription.family_id,
            excluded_ids,
        )
        .group_by(StoreSubscription.channel, StoreSubscription.state)
        .all()
    )
    by_channel: dict[str, dict[str, int]] = {"domestic": dom_counts}
    stale_store_refresh = 0
    for channel, state, cnt, exp_soon, stale_chk in store_rows:
        ch_bucket = by_channel.setdefault(channel, {})
        ch_bucket[state] = ch_bucket.get(state, 0) + int(cnt or 0)
        ch_bucket["expiring_within_3d"] = ch_bucket.get("expiring_within_3d", 0) + int(exp_soon or 0)
        stale_store_refresh += int(stale_chk or 0)

    # Revenue strictly separated by currency (never mix CNY with USD/EUR/etc.)
    revenue_by_currency: dict[str, float] = {}
    cny_cents_rows = _apply_exclude(
        db.query(SubscriptionOrder.amount_cents, SubscriptionOrder.amount).filter(
            SubscriptionOrder.status == "paid",
            SubscriptionOrder.kind.in_(["subscription", "seat_add"]),
            SubscriptionOrder.provider.notin_(["demo", "mock"]),
            SubscriptionOrder.created_at >= start_dt,
            SubscriptionOrder.created_at < end_dt,
        ),
        SubscriptionOrder.family_id,
        excluded_ids,
    ).all()
    cny_total = 0.0
    for cents, yuan in cny_cents_rows:
        cny_total += (float(cents) / 100.0) if cents else float(yuan or 0.0)
    if cny_total > 0:
        revenue_by_currency["CNY"] = round(cny_total, 2)

    store_tx_rows = (
        _apply_exclude(
            db.query(StoreTransaction.currency, func.sum(StoreTransaction.price_milliunits))
            .filter(
                StoreTransaction.price_milliunits.isnot(None),
                StoreTransaction.price_milliunits > 0,
                StoreTransaction.currency.isnot(None),
                StoreTransaction.state.in_(["active", "trialing", "paid", "completed", "renewed"]),
                ~StoreTransaction.chain_key.like("sandbox:%"),
                StoreTransaction.created_at >= start_dt,
                StoreTransaction.created_at < end_dt,
            ),
            StoreTransaction.family_id,
            excluded_ids,
        )
        .group_by(StoreTransaction.currency)
        .all()
    )
    for currency, milliunits in store_tx_rows:
        cur = str(currency).upper()
        revenue_by_currency[cur] = round(revenue_by_currency.get(cur, 0.0) + float(milliunits or 0) / 1000.0, 2)

    events = _analytics_event_counts(db, start_dt, end_dt, excluded_ids, production_only=True)
    return {
        "subscriptions_by_channel": by_channel,
        "window_events": events,
        "revenue_by_currency_window": revenue_by_currency,
        "revenue_note": "按币种分列；Google Play 当前核验响应无可靠实付金额，未纳入金额汇总。",
        "callback_health": billing_health,
        "pending_orders_stuck_over_30m": pending_orders_stuck,
        "store_subscriptions_stale_refresh_24h": stale_store_refresh,
    }


def _aggregate_usage_sql(
    db: Session,
    excluded_ids: set[int],
    start_dt: dt.datetime | None = None,
    end_dt: dt.datetime | None = None,
) -> dict:
    query = db.query(
        UsageLog.purpose,
        UsageLog.provider,
        UsageLog.model,
        func.count(UsageLog.id),
        func.coalesce(func.sum(UsageLog.tokens_in), 0),
        func.coalesce(func.sum(UsageLog.tokens_out), 0),
        func.coalesce(func.sum(UsageLog.cost), 0.0),
        func.coalesce(func.sum(case((UsageLog.cost == 0, UsageLog.tokens_in), else_=0)), 0),
        func.coalesce(func.sum(case((UsageLog.cost == 0, UsageLog.tokens_out), else_=0)), 0),
    ).outerjoin(Student, Student.id == UsageLog.student_id)
    if excluded_ids:
        query = query.filter(or_(UsageLog.student_id.is_(None), ~Student.family_id.in_(excluded_ids)))
    if start_dt is not None and end_dt is not None:
        query = query.filter(UsageLog.created_at >= start_dt, UsageLog.created_at < end_dt)

    rows = query.group_by(UsageLog.purpose, UsageLog.provider, UsageLog.model).all()
    items = []
    total_calls = 0
    total_in = 0
    total_out = 0
    total_cost = 0.0
    for purpose, provider, model, calls, tok_in, tok_out, cost, zero_in, zero_out in rows:
        c = int(calls or 0)
        ti = int(tok_in or 0)
        to = int(tok_out or 0)
        est = float(cost or 0.0)
        price = PRICE_PER_MTOK.get(provider)
        if price and (zero_in or zero_out):
            est += float(zero_in or 0) / 1e6 * price[0] + float(zero_out or 0) / 1e6 * price[1]
        est = round(est, 6)
        total_calls += c
        total_in += ti
        total_out += to
        total_cost += est
        items.append(
            {
                "purpose": purpose,
                "provider": provider,
                "model": model,
                "calls": c,
                "tokens_in": ti,
                "tokens_out": to,
                "estimated_cost_cny": round(est, 4),
            }
        )
    items.sort(key=lambda x: (-x["estimated_cost_cny"], -x["calls"], x["purpose"]))
    return {
        "total_calls": total_calls,
        "tokens_in": total_in,
        "tokens_out": total_out,
        "estimated_cost_cny": round(total_cost, 4),
        "breakdown": items,
    }


def _build_llm_and_cost(
    db: Session, start_dt: dt.datetime, end_dt: dt.datetime, excluded_ids: set[int]
) -> dict:
    window_usage = _aggregate_usage_sql(db, excluded_ids, start_dt, end_dt)
    total_usage = _aggregate_usage_sql(db, excluded_ids)
    groups = {g.id: g for g in db.query(LLMGroup).all()}
    defaults = {}
    for row in db.query(ChannelTeacherDefault).all():
        g = groups.get(row.teacher_group_id) if row.teacher_group_id else None
        defaults[row.channel] = (
            {"teacher_id": g.id, "teacher_name": g.teacher_name, "provider": g.provider, "model": g.chat_model}
            if g
            else None
        )
    active_group = next((g for g in groups.values() if g.is_active), None)
    return {
        "window": window_usage,
        "cumulative": {
            "total_calls": total_usage["total_calls"],
            "tokens_in": total_usage["tokens_in"],
            "tokens_out": total_usage["tokens_out"],
            "estimated_cost_cny": total_usage["estimated_cost_cny"],
        },
        "default_group": (
            {"name": active_group.name, "provider": active_group.provider, "chat_model": active_group.chat_model}
            if active_group
            else None
        ),
        "channel_defaults": defaults,
    }


def _build_safety_and_governance(
    db: Session, start_dt: dt.datetime, end_dt: dt.datetime, excluded_ids: set[int], ops_queue: dict
) -> dict:
    fence_cat_rows = _apply_exclude(
        db.query(FenceEvent.decision, FenceEvent.category, func.count(FenceEvent.id))
        .join(Student, Student.id == FenceEvent.student_id)
        .filter(FenceEvent.stage == "policy", FenceEvent.created_at >= start_dt, FenceEvent.created_at < end_dt),
        Student.family_id,
        excluded_ids,
    ).group_by(FenceEvent.decision, FenceEvent.category).all()
    by_decision: dict[str, int] = {}
    by_category: dict[str, int] = {}
    for dec, cat, cnt in fence_cat_rows:
        c = int(cnt or 0)
        by_decision[dec] = by_decision.get(dec, 0) + c
        by_category[cat] = by_category.get(cat, 0) + c
    total_fence = sum(by_decision.values())

    fb_new = {
        kind: int(cnt or 0)
        for kind, cnt in db.query(FenceFeedback.kind, func.count(FenceFeedback.id))
        .filter(FenceFeedback.created_at >= start_dt, FenceFeedback.created_at < end_dt)
        .group_by(FenceFeedback.kind)
        .all()
    }
    del_new = int(
        db.query(func.count(AccountDeletionRequest.family_id))
        .filter(AccountDeletionRequest.created_at >= start_dt, AccountDeletionRequest.created_at < end_dt)
        .scalar()
        or 0
    )
    del_done = int(
        db.query(func.count(AccountDeletionRequest.family_id))
        .filter(
            AccountDeletionRequest.completed_at.isnot(None),
            AccountDeletionRequest.completed_at >= start_dt,
            AccountDeletionRequest.completed_at < end_dt,
        )
        .scalar()
        or 0
    )
    admin_actions = {
        action: int(cnt or 0)
        for action, cnt in db.query(AdminLog.action, func.count(AdminLog.id))
        .filter(AdminLog.created_at >= start_dt, AdminLog.created_at < end_dt)
        .group_by(AdminLog.action)
        .all()
    }
    return {
        "fence": {
            "total": total_fence,
            "by_decision": by_decision,
            "by_category": by_category,
            "reject_rate": _rate(by_decision.get("reject", 0), total_fence),
            "rewrite_rate": _rate(by_decision.get("rewrite", 0), total_fence),
        },
        "security_notifications_window": ops_queue["security_notifications_window"],
        "feedback": {
            "new_false_positive": fb_new.get("false_positive", 0),
            "new_message_reports": fb_new.get("message_report", 0),
            "open_false_positive": ops_queue["open_false_positive_feedback"],
            "open_message_reports": ops_queue["open_message_reports"],
        },
        "account_deletions": {
            "new_window": del_new,
            "completed_window": del_done,
            "pending_total": ops_queue["pending_account_deletions"],
        },
        "admin_actions_window": admin_actions,
    }


def _build_image_pipeline(
    db: Session, start_dt: dt.datetime, end_dt: dt.datetime, excluded_ids: set[int], ops_queue: dict
) -> dict:
    job_rows = (
        _apply_exclude(
            db.query(ImageJob.state, ImageJob.error, func.count(ImageJob.id))
            .join(Student, Student.id == ImageJob.student_id)
            .filter(ImageJob.created_at >= start_dt, ImageJob.created_at < end_dt),
            Student.family_id,
            excluded_ids,
        )
        .group_by(ImageJob.state, ImageJob.error)
        .all()
    )
    by_state: dict[str, int] = {}
    errors: Counter[str] = Counter()
    for state, err, cnt in job_rows:
        c = int(cnt or 0)
        by_state[state] = by_state.get(state, 0) + c
        if state == "failed" and err:
            errors[str(err)[:80]] += c

    media_count, media_bytes = (
        _apply_exclude(
            db.query(func.count(MediaAsset.id), func.coalesce(func.sum(MediaAsset.byte_size), 0))
            .outerjoin(Student, Student.id == MediaAsset.student_id)
            .filter(MediaAsset.created_at >= start_dt, MediaAsset.created_at < end_dt),
            Student.family_id,
            excluded_ids,
        ).one()
    )
    return {
        "queued_backlog": ops_queue["image_jobs"]["queued_backlog"],
        "running_backlog": ops_queue["image_jobs"]["running_backlog"],
        "stuck_over_10m": ops_queue["image_jobs"]["stuck_over_10m"],
        "by_state_window": by_state,
        "top_errors_window": [{"error": k, "count": v} for k, v in errors.most_common(5)],
        "media_assets_new": int(media_count or 0),
        "media_bytes_new": int(media_bytes or 0),
    }


def _build_performance_summary(db: Session, start_utc: dt.datetime, end_utc: dt.datetime) -> dict:
    from .performance_report import report as perf_report

    end_date = min(as_utc(end_utc).date(), _utcnow().date())
    start_date = max(as_utc(start_utc).date(), end_date - dt.timedelta(days=6))
    try:
        raw = perf_report(db, start_date, end_date)
    except HTTPException as exc:
        return {"truncated": True, "reason": str(exc.detail), "start": start_date.isoformat(), "end": end_date.isoformat()}

    focus_metrics = (
        "server_first_delta_ms",
        "server_done_ms",
        "server_total_ms",
        "model_first_token_ms",
        "model_ms",
        "input_review_ms",
        "output_review_ms",
        "browser_first_delta_ms",
        "browser_total_ms",
    )
    buckets: dict[tuple[str, str], dict] = defaultdict(
        lambda: {"server_samples": 0, "paired_samples": 0, "browser_errors": 0, "metrics": {}}
    )
    for g in raw.get("groups", []):
        key = (g["operation"], g["mode"])
        b = buckets[key]
        b["server_samples"] += g["server_samples"]
        b["paired_samples"] += g["paired_samples"]
        b["browser_errors"] += g["browser_errors"]
        for m in focus_metrics:
            if m not in g.get("metrics", {}):
                continue
            stat = g["metrics"][m]
            cur = b["metrics"].get(m)
            if cur is None or (stat["samples"] > cur["samples"]):
                b["metrics"][m] = stat

    summary_groups = []
    for (op, mode), b in sorted(buckets.items()):
        summary_groups.append(
            {
                "operation": op,
                "mode": mode,
                "server_samples": b["server_samples"],
                "paired_samples": b["paired_samples"],
                "pairing_rate": _rate(b["paired_samples"], b["server_samples"]),
                "browser_errors": b["browser_errors"],
                "metrics": b["metrics"],
            }
        )
    return {
        "truncated": False,
        "start": raw["start"],
        "end": raw["end"],
        "timezone": raw["timezone"],
        "groups": summary_groups,
    }


def _build_funnels_summary(db: Session, funnel_days: int, now_utc: dt.datetime) -> dict:
    from .analytics_report import report as funnel_report

    end_date = now_utc.date()
    start_date = end_date - dt.timedelta(days=funnel_days - 1)
    return funnel_report(db, start_date, end_date, include_test=False, now=now_utc)


def build_report(
    db: Session,
    *,
    target_date: dt.date | None = None,
    hours: int = 24,
    include_performance: bool = True,
    include_funnels: bool = True,
    funnel_days: int = 7,
    now: dt.datetime | None = None,
) -> dict:
    from .. import main as app_main

    now_utc = as_utc(now or _utcnow())
    start_utc, end_utc, window_mode = _resolve_report_window(target_date, hours, now_utc)
    duration = end_utc - start_utc
    prev_start_utc = start_utc - duration
    prev_end_utc = start_utc

    start_dt = _db_dt(start_utc, db)
    end_dt = _db_dt(end_utc, db)
    prev_start_dt = _db_dt(prev_start_utc, db)
    prev_end_dt = _db_dt(prev_end_utc, db)
    now_dt = _db_dt(now_utc, db)

    excluded = classify_excluded_families(db)
    db_health = check_database(db)
    bg_tasks = check_background_tasks()
    host = read_host_metrics(now_utc)
    http_traffic = query_http_traffic(db, start_utc, end_utc)
    activity_cur = _activity_counts(db, start_dt, end_dt, start_utc, end_utc, excluded_ids=excluded["all"])
    activity_prev = _activity_counts(db, prev_start_dt, prev_end_dt, prev_start_utc, prev_end_utc, excluded_ids=excluded["all"])
    billing_health = notification_health(db, now_dt)
    ops_queue = _ops_queue_snapshot(db, start_dt, end_dt, now_dt, excluded["all"])

    status, alerts = evaluate_alerts(
        db_health=db_health,
        bg_tasks=bg_tasks,
        host=host,
        http_traffic=http_traffic,
        activity=activity_cur,
        billing_health=billing_health,
        ops_queue=ops_queue,
    )

    deltas = {}
    for field in ("new_families", "new_students", "active_families", "active_students", "user_messages", "failed_messages", "learning_minutes"):
        cur_v = activity_cur[field]
        prev_v = activity_prev[field]
        deltas[field] = {
            "current": cur_v,
            "previous": prev_v,
            "delta": round(cur_v - prev_v, 1) if isinstance(cur_v, float) else cur_v - prev_v,
            "delta_pct": _delta_pct(cur_v, prev_v),
        }

    uptime_seconds = max(0, int((now_utc - as_utc(app_main.PROCESS_STARTED_AT)).total_seconds()))
    report: dict = {
        "meta": {
            "kind": "report",
            "generated_at": now_utc.isoformat(),
            "window_mode": window_mode,
            "target_date": target_date.isoformat() if target_date else None,
            "window_start": start_utc.isoformat(),
            "window_end": end_utc.isoformat(),
            "previous_window_start": prev_start_utc.isoformat(),
            "previous_window_end": prev_end_utc.isoformat(),
            "window_hours": round(duration.total_seconds() / 3600.0, 2),
            "env": settings.env,
            "performance_node": settings.performance_node,
            "tz_offset_hours": settings.tz_offset_hours,
        },
        "status": status,
        "alerts": alerts,
        "service_health": {
            "api": {
                "ok": True,
                "uptime_seconds": uptime_seconds,
                "fence_mode": settings.fence_mode,
                "image_features_enabled": settings.image_features_enabled,
            },
            "database": db_health,
            "background_tasks": bg_tasks,
        },
        "host": host,
        "http_traffic": http_traffic,
        "scale_totals": _build_scale_totals(db, excluded["all"]),
        "growth_and_activity": {
            "current": activity_cur,
            "previous": activity_prev,
            "comparison": deltas,
        },
        "subscriptions_and_billing": _build_subscriptions_and_billing(
            db, start_dt, end_dt, now_dt, excluded["all"], billing_health, ops_queue["pending_orders_stuck_over_30m"]
        ),
        "llm_and_cost": _build_llm_and_cost(db, start_dt, end_dt, excluded["all"]),
        "safety_and_governance": _build_safety_and_governance(db, start_dt, end_dt, excluded["all"], ops_queue),
        "image_pipeline": _build_image_pipeline(db, start_dt, end_dt, excluded["all"], ops_queue),
        "excluded_accounts": build_excluded_accounts(db, excluded, start_utc, end_utc, full=True),
    }

    if include_performance:
        report["performance_summary"] = _build_performance_summary(db, start_utc, end_utc)
    if include_funnels:
        report["funnels_summary"] = _build_funnels_summary(db, funnel_days, now_utc)
    return report
