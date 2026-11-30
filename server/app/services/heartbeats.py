"""Atomic time receipts, bounded offline replay and fixed-vocabulary diagnostics."""
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator

from ..local_time import as_utc, local_datetime, utc_bounds
from ..models import ActiveTime, Family, HeartbeatReport, Student, StudentDevice
from ..api.deps import require_family_access

log = logging.getLogger("app.heartbeat")
log.setLevel(logging.INFO)


class HeartbeatIn(BaseModel):
    seconds: int = Field(strict=True, ge=1, le=120)
    report_id: UUID | None = None
    ended_at: datetime | None = None

    @model_validator(mode="after")
    def receipt_fields(self):
        if (self.report_id is None) != (self.ended_at is None):
            raise ValueError("report_id and ended_at must be supplied together")
        if self.ended_at is not None:
            if self.ended_at.tzinfo is None:
                raise ValueError("ended_at must include a time zone")
            self.ended_at = as_utc(self.ended_at).replace(microsecond=0)
        return self


class Diagnostic(BaseModel):
    event: Literal["start", "stop", "queued", "send", "ack", "retry", "rejected", "restored", "expired", "storage_error"]
    at: datetime
    report_id: UUID | None = None
    pending_seconds: int = Field(ge=0, le=691200)
    status: int | None = Field(default=None, ge=100, le=599)
    source: Literal["chat", "video", "queue"] = "queue"


class DiagnosticsIn(BaseModel):
    events: list[Diagnostic] = Field(max_length=20)


def accept(db, student, body: HeartbeatIn, *, legacy_day: str):
    # Same family lock order as binding/deletion; serializes replay and daily totals.
    db.query(Family).filter_by(id=student.family_id).populate_existing().with_for_update().one()
    require_family_access(student.family_id, db)
    version = db.info["student_token_version"]
    student = db.query(Student).filter_by(id=student.id).populate_existing().with_for_update().one()
    device = db.get(StudentDevice, db.info["student_device_id"], populate_existing=True)
    if (not student.active or student.token_version != version or not device
            or device.student_id != student.id or not device.is_current or device.revoked_at):
        raise HTTPException(401, "登录已失效，请重新绑定")
    now = datetime.now(timezone.utc)
    receipt = None
    if body.report_id:
        receipt = db.get(HeartbeatReport, (student.id, str(body.report_id)))
        if receipt:
            if (receipt.device_id != device.id or receipt.seconds != body.seconds
                    or as_utc(receipt.ended_at) != body.ended_at):
                raise HTTPException(409, "同一心跳编号不能修改内容")
            return {**json.loads(receipt.response_json), "duplicate": True}
        if body.ended_at < now - timedelta(days=7):
            raise HTTPException(410, "心跳已超过7天补传期限")
        if body.ended_at > now + timedelta(minutes=2):
            raise HTTPException(422, "心跳时间晚于服务端时间，请检查设备时钟")
    parts = {}
    if not body.report_id:
        # Old clients have no capture timestamp; preserve their current-business-day behavior.
        parts[legacy_day] = body.seconds
    else:
        end = min(body.ended_at, now).replace(microsecond=0)
        cursor = end - timedelta(seconds=body.seconds)
        remaining = body.seconds
        while remaining:
            day = local_datetime(cursor).date().isoformat()
            boundary = utc_bounds(day)[1].replace(tzinfo=timezone.utc)
            seconds = min(remaining, int((boundary - cursor).total_seconds()))
            parts[day] = seconds
            cursor += timedelta(seconds=seconds)
            remaining -= seconds
    credited = {}
    for day, seconds in parts.items():
        row = db.query(ActiveTime).filter_by(student_id=student.id, day=day).first()
        if not row:
            row = ActiveTime(student_id=student.id, day=day, seconds=0)
            db.add(row)
        addition = min(seconds, max(0, 480 * 60 - row.seconds))
        row.seconds += addition
        credited[day] = addition
    response = {"ok": True, "day": day, "total_seconds": row.seconds, "credited": credited,
                "report_id": str(body.report_id) if body.report_id else None, "duplicate": False}
    if body.report_id:
        db.query(HeartbeatReport).filter(HeartbeatReport.created_at < now - timedelta(days=14)).delete(synchronize_session=False)
        db.add(HeartbeatReport(student_id=student.id, report_id=str(body.report_id), device_id=device.id,
            seconds=body.seconds, ended_at=body.ended_at, response_json=json.dumps(response)))
    db.commit()
    return response
