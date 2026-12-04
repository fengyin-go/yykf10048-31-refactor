"""租约分配领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

受理边界收拢说明
----------------
旧实现的 after_create 直接改配额台账，与配额配置各写一遍收尾，登记结果和
实际扣额可能对不上。现在登记只落租约回执与一条待占用受理单，扣额/归还统一
交给 settlement：执行端实际占用成功才扣，撤回按是否已用额区分归还或关闭。
租约的字段、状态、动作名称与回执结构保持旧契约不变。

事务入口仍由基类 create_entry/run_action 打开，本类只重写 _create_entry 与
_run_action，因此受理单、配额台账与租约回执在同一事务内提交，失败整体回滚。
"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services import settlement
from app.store import store


class LeaseService(BaseModuleService):
    MODULE = "lease"
    ENTITY = "租约"
    OPERATION_TERM = "租约确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["租约编号", "任务类型", "分配时间", "过期时间", "负责人", "附注"]
    REQUIRED_FIELDS = ["租约编号", "任务类型", "分配时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"租约确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values):
        missing = [
            field
            for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            # 错误口径保持旧客户端可见的原样，由路由拼成同一句提示。
            return None, missing

        lease_no = str(values.get("租约编号")).strip()
        duplicate = next(
            (row for row in store.rows(self.MODULE) if row.get("租约编号") == lease_no),
            None,
        )
        if duplicate is not None:
            # 登记重送（含迟到答复后的重放）：回放原回执，不重复建单、不重复扣额。
            return duplicate, []

        entry, missing = super()._create_entry(values)
        if entry is None:
            return None, missing
        # 只登记待占用受理单；配额已用完的标记口径沿用旧版 abnormal/附注。
        record = settlement.open_reservation(entry)
        if record.get("abnormal"):
            entry["abnormal"] = True
            entry["附注"] = "配额已用完"
        return entry, []

    def _run_action(self, entry_id, action, extras: dict | None = None):
        if action != "撤回记录":
            return super()._run_action(entry_id, action, extras)
        extras = extras or {}

        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        lease_no = entry.get("租约编号", "")
        reservation = settlement.find_reservation(lease_no)
        credential = str(extras.get("归还凭证") or "").strip()

        if entry.get("status") == "已撤回":
            # 撤回请求重送：已办结记录返回原编号与原受理结果，不重复归还。
            return entry, f"{self.ENTITY}已撤回记录"
        if reservation is not None and reservation["受理状态"] == settlement.STATUS_HELD:
            # 已确认且实际占用过：必须带归还凭证，缺字段按老客户端能理解的方式拒绝。
            if not credential:
                return None, "缺少归还凭证，撤回无法受理"
            settlement.release(lease_no, credential)
        else:
            # 未实际用额：关闭受理单、不动台账，旧租约无受理单时同样兼容。
            settlement.close_unused(lease_no)

        entry["status"] = "已撤回"
        entry["pending"] = False
        entry["abnormal"] = True
        self.after_action(entry, action)
        return entry, f"{self.ENTITY}已{action}"

    def after_action(self, entry, action):
        # 回收确认与撤回的死信收尾行为保持旧版不变。
        if action == "回收确认" or entry.get("status") == "已撤回":
            dr = store.mark_dirty("deadletter")
            did = max((int(r.get("id", 0)) for r in dr), default=0) + 1
            dr.append({
                "id": did,
                "死信编号": f"DL-{entry['id']}",
                "原始队列": entry.get("任务类型", ""),
                "失败原因": "租约超时未确认",
                "重投次数": 0,
                "负责人": entry.get("负责人", ""),
                "附注": "",
                "status": "草稿",
                "pending": True,
                "abnormal": True,
            })
