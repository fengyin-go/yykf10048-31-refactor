"""占用受理单领域服务：扣额/撤回的受理结果统一落在本模块，可按租约回执检索。

受理单本身只做读取和动作回放，真正的扣减与归还边界在 settlement 里；
这里的动作规则保持与基类一致的字段/状态契约，供统一资源路由复用。
"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services import settlement


class ReservationService(BaseModuleService):
    MODULE = settlement.RESERVATION_MODULE
    ENTITY = "占用受理"
    OPERATION_TERM = "占用确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "租约编号",
        "任务类型",
        "受理状态",
        "占用凭证",
        "归还凭证",
        "已用额度",
        "附注",
    ]
    REQUIRED_FIELDS = ["租约编号", "任务类型", "受理状态"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = dict(settlement.ACTION_RULES)
    NEGATIVE_ACTIONS = ["归还确认", "未占用关闭"]

    def find_by_lease(self, lease_no: str):
        return settlement.find_reservation(lease_no)

    def create_entry(self, values):
        # 受理单只能由租约登记与执行端占用接口写入，手工登记会破坏一租约一占用。
        return None, ["占用受理单由租约登记/执行端接口受理，不能手工登记"]

    def run_action(self, entry_id: int, action: str, extras: dict | None = None):
        return None, "占用受理单的状态由占用与撤回接口统一受理，不能手工变更"
