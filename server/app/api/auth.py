"""Channel-specific guardian login; students use a binding code and device identity."""
import time
import uuid
from ipaddress import ip_address

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..config import settings
from ..db import SessionLocal, get_db
from ..models import BindCode, Family, FamilySettings, Guardian, Student, StudentDevice
from ..ratelimit import _hit
from ..schemas import RegistrationDevice, GuardianGoogleIn, GuardianOneTapIn, GuardianRegisterIn, GuardianSmsSendIn, PasswordLoginIn, StudentPasswordLoginIn, StudentLoginIn, TokenOut
from ..security import make_token, hash_password, verify_password
from .deps import current_student, require_family_access
from ..services import aliyun_phone
from ..services.google_login import verify_google_identity
from ..services.teacher_channels import current_channel

router = APIRouter(prefix="/auth", tags=["auth"])

# 本地和测试环境保留固定码；生产必须由阿里云核验。
DEV_SMS_CODE = "123456"
_DUMMY_PASSWORD_HASH = hash_password("unused-login-timing-placeholder")


def _password_guardian(body: PasswordLoginIn, db: Session) -> Guardian:
    username = body.username.lower()
    # Also limit by account, so changing IP does not bypass login throttling.
    with SessionLocal.begin() as limits:
        allowed = _hit(limits, f"password:{username}", 10, int(time.time() // 60))
    if not allowed:
        raise HTTPException(429, "请求太频繁，请稍后再试")
    guardian = db.query(Guardian).filter_by(username=username).first()
    valid = verify_password(body.password, guardian.password_hash if guardian and guardian.password_hash
                            else _DUMMY_PASSWORD_HASH)
    if not valid or not guardian or not guardian.password_hash:
        raise HTTPException(401, "账号或密码错误")
    # Serialize review login/binding with account shutdown.
    db.query(Family).filter_by(id=guardian.family_id).populate_existing().with_for_update().one()
    require_family_access(guardian.family_id, db)
    return guardian


@router.post("/guardian/password", response_model=TokenOut)
def guardian_password(body: PasswordLoginIn, db: Session = Depends(get_db)):
    guardian = _password_guardian(body, db)
    return TokenOut(token=make_token("guardian", guardian.id, guardian.family_id,
                                    guardian.token_version), role="guardian")


@router.post("/student/password", response_model=TokenOut)
def student_password(body: StudentPasswordLoginIn, db: Session = Depends(get_db)):
    guardian = _password_guardian(body, db)
    # Password-based student access is only issued to managed review families;
    # normal students still need their guardian's one-time binding code.
    if not guardian.is_review:
        raise HTTPException(403, "请使用家长端绑定码登录学生端")
    from .bind import _new_code
    existing = db.query(Student).filter_by(installation_id=body.installation_id,
                                           family_id=guardian.family_id).first()
    bind = _new_code(db, guardian.family_id, purpose="rebind" if existing else "new_student",
                     target_student_id=existing.id if existing else None)
    return student_login(StudentLoginIn(bind_code=bind.code, installation_id=body.installation_id,
                                        nickname="审核学生"), db)


@router.post("/student/account/delete")
def student_delete_account(body: dict, student: Student = Depends(current_student),
                           db: Session = Depends(get_db)):
    if body.get("confirmation") != "DELETE":
        raise HTTPException(422, "请输入 DELETE 确认删除申请")
    from ..models import AdminLog, Notification
    from ..services.account_deletion import deactivate_student
    version = student.token_version
    db.query(Family).filter_by(id=student.family_id).with_for_update().one()
    require_family_access(student.family_id, db)
    student = db.query(Student).filter_by(id=student.id).populate_existing().with_for_update().one()
    if not student.active or student.token_version != version:
        raise HTTPException(401, "student not found or inactive")
    nickname = student.nickname
    deactivate_student(db, student)
    db.add(Notification(family_id=student.family_id, type="student_deleted",
                        title="学生账号已删除",
                        body=f"{nickname} 已删除学生账号，设备已解绑，学习记录仍由家长保留。"))
    db.add(AdminLog(admin=f"student:{student.id}", action="student.account_deleted",
                    detail=f"student={student.id} family_id={student.family_id} mode=anonymized"))
    db.commit()
    return {"ok": True}


@router.post("/guardian/sms/send")
async def guardian_sms_send(body: GuardianSmsSendIn, channel: str = Depends(current_channel)):
    _require_phone_channel(channel)
    if settings.env == "prod":
        minute = int(time.time() // 60)
        with SessionLocal.begin() as db:
            allowed = _hit(db, f"sms:minute:{body.phone}", 1, minute)
            daily_allowed = _hit(db, f"sms:day:{body.phone}", 10, minute // 1440)
        if not allowed or not daily_allowed:
            raise HTTPException(429, "验证码发送太频繁，请稍后再试")
    try:
        await run_in_threadpool(aliyun_phone.send_sms, body.phone)
    except aliyun_phone.PhoneServiceUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    return {"ok": True}


@router.post("/guardian/register", response_model=TokenOut)
async def guardian_register(body: GuardianRegisterIn, request: Request, db: Session = Depends(get_db),
                            channel: str = Depends(current_channel)):
    _require_phone_channel(channel)
    if settings.env == "prod":
        try:
            passed = await run_in_threadpool(aliyun_phone.check_sms, body.phone, body.sms_code)
        except aliyun_phone.PhoneServiceUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc
    else:
        passed = body.sms_code == DEV_SMS_CODE
    if not passed:
        raise HTTPException(400, "invalid sms code")
    return _guardian_token(body.phone, body.nickname, db, channel=channel, device=body.registration_device, registration_ip=_registration_ip(request))


@router.post("/guardian/one-tap", response_model=TokenOut)
async def guardian_one_tap(body: GuardianOneTapIn, request: Request, db: Session = Depends(get_db),
                           channel: str = Depends(current_channel)):
    _require_phone_channel(channel)
    try:
        phone = await run_in_threadpool(aliyun_phone.get_mobile, body.access_token)
    except aliyun_phone.PhoneServiceUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    return _guardian_token(phone, body.nickname, db, channel=channel, device=body.registration_device, registration_ip=_registration_ip(request))


def _require_phone_channel(channel: str):
    if channel == "googleplay":
        raise HTTPException(403, "Google Play 版本不支持手机号登录")


@router.post("/guardian/google", response_model=TokenOut)
async def guardian_google(body: GuardianGoogleIn, request: Request, db: Session = Depends(get_db),
                          channel: str = Depends(current_channel)):
    if channel != "googleplay":
        raise HTTPException(403, "此渠道不支持 Google 登录")
    return await _google_token(body, db, channel, registration_ip=_registration_ip(request))


def _registration_ip(request: Request) -> str | None:
    # Uvicorn resolves forwarded addresses only from its configured trusted proxies.
    try:
        return str(ip_address(request.client.host)) if request.client else None
    except ValueError:
        return None


async def _google_token(body: GuardianGoogleIn, db: Session, channel: str, *, registration_ip: str | None = None):
    claims = await run_in_threadpool(verify_google_identity, body.id_token)
    return _guardian_token(None, "Parent", db, google_sub=claims["sub"],
                           channel=channel, device=body.registration_device, registration_ip=registration_ip)


def _guardian_token(phone: str | None, nickname: str, db: Session, *, google_sub: str | None = None,
                    channel: str | None = None, device: RegistrationDevice | None = None,
                    registration_ip: str | None = None) -> TokenOut:
    identity = {"google_sub": google_sub} if google_sub else {"phone": phone}
    guardian = db.query(Guardian).filter_by(**identity).first()
    if not guardian:
        try:
            return _create_guardian(phone, nickname, db, google_sub=google_sub, channel=channel, device=device, registration_ip=registration_ip)
        except IntegrityError:
            db.rollback()
            guardian = db.query(Guardian).filter_by(**identity).first()
            if not guardian:
                raise HTTPException(409, "登录冲突，请重试") from None
    require_family_access(guardian.family_id, db)
    return TokenOut(token=make_token("guardian", guardian.id, guardian.family_id,
                                     guardian.token_version), role="guardian")


def _create_guardian(phone: str | None, nickname: str, db: Session, *, google_sub: str | None,
                     channel: str | None = None, device: RegistrationDevice | None = None,
                     registration_ip: str | None = None) -> TokenOut:
    # Initialize pricing before opening the family transaction.  If two
    # first registrations race, a config-row conflict cannot roll back a
    # partially created family.
    from ..services import subscription
    subscription.get_pricing_config(db)
    snapshot = device.model_dump() if device else {}
    if registration_ip:
        snapshot["ip_address"] = registration_ip
    family = Family(registration_channel=channel, registration_device=snapshot or None)
    db.add(family)
    db.flush()
    guardian = Guardian(family_id=family.id, phone=phone, google_sub=google_sub, nickname=nickname)
    # 家庭设置从全局策略继承，家长后续仍可在端内覆盖。
    db.add(FamilySettings(
        family_id=family.id,
        daily_message_cap=settings.fence_daily_message_cap,
        quiet_enabled=settings.fence_quiet_enabled,
        quiet_start=settings.fence_quiet_start,
        quiet_end=settings.fence_quiet_end,
    ))
    db.add(guardian)
    db.flush()
    # Registration trials follow the persisted family identity.
    trial_days = subscription.registration_trial_days(family.id, db)
    subscription.ensure_subscription(family.id, db)
    # 欢迎通知
    from ..models import Notification
    db.add(Notification(family_id=family.id, type="system",
                        title="欢迎使用 AI 助学",
                        body=f"{trial_days} 天免费试用已开始。请在家长端生成绑定码，再到学生端输入绑定码。"))
    from ..services.analytics import record
    record(db, "family_registered", family.id, f"family:{family.id}:registered")
    record(db, "trial_started", family.id, f"family:{family.id}:trial")
    db.commit()
    return TokenOut(token=make_token("guardian", guardian.id, guardian.family_id,
                                 guardian.token_version), role="guardian", is_new_user=True)

@router.post("/logout")
def logout(token: str = __import__("fastapi").Header(default="", alias="Authorization"),
           db: Session = Depends(get_db)):
    """登出：当前 token 版本 +1，该主体所有旧 token 立即失效。"""
    from fastapi import HTTPException as _HTTPException
    from ..security import parse_token
    try:
        payload = parse_token(token.removeprefix("Bearer "))
    except Exception:
        raise _HTTPException(401, "invalid token")
    role, sub = payload.get("role"), int(payload.get("sub", 0))
    model = Guardian if role == "guardian" else Student
    obj = db.get(model, sub)
    if not obj:
        raise _HTTPException(401, "not found")
    obj.token_version = (obj.token_version or 1) + 1
    db.commit()
    return {"ok": True}


@router.post("/student/login", response_model=TokenOut)
def student_login(body: StudentLoginIn, db: Session = Depends(get_db)):
    from datetime import datetime, timezone
    from ..services import subscription

    installation_id = body.installation_id or body.device_id
    if not installation_id:
        raise HTTPException(422, "installation_id required")
    # Fail fast instead of racing transfers (including installs without a device row).
    if db.get_bind().dialect.name == "postgresql" and not db.scalar(text(
            "SELECT pg_try_advisory_xact_lock(hashtextextended(:installation, 0))"),
            {"installation": installation_id}):
        raise HTTPException(409, "设备正在绑定，请稍后重试")

    # Lock the family before the code and student rows.  PostgreSQL serializes
    # seat/device changes; SQLite's write transaction still gives the same
    # all-or-nothing result, while the conditional code update below protects
    # consume-once semantics on weaker row-locking backends.
    candidate = db.query(BindCode).filter_by(code=body.bind_code).first()
    family = (db.query(Family).filter_by(id=candidate.family_id).with_for_update().first()
              if candidate else None)
    if family:
        require_family_access(family.id, db)
    bind = (db.query(BindCode).filter_by(code=body.bind_code,
                                         used_by_student_id=None,
                                         revoked_at=None)
            .with_for_update().first())
    now = datetime.now(timezone.utc)
    expires = bind.expires_at if bind and bind.expires_at.tzinfo else (bind.expires_at.replace(tzinfo=timezone.utc) if bind else now)
    if not bind or expires < now:
        raise HTTPException(400, "bind code invalid or expired")
    if bind.purpose not in ("new_student", "rebind"):
        raise HTTPException(400, "bind code purpose invalid")

    device = db.query(StudentDevice).filter_by(installation_id=installation_id).first()
    # Lock both identities in ID order when two devices exchange children.
    identities = (db.query(Student).filter(or_(
        Student.installation_id == installation_id,
        Student.id == bind.target_student_id,
        Student.id == (device.student_id if device else None),
    )).order_by(Student.id).populate_existing().with_for_update().all())
    target = next((s for s in identities if s.id == bind.target_student_id), None)
    if ((bind.purpose == "rebind" or bind.target_student_id is not None)
            and (not target or target.family_id != bind.family_id)):
        raise HTTPException(400, "bind code target invalid")
    previous = next((s for s in identities if s.installation_id == installation_id), None)
    student = target or (previous if previous and previous.family_id == bind.family_id else None)
    if student and not student.active:
        raise HTTPException(401, "student inactive")
    if not student and not subscription.can_add_student(bind.family_id, db):
        raise HTTPException(409, "no student seat available")

    # Transfer only the installation; keep the original child, seat and learning history.
    if previous and previous is not student:
        previous.installation_id = None
        previous.device_id = f"detached-{uuid.uuid4().hex}"
        previous.token_version = (previous.token_version or 1) + 1
    if device and (not student or device.student_id != student.id):
        device.is_current = False
        device.revoked_at = device.revoked_at or now
        device.installation_id = f"detached-{uuid.uuid4().hex}"
        device = None
    db.flush()  # Release unique installation IDs before assigning them to the new child.
    if not student:
        student = Student(family_id=bind.family_id, device_id=installation_id,
                          installation_id=installation_id,
                          nickname=body.nickname or "我的孩子", grade_band="8-12")
        db.add(student)
        db.flush()
    # 新设备绑定同一孩子时，吊销旧设备和旧 token；同一 installation 复用当前设备。
    switched = not device or device.student_id != student.id or not device.is_current
    if switched:
        replaced_count = db.query(StudentDevice).filter_by(
            student_id=student.id, is_current=True).count()
        db.query(StudentDevice).filter_by(student_id=student.id, is_current=True).update({
            StudentDevice.is_current: False,
            StudentDevice.revoked_at: datetime.now(timezone.utc),
        })
        if device:
            device.is_current = True
            device.revoked_at = None
            device.device_name = body.device_name or device.device_name
        else:
            device = StudentDevice(student_id=student.id, installation_id=installation_id,
                                   device_name=body.device_name or "学生设备")
            db.add(device)
        student.token_version = (student.token_version or 1) + 1
        student.installation_id = installation_id
        student.device_id = installation_id
    else:
        replaced_count = 0
        device.device_name = body.device_name or device.device_name
    try:
        db.flush()
        student.family_id = bind.family_id
        consumed_at = datetime.now(timezone.utc)
        consumed = (db.query(BindCode)
                    .filter(BindCode.id == bind.id,
                            BindCode.used_by_student_id.is_(None),
                            BindCode.revoked_at.is_(None))
                    .update({BindCode.used_by_student_id: student.id,
                             BindCode.used_at: consumed_at}, synchronize_session=False))
        if consumed != 1:
            db.rollback()
            raise HTTPException(409, "bind code already used")
        from ..services.analytics import record
        record(db, "device_connected", student.family_id, f"bind:{bind.id}:connected", student_id=student.id)
        db.commit()
    except IntegrityError:
        db.rollback()
        # A concurrent login can win the installation_id/device unique key;
        # the caller must retry with the still-valid one-time code.
        raise HTTPException(409, "设备绑定冲突，请重新绑定后重试")
    return {
        "token": make_token("student", student.id, student.family_id,
                             student.token_version, device.id),
        "role": "student", "student_id": student.id,
        "student_device_id": device.id, "replaced_device_count": replaced_count,
    }
