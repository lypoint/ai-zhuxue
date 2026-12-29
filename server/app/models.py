"""数据模型。命名与评审材料口径一致：Family（家庭）/Guardian（监护人）/Student（学生）。"""
from datetime import datetime, timezone
import json

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow():
    return datetime.now(timezone.utc)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RateLimitWindow(Base):
    __tablename__ = "rate_limit_windows"
    bucket_key: Mapped[str] = mapped_column(String(160), primary_key=True)
    window_start: Mapped[int] = mapped_column(Integer, index=True)
    hits: Mapped[int] = mapped_column(Integer)


class Family(TimestampMixin, Base):
    __tablename__ = "families"
    id: Mapped[int] = mapped_column(primary_key=True)
    registration_channel: Mapped[str | None] = mapped_column(String(20), nullable=True)
    registration_device: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 家庭标签（如 beta/vip/free-trial）：绑定同名 llm_groups.tag 的分组，决定该家庭用哪个 provider/model
    tag: Mapped[str | None] = mapped_column(String(50), nullable=True)
    access_disabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    timezone: Mapped[str | None] = mapped_column(String(100), nullable=True)
    previous_timezone: Mapped[str | None] = mapped_column(String(100), nullable=True)
    timezone_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    guardians: Mapped[list["Guardian"]] = relationship(back_populates="family")
    students: Mapped[list["Student"]] = relationship(back_populates="family")
    settings: Mapped["FamilySettings"] = relationship(back_populates="family", uselist=False)


class Guardian(TimestampMixin, Base):
    __tablename__ = "guardians"
    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("families.id"))
    phone: Mapped[str | None] = mapped_column(String(20), unique=True, nullable=True)
    google_sub: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True)
    username: Mapped[str | None] = mapped_column(String(32), unique=True, nullable=True)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_review: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    nickname: Mapped[str] = mapped_column(String(50), default="")
    token_version: Mapped[int] = mapped_column(Integer, default=1)  # 登出即 +1，旧 token 全部失效

    family: Mapped["Family"] = relationship(back_populates="guardians")


class WebSession(TimestampMixin, Base):
    __tablename__ = "web_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    role: Mapped[str] = mapped_column(String(16))
    subject_id: Mapped[int] = mapped_column(Integer)
    family_id: Mapped[int] = mapped_column(ForeignKey("families.id"), index=True)
    token_version: Mapped[int] = mapped_column(Integer)
    device_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AccountDeletionRequest(TimestampMixin, Base):
    __tablename__ = "account_deletion_requests"
    family_id: Mapped[int] = mapped_column(ForeignKey("families.id"), primary_key=True)
    guardian_id: Mapped[int] = mapped_column(ForeignKey("guardians.id"))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Student(TimestampMixin, Base):
    __tablename__ = "students"
    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("families.id"))
    nickname: Mapped[str] = mapped_column(String(50), default="")
    grade_band: Mapped[str] = mapped_column(String(10), default="8-12")  # 8-12 | 12-16 | 16-18
    device_id: Mapped[str] = mapped_column(String(64), unique=True)      # 学生端设备标识
    installation_id: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    token_version: Mapped[int] = mapped_column(Integer, default=1)  # 登出即 +1
    last_teacher_group_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    daily_message_cap: Mapped[int | None] = mapped_column(Integer, nullable=True)
    daily_minutes_cap: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quiet_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    quiet_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quiet_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    notify_fence: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    fence_level: Mapped[str] = mapped_column(String(16), default="strict", server_default="strict")
    forbidden_words_json: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")

    family: Mapped["Family"] = relationship(back_populates="students")
    conversations: Mapped[list["Conversation"]] = relationship(
        back_populates="student", foreign_keys="Conversation.student_id")

    @property
    def seat_status(self) -> str:
        return "active" if self.active else "released"


class BindCode(TimestampMixin, Base):
    """学生端扫码绑定家长端的一次性码。"""
    __tablename__ = "bind_codes"
    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("families.id"))
    code: Mapped[str] = mapped_column(String(12), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_by_student_id: Mapped[int | None] = mapped_column(ForeignKey("students.id"), nullable=True)
    target_student_id: Mapped[int | None] = mapped_column(ForeignKey("students.id"), nullable=True)
    purpose: Mapped[str] = mapped_column(String(20), default="new_student")  # new_student|rebind
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class StudentDevice(TimestampMixin, Base):
    """孩子业务身份下的设备会话；重新绑定时只保留最新设备。"""
    __tablename__ = "student_devices"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    installation_id: Mapped[str] = mapped_column(String(64), unique=True)
    device_name: Mapped[str] = mapped_column(String(100), default="")
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("uq_student_current_device", "student_id", unique=True,
              sqlite_where=text("is_current = 1"),
              postgresql_where=text("is_current = true")),
    )

    student: Mapped["Student"] = relationship()


class FamilySettings(TimestampMixin, Base):
    """家长端管控设置（未成年人模式建设指南：时长管控、家长豁免）。"""
    __tablename__ = "family_settings"
    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("families.id"), unique=True)
    daily_message_cap: Mapped[int] = mapped_column(Integer, default=200)  # 覆盖全局配置
    review_enabled: Mapped[bool] = mapped_column(Boolean, default=True)   # 家长审查开关（默认开）
    # 家长自定义禁用时段（P1：覆盖全局 22-6）；quiet_enabled=False 表示家长关闭时段限制
    quiet_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    quiet_start: Mapped[int] = mapped_column(Integer, default=22)
    quiet_end: Mapped[int] = mapped_column(Integer, default=6)
    daily_minutes_cap: Mapped[int] = mapped_column(Integer, default=60)  # 每日使用时长上限（分钟），0=不限
    forbidden_words_json: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")  # Legacy migration/rollback only.
    notify_fence: Mapped[bool] = mapped_column(Boolean, default=True)  # P2：学习引导通知开关（security 告警不可关）

    family: Mapped["Family"] = relationship(back_populates="settings")


class Conversation(TimestampMixin, Base):
    __tablename__ = "conversations"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"))
    title: Mapped[str] = mapped_column(String(100), default="新对话")
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)  # 学生端置顶
    student_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    student_deleted_by: Mapped[int | None] = mapped_column(ForeignKey("students.id"), nullable=True)
    deleted_reason: Mapped[str] = mapped_column(String(200), default="")
    teacher_group_id: Mapped[int | None] = mapped_column(ForeignKey("llm_groups.id"), nullable=True)
    teacher_name_snapshot: Mapped[str] = mapped_column(String(50), default="AI 老师")
    teacher_avatar_snapshot: Mapped[str] = mapped_column(String(500), default="")

    student: Mapped["Student"] = relationship(
        back_populates="conversations", foreign_keys=[student_id])
    messages: Mapped[list["Message"]] = relationship(back_populates="conversation")

    @property
    def student_deleted(self) -> bool:
        return self.student_deleted_at is not None

    @property
    def teacher_id(self) -> int | None:
        return self.teacher_group_id

    @property
    def teacher_name(self) -> str:
        return self.teacher_name_snapshot

    @property
    def teacher_avatar_url(self) -> str:
        return self.teacher_avatar_snapshot


class Message(TimestampMixin, Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id"), index=True)  # 会话消息查询高频
    role: Mapped[str] = mapped_column(String(10))                  # user | assistant
    content: Mapped[str] = mapped_column(Text)
    blocks_json: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")

    @property
    def content_blocks(self) -> list[dict]:
        return json.loads(self.blocks_json or "[]")

    @property
    def image_job(self) -> dict | None:
        from sqlalchemy.orm import object_session
        db = object_session(self)
        job = db.query(ImageJob).filter_by(message_id=self.id).first() if db else None
        return ({"id": job.id, "state": job.state, "error": job.error} if job else None)

    fence_action: Mapped[str | None] = mapped_column(String(10), nullable=True)  # pending|failed|allow|rewrite|reject
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)

    conversation: Mapped["Conversation"] = relationship(back_populates="messages")
    fence_events: Mapped[list["FenceEvent"]] = relationship(back_populates="message")


class FenceEvent(TimestampMixin, Base):
    """围栏判定流水：审计与误拦截分析的基础数据。"""
    __tablename__ = "fence_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"))
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id"))
    message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id"), nullable=True)
    stage: Mapped[str] = mapped_column(String(20))     # whitelist | classifier | second_pass | policy
    decision: Mapped[str] = mapped_column(String(10))  # allow | rewrite | reject
    category: Mapped[str] = mapped_column(String(20))  # study | entertainment | sensitive | other | unknown
    confidence: Mapped[float] = mapped_column(default=1.0)
    detail: Mapped[str] = mapped_column(Text, default="")
    intent: Mapped[str] = mapped_column(String(30), default="")
    safety_education: Mapped[bool] = mapped_column(Boolean, default=False)

    message: Mapped["Message"] = relationship(back_populates="fence_events")


class FenceFeedback(TimestampMixin, Base):
    """家长误判反馈和学生消息举报。"""
    __tablename__ = "fence_feedback"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id"), index=True)
    message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id"), nullable=True)
    fence_event_id: Mapped[int | None] = mapped_column(ForeignKey("fence_events.id"), nullable=True)
    reporter_role: Mapped[str] = mapped_column(String(20), default="guardian")
    reporter_id: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(30), default="false_positive")
    note: Mapped[str] = mapped_column(String(500), default="")
    status: Mapped[str] = mapped_column(String(20), default="open")  # open|reviewed|dismissed
    reviewed_by: Mapped[str | None] = mapped_column(String(50), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reply_text: Mapped[str] = mapped_column(String(1000), default="")


class ActiveTime(TimestampMixin, Base):
    """学生每日真实使用时长（端侧心跳上报累计）。P1 时长管控的数据源。"""
    __tablename__ = "active_times"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    day: Mapped[str] = mapped_column(String(10), index=True)  # 本地日 YYYY-MM-DD（TZ_OFFSET_HOURS 换算）
    seconds: Mapped[int] = mapped_column(Integer, default=0)


class HeartbeatReport(TimestampMixin, Base):
    """Acknowledged native time reports; retries must never add time twice."""
    __tablename__ = "heartbeat_reports"
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), primary_key=True)
    report_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    device_id: Mapped[int] = mapped_column(Integer)
    seconds: Mapped[int] = mapped_column(Integer)
    ended_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    response_json: Mapped[str] = mapped_column(Text)
    __table_args__ = (Index("ix_heartbeat_report_created", "created_at"),)


class Favorite(TimestampMixin, Base):
    """学习沉淀（P2 最小版）：学生收藏的对话消息（含原文，公式可复用）。"""
    __tablename__ = "favorites"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id"))
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id"), unique=True)
    role: Mapped[str] = mapped_column(String(10))
    content: Mapped[str] = mapped_column(Text)  # 收藏时快照


class AdminUser(TimestampMixin, Base):
    """CMS 管理员（P2 RBAC）：super=全部权限；admin=运营管理；support=客服只读。

    登录后发 session_token，并与库中记录比对。
    """
    __tablename__ = "admin_users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(50), unique=True)
    password_hash: Mapped[str] = mapped_column(String(160))
    role: Mapped[str] = mapped_column(String(20), default="admin")  # super | admin | support (ops兼容)
    session_token: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    session_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    note: Mapped[str] = mapped_column(String(100), default="")


class AdminLog(TimestampMixin, Base):
    """管理员操作日志：敏感操作（赠送/扣除/分组变更）全程留痕。"""
    __tablename__ = "admin_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    admin: Mapped[str] = mapped_column(String(50))
    action: Mapped[str] = mapped_column(String(40))
    detail: Mapped[str] = mapped_column(Text, default="")


class Subscription(TimestampMixin, Base):
    """家庭订阅：国内注册默认 30 天、Google 登录注册 3 天免费试用；到期未续费则学生端被拦截（P0 商业闭环）。

    一family一行（当前有效订阅）；支付通道骨架期为 mock，生产接微信/支付宝（需商户资质）。
    """
    __tablename__ = "subscriptions"
    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("families.id"), unique=True)
    plan: Mapped[str] = mapped_column(String(20), default="free_trial")  # free_trial | monthly | permanent
    trial_extension_claimed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    paid_amount: Mapped[float] = mapped_column(default=0.0)   # 累计实付（元）
    paid_amount_cents: Mapped[int] = mapped_column(Integer, default=0)
    provider: Mapped[str] = mapped_column(String(20), default="mock")  # mock|wechat|alipay
    seat_count: Mapped[int] = mapped_column(Integer, default=1)
    base_price_snapshot: Mapped[float] = mapped_column(Float, default=66.0)
    additional_seat_price_snapshot: Mapped[float] = mapped_column(Float, default=33.0)
    base_price_snapshot_cents: Mapped[int] = mapped_column(Integer, default=6600)
    additional_seat_price_snapshot_cents: Mapped[int] = mapped_column(Integer, default=3300)


class PricingConfig(TimestampMixin, Base):
    """CMS 生效的订阅策略；新家庭/新订单读取当前版本。"""
    __tablename__ = "pricing_configs"
    id: Mapped[int] = mapped_column(primary_key=True)
    base_monthly_price: Mapped[float] = mapped_column(Float, default=66.0)
    additional_seat_price: Mapped[float] = mapped_column(Float, default=33.0)
    # Integer cents are the source of truth; yuan float columns remain as a
    # read-compatible mirror for existing deployments and clients.
    base_monthly_price_cents: Mapped[int] = mapped_column(Integer, default=6600)
    additional_seat_price_cents: Mapped[int] = mapped_column(Integer, default=3300)
    trial_days: Mapped[int] = mapped_column(Integer, default=30)
    post_trial_daily_free_count: Mapped[int] = mapped_column(Integer, default=0)
    version: Mapped[int] = mapped_column(Integer, default=1, unique=True)


class SubscriptionOrder(TimestampMixin, Base):
    __tablename__ = "subscription_orders"
    __table_args__ = (Index("uq_family_pending_payment", "family_id", unique=True,
                           sqlite_where=text("status = 'pending' AND provider IN ('demo', 'wechat')"),
                           postgresql_where=text("status = 'pending' AND provider IN ('demo', 'wechat')")),)
    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("families.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))  # subscription|seat_add|grant|revoke|refund
    amount: Mapped[float] = mapped_column(Float, default=0.0)
    amount_cents: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    price_snapshot: Mapped[str] = mapped_column(Text, default="{}")
    idempotency_key: Mapped[str | None] = mapped_column(String(100), unique=True, nullable=True)
    provider: Mapped[str] = mapped_column(String(20), default="mock")
    out_trade_no: Mapped[str | None] = mapped_column(String(32), unique=True, nullable=True)
    transaction_id: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    payment_params: Mapped[str] = mapped_column(Text, default="{}")


class Notification(TimestampMixin, Base):
    """家长通知：安全告警（不可关闭）/围栏事件/额度/系统。P0 安全闭环。"""
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("families.id"), index=True)
    type: Mapped[str] = mapped_column(String(20), index=True)  # security|fence|quota|system
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    title: Mapped[str] = mapped_column(String(100))
    body: Mapped[str] = mapped_column(Text, default="")
    conversation_id: Mapped[int | None] = mapped_column(ForeignKey("conversations.id"), nullable=True)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)


class FenceConfig(TimestampMixin, Base):
    __tablename__ = "fence_configs"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(50), unique=True)
    base_url: Mapped[str] = mapped_column(String(500))
    api_key: Mapped[str] = mapped_column(String(500))
    model_id: Mapped[str] = mapped_column(String(120))


class LLMGroup(TimestampMixin, Base):
    """LLM 分组：CMS 可配置的模型分组（provider+模型+Key 引用），支持灰度/切换/降级。

    api_key 存明文仅限开发环境骨架；生产应存密管引用（key_ref），此处保留字段双轨。
    is_active 保留旧接口兼容；学生端默认老师按 ChannelTeacherDefault 的渠道配置选择。
    """
    __tablename__ = "llm_groups"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(50), unique=True)
    provider: Mapped[str] = mapped_column(String(20))          # glm|deepseek|kimi|openrouter
    chat_model: Mapped[str] = mapped_column(String(120))
    fence_model: Mapped[str] = mapped_column(String(80))
    api_key: Mapped[str] = mapped_column(String(500), default="")
    base_url: Mapped[str] = mapped_column(String(500), default="")
    fence_config_id: Mapped[int | None] = mapped_column(ForeignKey("fence_configs.id"), nullable=True)
    fence_config: Mapped["FenceConfig | None"] = relationship()
    daily_message_cap: Mapped[int] = mapped_column(Integer, default=0)  # 0=用全局
    note: Mapped[str] = mapped_column(String(200), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)  # 旧接口的全局默认
    # 标签绑定（唯一）：设置后，持此标签的家庭路由到本分组（优先级高于全局 is_active）
    tag: Mapped[str | None] = mapped_column(String(50), unique=True, nullable=True)
    teacher_name: Mapped[str] = mapped_column(String(50), default="AI 老师")
    teacher_avatar_url: Mapped[str] = mapped_column(String(500), default="")
    teacher_enabled: Mapped[bool] = mapped_column(Boolean, default=True)  # 可同时激活多位老师
    teacher_channel: Mapped[str] = mapped_column(String(20), default="all", server_default="all")
    teacher_sort_order: Mapped[int] = mapped_column(Integer, default=0)
    post_trial_free_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    post_trial_daily_free_count: Mapped[int] = mapped_column(Integer, default=0)
    image_input_mode: Mapped[str] = mapped_column(String(12), default="off", server_default="off")
    vision_test_signature: Mapped[str] = mapped_column(String(64), default="", server_default="")
    vision_config_id: Mapped[int | None] = mapped_column(ForeignKey("image_model_configs.id"), nullable=True)
    image_config_id: Mapped[int | None] = mapped_column(ForeignKey("image_model_configs.id"), nullable=True)
    diagram_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    auto_diagram: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    image_daily_cap: Mapped[int] = mapped_column(Integer, default=10, server_default="10")


class ChannelTeacherDefault(Base):
    __tablename__ = "channel_teacher_defaults"
    channel: Mapped[str] = mapped_column(String(20), primary_key=True)
    teacher_group_id: Mapped[int | None] = mapped_column(
        ForeignKey("llm_groups.id", ondelete="SET NULL"), nullable=True)


class ImageModelConfig(TimestampMixin, Base):
    __tablename__ = "image_model_configs"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    kind: Mapped[str] = mapped_column(String(12))  # vision | generation
    protocol: Mapped[str] = mapped_column(String(24))  # openai | dashscope | dashscope-wan
    base_url: Mapped[str] = mapped_column(String(500))
    model_id: Mapped[str] = mapped_column(String(120))
    api_key: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    supports_edit: Mapped[bool] = mapped_column(Boolean, default=False)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    tested_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    price_in: Mapped[float] = mapped_column(Float, default=0)
    price_out: Mapped[float] = mapped_column(Float, default=0)


class MediaAsset(TimestampMixin, Base):
    __tablename__ = "media_assets"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    student_id: Mapped[int | None] = mapped_column(ForeignKey("students.id"), nullable=True, index=True)
    message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id"), nullable=True, index=True)
    object_key: Mapped[str] = mapped_column(String(300), unique=True)
    upload_key: Mapped[str] = mapped_column(String(300), default="")
    status: Mapped[str] = mapped_column(String(16), default="uploading")
    mime_type: Mapped[str] = mapped_column(String(40), default="image/jpeg")
    byte_size: Mapped[int] = mapped_column(Integer, default=0)
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    analysis_json: Mapped[str] = mapped_column(Text, default="{}")


class ImageJob(TimestampMixin, Base):
    __tablename__ = "image_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id"), unique=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    teacher_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    state: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    snapshot_json: Mapped[str] = mapped_column(Text)
    plan_json: Mapped[str] = mapped_column(Text, default="{}")
    asset_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error: Mapped[str] = mapped_column(String(200), default="")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)


class UsageLog(TimestampMixin, Base):
    """模型用量：成本模型的实际数据来源（对接 cost-model.xlsx 的 token 假设）。"""
    __tablename__ = "usage_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int | None] = mapped_column(ForeignKey("students.id"), nullable=True)
    purpose: Mapped[str] = mapped_column(String(20))   # chat | fence_classify | fence_second
    provider: Mapped[str] = mapped_column(String(20))
    model: Mapped[str] = mapped_column(String(120))
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[float] = mapped_column(default=0.0)


class StudentGrade(TimestampMixin, Base):
    __tablename__ = "student_grades"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    subject: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(100), default="")
    exam_date: Mapped[str] = mapped_column(String(10))
    term: Mapped[str] = mapped_column(String(30), default="")
    score: Mapped[float] = mapped_column(Float)
    max_score: Mapped[float] = mapped_column(Float)
    grade_type: Mapped[str] = mapped_column(String(20), default="exam")
    note: Mapped[str] = mapped_column(Text, default="")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    current_version: Mapped[int] = mapped_column(Integer, default=1)


class StudentGradeVersion(TimestampMixin, Base):
    __tablename__ = "student_grade_versions"
    id: Mapped[int] = mapped_column(primary_key=True)
    grade_id: Mapped[int] = mapped_column(ForeignKey("student_grades.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    subject: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(100), default="")
    exam_date: Mapped[str] = mapped_column(String(10))
    term: Mapped[str] = mapped_column(String(30), default="")
    score: Mapped[float] = mapped_column(Float)
    max_score: Mapped[float] = mapped_column(Float)
    grade_type: Mapped[str] = mapped_column(String(20), default="exam")
    note: Mapped[str] = mapped_column(Text, default="")
    edited_by_role: Mapped[str] = mapped_column(String(20))
    edited_by_id: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(200), default="")
    __table_args__ = (UniqueConstraint("grade_id", "version", name="uq_grade_version"),)


class AcademicAssessment(TimestampMixin, Base):
    __tablename__ = "academic_assessments"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    period_from: Mapped[str] = mapped_column(String(10))
    period_to: Mapped[str] = mapped_column(String(10))
    input_data_version: Mapped[str] = mapped_column(String(200), default="")
    model: Mapped[str] = mapped_column(String(100), default="")
    status: Mapped[str] = mapped_column(String(20), default="ready")
    result_json: Mapped[str] = mapped_column(Text, default="{}")


class WellbeingAssessment(TimestampMixin, Base):
    __tablename__ = "wellbeing_assessments"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    period_from: Mapped[str] = mapped_column(String(10))
    period_to: Mapped[str] = mapped_column(String(10))
    input_data_version: Mapped[str] = mapped_column(String(200), default="")
    model: Mapped[str] = mapped_column(String(100), default="")
    status: Mapped[str] = mapped_column(String(20), default="ready")
    result_json: Mapped[str] = mapped_column(Text, default="{}")
    ack_status: Mapped[str] = mapped_column(String(20), default="pending")


class AssessmentAudit(TimestampMixin, Base):
    __tablename__ = "assessment_audits"
    id: Mapped[int] = mapped_column(primary_key=True)
    assessment_type: Mapped[str] = mapped_column(String(20))
    assessment_id: Mapped[int] = mapped_column(Integer)
    actor_role: Mapped[str] = mapped_column(String(20))
    actor_id: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(30))


class LearningFeedback(TimestampMixin, Base):
    __tablename__ = "learning_feedback"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id"), unique=True)
    action: Mapped[str] = mapped_column(String(20))


class RewardRedemption(TimestampMixin, Base):
    __tablename__ = "reward_redemptions"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    guardian_id: Mapped[int] = mapped_column(ForeignKey("guardians.id"))
    reward: Mapped[str] = mapped_column(String(200))
    stars: Mapped[int] = mapped_column(Integer)
    request_id: Mapped[str] = mapped_column(String(64))
    agreement_id: Mapped[int | None] = mapped_column(ForeignKey("reward_agreements.id"), nullable=True)
    fulfillment: Mapped[str] = mapped_column(String(100), default="", server_default="")
    fulfilled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (UniqueConstraint("student_id", "request_id"),)


class LearningFeedbackEvent(TimestampMixin, Base):
    __tablename__ = "learning_feedback_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id"))
    action: Mapped[str] = mapped_column(String(20))


class LearningDayReward(TimestampMixin, Base):
    __tablename__ = "learning_day_rewards"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    day: Mapped[str] = mapped_column(String(10))
    __table_args__ = (UniqueConstraint("student_id", "day"),)


class RewardAgreement(TimestampMixin, Base):
    __tablename__ = "reward_agreements"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    guardian_id: Mapped[int] = mapped_column(ForeignKey("guardians.id"))
    reward: Mapped[str] = mapped_column(String(200))
    stars: Mapped[int] = mapped_column(Integer)
    fulfillment: Mapped[str] = mapped_column(String(100))
    request_id: Mapped[str] = mapped_column(String(64))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (UniqueConstraint("student_id", "request_id"),)


class StoreAccount(TimestampMixin, Base):
    __tablename__ = "store_accounts"
    family_id: Mapped[int] = mapped_column(ForeignKey("families.id"), primary_key=True)
    account_token: Mapped[str] = mapped_column(String(36), unique=True)


class StoreSubscription(TimestampMixin, Base):
    __tablename__ = "store_subscriptions"
    __table_args__ = (UniqueConstraint("channel", "chain_key", name="uq_store_chain"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("families.id"), index=True)
    channel: Mapped[str] = mapped_column(String(20))
    chain_key: Mapped[str] = mapped_column(String(64))  # original transaction ID / SHA256(token)
    linked_chain: Mapped[str | None] = mapped_column(String(64), nullable=True)
    encrypted_token: Mapped[str] = mapped_column(Text, default="")
    product_id: Mapped[str] = mapped_column(String(200))
    seat_count: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(40))
    auto_renew: Mapped[bool] = mapped_column(Boolean, default=False)
    trial_extension_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    next_billing_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class StoreEvent(TimestampMixin, Base):
    __tablename__ = "store_events"
    event_key: Mapped[str] = mapped_column(String(100), primary_key=True)
    channel: Mapped[str] = mapped_column(String(20))
    encrypted_reference: Mapped[str] = mapped_column(Text)
    processed: Mapped[bool] = mapped_column(Boolean, default=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class StoreTransaction(TimestampMixin, Base):
    __tablename__ = "store_transactions"
    __table_args__ = (UniqueConstraint("channel", "transaction_id", name="uq_store_transaction"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("families.id"), index=True)
    channel: Mapped[str] = mapped_column(String(20))
    transaction_id: Mapped[str] = mapped_column(String(100))
    chain_key: Mapped[str] = mapped_column(String(64))
    product_id: Mapped[str] = mapped_column(String(200))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(40))
    # Store-reported prices only; not added to legacy CNY cash totals.
    price_milliunits: Mapped[int | None] = mapped_column(Integer, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)


class AnalyticsEvent(Base):
    """First-party operations facts; never store free text or external identifiers."""
    __tablename__ = "analytics_events"
    __table_args__ = (Index("ix_analytics_event_time", "name", "occurred_at"),
                     Index("ix_analytics_family_time", "family_id", "occurred_at"))
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(40))
    family_id: Mapped[int] = mapped_column(ForeignKey("families.id"))
    student_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source: Mapped[str] = mapped_column(String(20))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    properties: Mapped[str] = mapped_column(Text, default="{}")


class PerformanceTrace(Base):
    __tablename__ = "performance_traces"
    trace_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source: Mapped[str] = mapped_column(String(10), primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("families.id"), primary_key=True)
    student_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    operation: Mapped[str] = mapped_column(String(20))
    node: Mapped[str] = mapped_column(String(32))
    variant: Mapped[str] = mapped_column(String(20))
    model: Mapped[str] = mapped_column(String(120))
    mode: Mapped[str] = mapped_column(String(12))
    input_kind: Mapped[str] = mapped_column(String(10))
    result: Mapped[str] = mapped_column(String(12))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    metrics: Mapped[str] = mapped_column(Text)


class OpsHttpMinute(Base):
    """Minute-bucketed HTTP traffic aggregates for ops checks and daily reports."""
    __tablename__ = "ops_http_minutes"
    __table_args__ = (Index("ix_ops_http_minutes_ts", "minute_ts"),)
    minute_ts: Mapped[int] = mapped_column(Integer, primary_key=True)
    method: Mapped[str] = mapped_column(String(10), primary_key=True)
    route: Mapped[str] = mapped_column(String(120), primary_key=True)
    status_class: Mapped[str] = mapped_column(String(8), primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0)
    latency_sum_ms: Mapped[float] = mapped_column(Float, default=0.0)
    latency_max_ms: Mapped[float] = mapped_column(Float, default=0.0)
