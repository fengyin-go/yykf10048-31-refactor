"""执行端占用受理路由：实际占用与归还按租约回执幂等受理。

独立进程（执行端）只通过这两个入口触达配额台账；登记与撤回经由资源路由
进入同一套 settlement 边界，因此两种入口读到的是同一笔实际占用。
"""
from __future__ import annotations

from fastapi import APIRouter

from app.schemas import ActionResult, OccupyPayload, ReleasePayload
from app.services import settlement

router = APIRouter(prefix="/api/lease", tags=["占用受理"])


@router.post("/occupy", response_model=ActionResult)
def occupy(payload: OccupyPayload) -> ActionResult:
    from app.store import store

    lease_no = payload.租约编号.strip()
    with store.edit("lease"):
        try:
            record, deducted = settlement.occupy(
                lease_no,
                payload.request_key.strip(),
                payload.占用凭证.strip(),
                (payload.任务类型 or "").strip() or None,
            )
        except settlement.DomainRejected as exc:
            return ActionResult(ok=False, message=str(exc))
        remaining = settlement.current_remaining(record.get("任务类型", ""))
    message = (
        f"租约 {lease_no} 占用已受理，台账扣减1，剩余额度 {remaining}"
        if deducted
        else f"租约 {lease_no} 的占用请求已受理过，按原结果回放，剩余额度 {remaining}"
    )
    return ActionResult(ok=True, message=message, entry=record)


@router.post("/release", response_model=ActionResult)
def release(payload: ReleasePayload) -> ActionResult:
    from app.store import store

    lease_no = payload.租约编号.strip()
    with store.edit("lease"):
        try:
            record, remaining = settlement.release(
                lease_no, payload.归还凭证.strip()
            )
        except settlement.DomainRejected as exc:
            return ActionResult(ok=False, message=str(exc))
    return ActionResult(
        ok=True,
        message=f"租约 {lease_no} 归还已受理，剩余额度恢复为 {remaining}",
        entry=record,
    )
