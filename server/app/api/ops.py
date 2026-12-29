"""Read-only operations reporting endpoints authenticated by dedicated machine token."""
import datetime as dt
import ipaddress
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..models import AdminLog
from ..services.ops_report import build_check, build_report

router = APIRouter(prefix="/ops", tags=["ops"])


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _ip_allowed(ip_str: str, allowlist_raw: str) -> bool:
    entries = [item.strip() for item in allowlist_raw.split(",") if item.strip()]
    if not entries:
        return True
    try:
        client_addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    for entry in entries:
        try:
            if "/" in entry:
                if client_addr in ipaddress.ip_network(entry, strict=False):
                    return True
            elif client_addr == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue
    return False


def _audit_auth_failure(db: Session, action: str, path: str, ip: str) -> None:
    try:
        db.add(AdminLog(admin="ops-agent", action=action, detail=f"path={path} ip={ip}"))
        db.commit()
    except Exception:
        db.rollback()


def require_ops_token(
    request: Request,
    authorization: str = Header(default=""),
    db: Session = Depends(get_db),
) -> None:
    configured = settings.ops_report_token.strip()
    if not configured:
        # Disabled by default when OPS_REPORT_TOKEN is not configured.
        raise HTTPException(404, "Not Found")

    ip = _client_ip(request)
    if settings.ops_allowed_ips.strip() and not _ip_allowed(ip, settings.ops_allowed_ips):
        _audit_auth_failure(db, "ops.auth.ip_denied", request.url.path, ip)
        raise HTTPException(403, "IP not allowed")

    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        _audit_auth_failure(db, "ops.auth.failed", request.url.path, ip)
        raise HTTPException(401, "Invalid ops token")

    if not secrets.compare_digest(token.strip().encode("utf-8"), configured.encode("utf-8")):
        _audit_auth_failure(db, "ops.auth.failed", request.url.path, ip)
        raise HTTPException(401, "Invalid ops token")


@router.get("/check", dependencies=[Depends(require_ops_token)])
def ops_check(
    response: Response,
    hours: int = Query(default=1, ge=1, le=24),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    return build_check(db, hours=hours)


@router.get("/report", dependencies=[Depends(require_ops_token)])
def ops_report(
    response: Response,
    date: dt.date | None = Query(default=None),
    hours: int = Query(default=24, ge=1, le=168),
    include_performance: bool = True,
    include_funnels: bool = True,
    funnel_days: int = Query(default=7, ge=1, le=31),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    return build_report(
        db,
        target_date=date,
        hours=hours,
        include_performance=include_performance,
        include_funnels=include_funnels,
        funnel_days=funnel_days,
    )
