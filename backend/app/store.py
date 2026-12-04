"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, module):
        """开启一次写事务。

        事务内对其他模块的写入必须先经 mark_dirty 登记，提交时与主模块一起
        原子落盘，保证受理结果与台账扣减不会各写一半。
        """
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.read(db, module)
            dirty: dict[str, list] = {}
            token = self.active.set((db, module, records, dirty))
            try:
                yield
                db.execute(
                    "UPDATE modules SET records=? WHERE name=?",
                    (json.dumps(records, ensure_ascii=False), module),
                )
                for name, rows in dirty.items():
                    db.execute(
                        "INSERT INTO modules(records, name) VALUES(?,?) "
                        "ON CONFLICT(name) DO UPDATE SET records=excluded.records",
                        (json.dumps(rows, ensure_ascii=False), name),
                    )
            finally:
                self.active.reset(token)

    def mark_dirty(self, module):
        """登记事务内将要写入的其他模块，返回其可就地修改的记录列表。"""
        active = self.active.get()
        if active is None:
            raise RuntimeError("mark_dirty 只能在 store.edit 事务内调用")
        db, current, records, dirty = active
        if module == current:
            return records
        if module not in dirty:
            dirty[module] = self.read(db, module)
        return dirty[module]

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        active = self.active.get()
        if active:
            db, current, records, dirty = active
            if module == current:
                return records
            # 事务内的跨模块读按连接缓存：首次读取即登记为脏模块的工作副本，
            # 后续 mark_dirty 拿到同一对象，就地修改在提交时一并落盘，
            # 不会出现“读到一份、写入另一份”的不一致。
            if module not in dirty:
                dirty[module] = self.read(db, module)
            return dirty[module]
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
