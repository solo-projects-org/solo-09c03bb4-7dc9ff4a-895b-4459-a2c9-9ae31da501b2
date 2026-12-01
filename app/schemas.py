"""请求数据模型。"""
from typing import Annotated, List, Literal

from pydantic import BaseModel, Field, model_validator


class ScoreIn(BaseModel):
    work_id: int
    # 0~100 的整数分；strict 拒绝布尔、浮点与数字字符串。
    score: Annotated[int, Field(strict=True, ge=0, le=100)]


class SubmissionIn(BaseModel):
    """整份报送：未列出的获派作品视为缺项；重复报送即整份换报，覆盖旧报送。"""

    scores: List[ScoreIn] = []


class MergeCreateIn(BaseModel):
    """发起重复编号合并预览。

    两种等价写法：
    - ``{"keep_id": 1, "drop_id": 2}`` 直接指定保留号与撤下号；
    - ``{"work_ids": [1, 2], "keep_id": 1}`` 从两个编号中指定保留号。
    """

    keep_id: Annotated[int, Field(strict=True)] | None = None
    drop_id: Annotated[int, Field(strict=True)] | None = None
    work_ids: List[Annotated[int, Field(strict=True)]] | None = None

    @model_validator(mode="after")
    def _normalize_pair(self) -> "MergeCreateIn":
        if self.work_ids is not None:
            if len(self.work_ids) != 2:
                raise ValueError("work_ids 必须恰好包含两个作品编号")
            if self.keep_id is None:
                raise ValueError("使用 work_ids 时必须同时指定 keep_id（保留号）")
            if self.keep_id not in self.work_ids:
                raise ValueError("keep_id 必须是 work_ids 所给两个编号之一")
            self.drop_id = next(w for w in self.work_ids if w != self.keep_id)
        elif self.keep_id is None or self.drop_id is None:
            raise ValueError("请提供 keep_id 与 drop_id，或提供 work_ids 与 keep_id")
        if self.keep_id == self.drop_id:
            raise ValueError("保留号 keep_id 与撤下号 drop_id 不能是同一编号")
        return self


class ConflictDecisionIn(BaseModel):
    """复核员对一笔冲突的选择：沿用保留号原分（keep）或撤下号原分（drop）。"""

    judge_id: Annotated[int, Field(strict=True)]
    choice: Literal["keep", "drop"]


class MergeConfirmIn(BaseModel):
    """确认合并：对当前冲突逐评委给出选择。

    ``fingerprint`` 为复核员所依据的冲突预览指纹（预览响应或上一次 409
    返回的 ``fingerprint``）；缺省时使用服务端会话创建时的快照指纹。
    确认时服务端会重算当前冲突并比对，名单或原分有变即 409 退回。
    """

    decisions: List[ConflictDecisionIn] = []
    fingerprint: str | None = None
