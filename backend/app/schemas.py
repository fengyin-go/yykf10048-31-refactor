"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None


class EntryPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None


class ActionPayload(BaseModel):
    action: str
    remark: str | None = None
    # 撤回已实际占用的旧租约时，执行端用该凭证请求归还；缺字段仍按旧口径拒绝。
    归还凭证: str | None = None
    request_key: str | None = None


class OccupyPayload(BaseModel):
    """执行端实际占用请求：request_key 为请求标识，凭证用于幂等与重复占用识别。"""

    租约编号: str
    request_key: str
    占用凭证: str
    任务类型: str | None = None


class ReleasePayload(BaseModel):
    """执行端/撤回经办人的归还请求：未开始的凭证只归还对应那一笔占用。"""

    租约编号: str
    request_key: str
    归还凭证: str
