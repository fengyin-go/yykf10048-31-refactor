# 占用受理边界重构测试：登记、占用、撤回、归还的幂等与台账一致性
from __future__ import annotations

import pytest


@pytest.fixture()
def fresh_db(tmp_path, monkeypatch):
    """每个用例一份独立 sqlite；store 单例对象保持不变，只重建底层数据库，
    这样所有领域服务模块里持有的 store 引用仍指向同一实例（模拟进程内视角），
    而数据库文件独立，另建 Store 指向同一路径即可模拟独立进程视角。"""
    db_path = tmp_path / "settlement.sqlite3"
    monkeypatch.setenv("WORKBENCH_DB", str(db_path))

    import app.store as store_mod

    store = store_mod.store
    store.path = db_path
    with store_mod.closing(store.connect()) as db, db:
        db.execute("DROP TABLE IF EXISTS modules")
    store.__init__()

    from app.services import SERVICES

    yield SERVICES, store, str(db_path)


def _seed_quota(store, name: str, remaining: int) -> None:
    with store.edit("quota"):
        rows = store.mark_dirty("quota")
        rows.append({
            "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
            "status": "已确认",
            "pending": False,
            "abnormal": False,
            "配额名称": name,
            "周期类型": "天",
            "最大调用": "10",
            "剩余额度": str(remaining),
            "负责人": "tester",
            "附注": "",
        })


def _remaining(store, name: str) -> int:
    row = next(r for r in store.rows("quota") if r["配额名称"] == name)
    return int(row["剩余额度"])


def _register(SERVICES, store, lease_no: str, task_type: str = "跑批"):
    svc = SERVICES["lease"]
    entry, missing = svc.create_entry({
        "租约编号": lease_no,
        "任务类型": task_type,
        "分配时间": "2026-12-04 10:00",
        "过期时间": "2026-12-04 11:00",
        "负责人": "tester",
        "附注": "",
    })
    return entry, missing


class TestLegacyContract:
    def test_legacy_json_fields_status_and_reservation(self, fresh_db):
        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 5)
        entry, missing = _register(SERVICES, store, "LEAS-1001")

        # 旧 JSON 登记：字段、状态按原契约读写，不新增必填项、不改初始状态。
        assert missing == []
        assert entry["租约编号"] == "LEAS-1001"
        assert entry["status"] == "草稿"
        assert entry["pending"] is True
        for field in SERVICES["lease"].LIST_FIELDS:
            assert field in entry

        # 登记不再直接扣额：待占用期间台账不变，受理单处于待占用。
        assert _remaining(store, "跑批") == 5
        record = SERVICES["reservation"].find_by_lease("LEAS-1001")
        assert record["受理状态"] == "待占用"
        assert record["已用额度"] == 0

    def test_missing_lease_no_keeps_old_error(self, fresh_db):
        from app.routers import resource
        from app.schemas import EntryPayload

        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 5)
        # 缺租约编号：旧工具收到原错误口径（路由拼成「缺少必填字段：租约编号」）。
        entry, missing = SERVICES["lease"].create_entry({
            "任务类型": "跑批",
            "分配时间": "2026-12-04 10:00",
        })
        assert entry is None
        assert missing == ["租约编号"]

        # 经统一资源接口（旧 JSON 通道）得到同样可见的原错误文案与 ok=False。
        result = resource.create_entry(
            "lease",
            EntryPayload(values={"任务类型": "跑批", "分配时间": "2026-12-04 10:00"}),
        )
        assert result.ok is False
        assert result.message == "缺少必填字段：租约编号"

    def test_exhausted_quota_keeps_old_lease_marking(self, fresh_db):
        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 0)
        entry, _ = _register(SERVICES, store, "LEAS-1003")
        # 配额已用完时租约侧仍沿用旧口径：abnormal + 原附注文案。
        assert entry["abnormal"] is True
        assert entry["附注"] == "配额已用完"
        # 登记不扣额（也无可扣），受理单记录等待占用受理。
        assert _remaining(store, "跑批") == 0
        record = SERVICES["reservation"].find_by_lease("LEAS-1003")
        assert record["abnormal"] is True

    def test_reregister_replays_original_receipt(self, fresh_db):
        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 5)
        first, _ = _register(SERVICES, store, "LEAS-1002")
        # 旧客户端登记后配额写入失败、重送登记（含迟到答复）：回放同一条回执。
        second, missing = _register(SERVICES, store, "LEAS-1002")
        assert missing == []
        assert second["id"] == first["id"]
        assert [r for r in store.rows("lease") if r["租约编号"] == "LEAS-1002"] == [first]
        assert len([r for r in store.rows("reservation")
                    if r["租约编号"] == "LEAS-1002"]) == 1


class TestOccupyBoundary:
    def test_occupy_deducts_once_and_is_idempotent(self, fresh_db):
        from app.services import settlement

        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 3)
        entry, _ = _register(SERVICES, store, "LEAS-2001")

        with store.edit("lease"):
            record, deducted = settlement.occupy(
                "LEAS-2001", "REQ-1", "CRED-A"
            )
        assert deducted is True
        assert record["受理状态"] == "已占用"
        assert record["占用凭证"] == "CRED-A"
        assert _remaining(store, "跑批") == 2

        # 执行端掉线后重送同一请求：同一凭证回放，不重复扣额。
        with store.edit("lease"):
            again, deducted_again = settlement.occupy(
                "LEAS-2001", "REQ-1-DUP", "CRED-A"
            )
        assert deducted_again is False
        assert again["id"] == record["id"]
        assert _remaining(store, "跑批") == 2

    def test_same_occupation_cannot_transfer_to_other_task(self, fresh_db):
        from app.services import settlement

        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 3)
        _register(SERVICES, store, "LEAS-2002")
        with store.edit("lease"):
            settlement.occupy("LEAS-2002", "REQ-1", "CRED-A")

        # 另一任务拿不同凭证来抢同一笔实际占用：拒绝，台账不变。
        with store.edit("lease"):
            with pytest.raises(settlement.DomainRejected):
                settlement.occupy("LEAS-2002", "REQ-2", "CRED-B")
        assert _remaining(store, "跑批") == 2

    def test_both_entrypoints_read_same_occupation(self, fresh_db):
        from app.routers import settlement as settlement_router
        from app.schemas import OccupyPayload

        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 2)
        _register(SERVICES, store, "LEAS-2003")

        # 入口一：执行端 HTTP 风格的占用受理。
        result = settlement_router.occupy(OccupyPayload(
            租约编号="LEAS-2003", request_key="REQ-1", 占用凭证="CRED-A",
        ))
        assert result.ok is True
        # 入口二：登记/撤回侧通过领域服务读到同一笔占用，而不是第二份。
        record = SERVICES["reservation"].find_by_lease("LEAS-2003")
        assert record["受理状态"] == "已占用"
        assert record["占用凭证"] == "CRED-A"
        assert len(store.rows("reservation")) == 1

        # 执行端重送占用，仍只扣一次。
        replay = settlement_router.occupy(OccupyPayload(
            租约编号="LEAS-2003", request_key="REQ-1-RETX", 占用凭证="CRED-A",
        ))
        assert replay.ok is True
        assert _remaining(store, "跑批") == 1

    def test_quota_exhausted_rejects_occupy(self, fresh_db):
        from app.services import settlement

        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 1)
        _register(SERVICES, store, "LEAS-2004")
        with store.edit("lease"):
            settlement.occupy("LEAS-2004", "REQ-1", "CRED-A")
        with store.edit("lease"):
            with pytest.raises(settlement.DomainRejected):
                settlement.occupy("LEAS-2004", "REQ-2", "CRED-B")
        assert _remaining(store, "跑批") == 0
        # 同凭证重送仍幂等回放，不抛错也不重复扣。
        with store.edit("lease"):
            record, deducted = settlement.occupy("LEAS-2004", "REQ-1-RETX", "CRED-A")
        assert deducted is False
        assert _remaining(store, "跑批") == 0

    def test_unknown_lease_rejected(self, fresh_db):
        from app.services import settlement

        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 1)
        with store.edit("lease"):
            with pytest.raises(settlement.DomainRejected):
                settlement.occupy("LEAS-NOPE", "REQ-1", "CRED-A")


class TestWithdrawAndReturn:
    def test_withdraw_occupied_requires_credential(self, fresh_db):
        from app.services import settlement

        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 3)
        entry, _ = _register(SERVICES, store, "LEAS-3001")
        with store.edit("lease"):
            settlement.occupy("LEAS-3001", "REQ-1", "CRED-A")

        # 缺字段：按老客户端能理解的方式拒绝（ok=False 中文回执），租约状态不变。
        result, message = SERVICES["lease"].run_action(entry["id"], "撤回记录")
        assert result is None
        assert "缺少归还凭证" in message
        assert SERVICES["lease"].get_entry(entry["id"])["status"] == "草稿"
        assert _remaining(store, "跑批") == 2

    def test_withdraw_occupied_returns_quota(self, fresh_db):
        from app.services import settlement

        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 3)
        entry, _ = _register(SERVICES, store, "LEAS-3002")
        with store.edit("lease"):
            settlement.occupy("LEAS-3002", "REQ-1", "CRED-A")

        result, message = SERVICES["lease"].run_action(
            entry["id"], "撤回记录", {"归还凭证": "RET-A"}
        )
        assert result is not None
        assert result["status"] == "已撤回"
        assert _remaining(store, "跑批") == 3  # 只归还本租约那一笔
        record = SERVICES["reservation"].find_by_lease("LEAS-3002")
        assert record["受理状态"] == "已归还"
        assert record["归还凭证"] == "RET-A"

    def test_withdraw_unused_does_not_touch_ledger(self, fresh_db):
        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 3)
        entry, _ = _register(SERVICES, store, "LEAS-3003")

        # 已确认租约再次办理撤回：未实际用额，走未占用关闭、不动台账。
        result, _ = SERVICES["lease"].run_action(entry["id"], "撤回记录")
        assert result["status"] == "已撤回"
        assert _remaining(store, "跑批") == 3
        record = SERVICES["reservation"].find_by_lease("LEAS-3003")
        assert record["受理状态"] == "未占用"

    def test_completed_withdraw_resend_returns_original_number(self, fresh_db):
        from app.services import settlement

        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 3)
        entry, _ = _register(SERVICES, store, "LEAS-3004")
        with store.edit("lease"):
            settlement.occupy("LEAS-3004", "REQ-1", "CRED-A")
        first, _ = SERVICES["lease"].run_action(
            entry["id"], "撤回记录", {"归还凭证": "RET-A"}
        )

        # 原撤回请求重送：已办结记录返回原编号，不重复归还。
        second, message = SERVICES["lease"].run_action(
            entry["id"], "撤回记录", {"归还凭证": "RET-A"}
        )
        assert second["id"] == first["id"]
        assert second["租约编号"] == "LEAS-3004"
        assert "已撤回" in message
        assert _remaining(store, "跑批") == 3
        assert len([r for r in store.rows("reservation")
                    if r["租约编号"] == "LEAS-3004"]) == 1

    def test_release_credential_returns_only_matching_occupation(self, fresh_db):
        from app.routers import settlement as settlement_router
        from app.schemas import ReleasePayload
        from app.services import settlement

        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 4)
        draft1, _ = _register(SERVICES, store, "LEAS-3005")
        draft2, _ = _register(SERVICES, store, "LEAS-3006")
        with store.edit("lease"):
            settlement.occupy("LEAS-3005", "REQ-1", "CRED-A")
            settlement.occupy("LEAS-3006", "REQ-2", "CRED-B")
        assert _remaining(store, "跑批") == 2

        # 用执行端的未开始凭证只恢复另一个草稿的撤回：只归还对应占用。
        result = settlement_router.release(ReleasePayload(
            租约编号="LEAS-3006", request_key="REQ-2-RET", 归还凭证="CRED-B",
        ))
        assert result.ok is True
        assert _remaining(store, "跑批") == 3
        assert SERVICES["reservation"].find_by_lease("LEAS-3005")["受理状态"] == "已占用"
        assert SERVICES["reservation"].find_by_lease("LEAS-3006")["受理状态"] == "已归还"

        # 原撤回请求重送，返回原余额（不二次归还）。
        replay = settlement_router.release(ReleasePayload(
            租约编号="LEAS-3006", request_key="REQ-2-RET2", 归还凭证="CRED-B",
        ))
        assert replay.ok is True
        assert _remaining(store, "跑批") == 3

        # 下一份租约可以使用归还出来的额度。
        entry3, _ = _register(SERVICES, store, "LEAS-3007")
        with store.edit("lease"):
            record, deducted = settlement.occupy("LEAS-3007", "REQ-3", "CRED-C")
        assert deducted is True
        assert _remaining(store, "跑批") == 2

    def test_legacy_lease_without_reservation_withdraws(self, fresh_db):
        # 旧租约（无受理单）走原接口、原编号撤回，缺受理单按未占用关闭兼容。
        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 2)
        with store.edit("lease"):
            rows = store.mark_dirty("lease")
            legacy_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            rows.append({
                "id": legacy_id,
                "租约编号": "LEAS-LEGACY",
                "任务类型": "跑批",
                "分配时间": "2026-12-01",
                "过期时间": "2026-12-02",
                "负责人": "old-tool",
                "附注": "",
                "status": "已确认",
                "pending": False,
                "abnormal": False,
            })
        result, _ = SERVICES["lease"].run_action(legacy_id, "撤回记录")
        assert result is not None
        assert result["租约编号"] == "LEAS-LEGACY"
        assert result["status"] == "已撤回"
        assert _remaining(store, "跑批") == 2


class TestDurabilityAndBoundaries:
    def test_ledger_and_occupation_survive_separate_process(self, fresh_db):
        # 模拟收尾发生在独立进程：另一个进程加载同一份数据库，持久化与实际扣额一致。
        import app.store as store_mod
        from app.services import settlement

        SERVICES, store, db_path = fresh_db
        _seed_quota(store, "跑批", 2)
        _register(SERVICES, store, "LEAS-4001")
        with store.edit("lease"):
            settlement.occupy("LEAS-4001", "REQ-1", "CRED-A")
        assert _remaining(store, "跑批") == 1

        # 独立进程视角：单例换成指向同一数据库文件的新 Store，结束后还原。
        original = store_mod.store
        try:
            reopened = store_mod.Store()
            store_mod.store = reopened
            assert _remaining(reopened, "跑批") == 1
            record = next(
                r for r in reopened.rows("reservation")
                if r["租约编号"] == "LEAS-4001"
            )
            assert record["受理状态"] == "已占用"
            assert record["占用凭证"] == "CRED-A"

            # 独立进程里重送占用（幂等不重复扣）并完成归还。
            with reopened.edit("lease"):
                again, deducted = settlement.occupy("LEAS-4001", "REQ-1", "CRED-A")
                assert deducted is False
                returned, remaining = settlement.release("LEAS-4001", "RET-A")
            assert returned["受理状态"] == "已归还"
            assert remaining == 2
        finally:
            store_mod.store = original

        # 主进程随后读到独立进程落盘的结果，台账与占用状态对得上。
        assert _remaining(store, "跑批") == 2
        lease = next(r for r in store.rows("lease") if r["租约编号"] == "LEAS-4001")
        # 原撤回请求再经原接口重送：已办结，返回原编号、不重复归还。
        result, message = SERVICES["lease"].run_action(
            lease["id"], "撤回记录", {"归还凭证": "RET-A"}
        )
        assert result["status"] == "已撤回"
        assert result["租约编号"] == "LEAS-4001"
        assert _remaining(store, "跑批") == 2

    def test_reservation_cannot_be_manually_edited(self, fresh_db):
        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 2)
        _register(SERVICES, store, "LEAS-4002")
        entry, missing = SERVICES["reservation"].create_entry({"租约编号": "X"})
        assert entry is None and missing
        record = SERVICES["reservation"].find_by_lease("LEAS-4002")
        result, message = SERVICES["reservation"].run_action(record["id"], "占用确认")
        assert result is None
        assert "统一受理" in message

    def test_withdraw_keeps_deadletter_finishing_behavior(self, fresh_db):
        from app.services import settlement

        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 2)
        entry, _ = _register(SERVICES, store, "LEAS-4003")
        with store.edit("lease"):
            settlement.occupy("LEAS-4003", "REQ-1", "CRED-A")
        SERVICES["lease"].run_action(entry["id"], "撤回记录", {"归还凭证": "RET-A"})
        dead = [r for r in store.rows("deadletter") if r["死信编号"] == f"DL-{entry['id']}"]
        assert len(dead) == 1
        assert dead[0]["abnormal"] is True

    def test_withdraw_via_generic_route_keeps_old_interface(self, fresh_db):
        # 撤回经办人仍用原接口、原编号处理：缺字段按老客户端方式拒绝，带凭证受理。
        from app.routers import resource
        from app.schemas import ActionPayload
        from app.services import settlement

        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 2)
        entry, _ = _register(SERVICES, store, "LEAS-4004")
        with store.edit("lease"):
            settlement.occupy("LEAS-4004", "REQ-1", "CRED-A")

        rejected = resource.run_action(
            "lease", entry["id"], ActionPayload(action="撤回记录")
        )
        assert rejected.ok is False
        assert rejected.message == "缺少归还凭证，撤回无法受理"

        accepted = resource.run_action(
            "lease", entry["id"], ActionPayload(action="撤回记录", 归还凭证="RET-A")
        )
        assert accepted.ok is True
        assert accepted.entry["租约编号"] == "LEAS-4004"

    def test_closed_withdraw_read_returns_original_number(self, fresh_db):
        # 已经办结的撤回记录读取仍返回原编号（GET 详情与列表过滤均可读）。
        from app.services import settlement

        SERVICES, store, _ = fresh_db
        _seed_quota(store, "跑批", 2)
        entry, _ = _register(SERVICES, store, "LEAS-4005")
        with store.edit("lease"):
            settlement.occupy("LEAS-4005", "REQ-1", "CRED-A")
        SERVICES["lease"].run_action(entry["id"], "撤回记录", {"归还凭证": "RET-A"})

        detail = SERVICES["lease"].get_entry(entry["id"])
        assert detail["租约编号"] == "LEAS-4005"
        assert detail["status"] == "已撤回"
        items, total = SERVICES["lease"].list_entries(
            filters={"租约编号": "LEAS-4005"}
        )
        assert total == 1
        assert items[0]["租约编号"] == "LEAS-4005"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
