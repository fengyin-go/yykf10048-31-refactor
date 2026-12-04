"""占用受理边界：租约登记的扣额与撤回的归还收拢到这里。

设计要点
--------
- 每个租约编号至多对应一条占用记录（reservation），独立进程也只能读到
  同一笔实际占用，执行端重送占用请求按请求凭证幂等处理，不会重复转给其他任务。
- 扣减与归还都按租约回执（租约编号）识别配额行，并在同一事务内把受理结果
  回写配额台账（剩余额度），持久化结果与实际扣额始终对得上。
- 受理结果（待占用/已占用/已归还/未占用）只落在占用记录上，租约登记的
  字段、状态与回执结构保持旧契约不变。
"""
from __future__ import annotations

from typing import Any

from app import store as store_module

RESERVATION_MODULE = "reservation"


def _store():
    # 经模块属性取单例：独立进程替换 app.store.store 后，本模块立即看到新实例。
    return store_module.store

# 受理状态机：登记即进入待占用；执行端占用成功后为已占用；撤回按是否真正
# 用额归入已归还（曾占用）或未占用（未占用即撤回）。
STATUS_OPEN = "待占用"
STATUS_HELD = "已占用"
STATUS_RETURNED = "已归还"
STATUS_UNUSED = "未占用"

ACTION_RULES = {
    "占用确认": STATUS_HELD,
    "归还确认": STATUS_RETURNED,
    "未占用关闭": STATUS_UNUSED,
}


class DomainRejected(Exception):
    """领域校验拒绝：由路由层翻译成旧客户端能理解的 ok=False 回执。"""


def _parse_amount(value: Any) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def find_reservation(lease_no: str) -> dict[str, Any] | None:
    return next(
        (
            row
            for row in _store().rows(RESERVATION_MODULE)
            if row.get("租约编号") == lease_no
        ),
        None,
    )


def find_lease(lease_no: str) -> dict[str, Any] | None:
    return next(
        (row for row in _store().rows("lease") if row.get("租约编号") == lease_no),
        None,
    )


def _quota_row(task_type: str) -> dict[str, Any] | None:
    return next(
        (row for row in _store().rows("quota") if row.get("配额名称", "") == task_type),
        None,
    )


def _next_id(rows: list[dict[str, Any]]) -> int:
    return max((int(row.get("id", 0)) for row in rows), default=0) + 1


def open_reservation(entry: dict[str, Any]) -> dict[str, Any]:
    """租约登记受理：按租约回执登记一条待占用记录，不立即扣额。

    旧逻辑在登记时直接扣配额，扣额失败会让持久化结果与执行端之后的实际占用
    对不上。现在额度只在执行端实际占用成功时扣减；配额已用完只做受理标记，
    仍沿用旧口径给租约打上 abnormal/附注。
    """
    rows = _store().mark_dirty(RESERVATION_MODULE)
    lease_no = entry["租约编号"]
    existing = next(
        (row for row in rows if row.get("租约编号") == lease_no), None
    )
    if existing is not None:
        # 登记重送：同一租约编号的受理单只建一次，回执仍以原记录为准。
        return existing
    quota = _quota_row(entry.get("任务类型", ""))
    exhausted = quota is not None and _parse_amount(quota.get("剩余额度")) <= 0
    record = {
        "id": _next_id(rows),
        "租约编号": lease_no,
        "任务类型": entry.get("任务类型", ""),
        "受理状态": STATUS_OPEN,
        "占用凭证": "",
        "归还凭证": "",
        "已用额度": 0,
        "status": "草稿",
        "pending": True,
        "abnormal": bool(exhausted),
        "附注": "配额已用完，等待执行端占用受理" if exhausted else "",
    }
    rows.append(record)
    return record


def occupy(
    lease_no: str, request_key: str, credential: str, task_type: str | None = None
) -> tuple[dict[str, Any], bool]:
    """执行端实际占用受理。

    返回 (占用记录, 是否本次实际扣额)。同一凭证重送直接回放旧结果；
    凭证不同但该租约已占用则拒绝，避免同一笔额度被重复转给其他任务。
    扣额与受理状态在同一事务内提交，进程掉线后重送仍只扣一次。
    """
    lease = find_lease(lease_no)
    if lease is None:
        raise DomainRejected(f"租约编号 {lease_no} 不存在，占用请求无法受理")
    reservation = find_reservation(lease_no)
    if reservation is None:
        # 兼容旧客户端：先有执行端请求、后补登记的场景，按当前租约补建受理单。
        rows = _store().mark_dirty(RESERVATION_MODULE)
        reservation = {
            "id": _next_id(rows),
            "租约编号": lease_no,
            "任务类型": lease.get("任务类型", ""),
            "受理状态": STATUS_OPEN,
            "占用凭证": "",
            "归还凭证": "",
            "已用额度": 0,
            "status": "草稿",
            "pending": True,
            "abnormal": False,
            "附注": "",
        }
        rows.append(reservation)

    if reservation["受理状态"] == STATUS_HELD:
        if reservation.get("占用凭证") and reservation["占用凭证"] != credential:
            raise DomainRejected(
                f"租约编号 {lease_no} 的占用已由凭证 {reservation['占用凭证']} 受理，"
                "不能重复转给其他任务"
            )
        return reservation, False
    if reservation["受理状态"] in (STATUS_RETURNED, STATUS_UNUSED):
        raise DomainRejected(
            f"租约编号 {lease_no} 的占用受理已结束（{reservation['受理状态']}），不再受理占用"
        )

    # 配额按租约回执识别：任务类型以受理单（来自登记）为准，执行端上报的
    # 类型只在一致时采用，避免占用与归还落到不同配额行。
    own_type = reservation.get("任务类型", "")
    effective_type = own_type if not task_type or task_type == own_type else own_type
    quota = _quota_row(effective_type)
    if quota is None:
        raise DomainRejected(
            f"任务类型 {reservation.get('任务类型', '')} 没有对应配额，占用请求无法受理"
        )
    remaining = _parse_amount(quota.get("剩余额度"))
    if remaining <= 0:
        raise DomainRejected("配额已用完，占用请求无法受理")

    quota_rows = _store().mark_dirty("quota")
    target = next(row for row in quota_rows if row.get("id") == quota["id"])
    target["剩余额度"] = str(remaining - 1)
    reservation["占用凭证"] = credential
    reservation["受理状态"] = STATUS_HELD
    reservation["已用额度"] = 1
    reservation["status"] = "待确认"
    reservation["pending"] = True
    reservation["abnormal"] = False
    reservation["附注"] = (
        f"占用请求 {request_key} 已受理，台账扣减1" if request_key else "台账扣减1"
    )
    return reservation, True


def close_unused(lease_no: str, reason: str = "") -> dict[str, Any]:
    """撤回受理（未实际用额）：占用单关闭为未占用，不动配额台账。"""
    reservation = find_reservation(lease_no)
    if reservation is None:
        rows = _store().mark_dirty(RESERVATION_MODULE)
        reservation = {
            "id": _next_id(rows),
            "租约编号": lease_no,
            "任务类型": "",
            "受理状态": STATUS_UNUSED,
            "占用凭证": "",
            "归还凭证": "",
            "已用额度": 0,
            "status": "已撤回",
            "pending": False,
            "abnormal": True,
            "附注": reason or "撤回时无占用记录，按未占用关闭",
        }
        rows.append(reservation)
        return reservation
    if reservation["受理状态"] in (STATUS_RETURNED, STATUS_UNUSED):
        return reservation
    reservation["受理状态"] = STATUS_UNUSED
    reservation["status"] = "已撤回"
    reservation["pending"] = False
    reservation["abnormal"] = True
    if reason:
        reservation["附注"] = reason
    return reservation


def release(lease_no: str, credential: str) -> tuple[dict[str, Any], int]:
    """撤回受理（曾实际用额）：按租约回执归还对应占用并回写台账。

    只归还该租约自己那一笔；重送归还请求按归还凭证幂等，返回原余额。
    返回 (占用记录, 归还后的剩余额度)。
    """
    reservation = find_reservation(lease_no)
    if reservation is None:
        raise DomainRejected(
            f"租约编号 {lease_no} 没有可归还的实际占用，归还请求无法受理"
        )
    quota = _quota_row(reservation.get("任务类型", ""))
    current = _parse_amount(quota.get("剩余额度")) if quota else 0
    if reservation["受理状态"] == STATUS_RETURNED:
        # 归还请求重送：同凭证回放原余额，不同凭证拒绝，绝不二次归还。
        if reservation.get("归还凭证") != credential:
            raise DomainRejected(
                f"租约编号 {lease_no} 的归还已由凭证 {reservation.get('归还凭证')} 受理，"
                "不能重复归还"
            )
        return reservation, current
    if reservation["受理状态"] != STATUS_HELD:
        raise DomainRejected(
            f"租约编号 {lease_no} 没有可归还的实际占用，归还请求无法受理"
        )
    if not credential:
        raise DomainRejected("缺少归还凭证，撤回无法受理")

    quota = _quota_row(reservation.get("任务类型", ""))
    quota_rows = _store().mark_dirty("quota")
    if quota is not None:
        target = next(row for row in quota_rows if row.get("id") == quota["id"])
        used = int(reservation.get("已用额度") or 0) or 1
        target["剩余额度"] = str(_parse_amount(target.get("剩余额度")) + used)
        remaining = _parse_amount(target["剩余额度"])
    else:
        remaining = 0

    reservation["归还凭证"] = credential
    reservation["受理状态"] = STATUS_RETURNED
    reservation["status"] = "已撤回"
    reservation["pending"] = False
    reservation["abnormal"] = False
    reservation["附注"] = f"归还凭证 {credential} 已受理，台账归还{reservation.get('已用额度', 1)}"
    return reservation, remaining


def current_remaining(task_type: str) -> int | None:
    quota = _quota_row(task_type)
    return _parse_amount(quota.get("剩余额度")) if quota is not None else None
