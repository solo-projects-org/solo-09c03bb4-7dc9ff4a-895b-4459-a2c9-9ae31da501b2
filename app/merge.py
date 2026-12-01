"""重复作品编号合并的规划与冲突检测（纯逻辑，不访问数据库）。

场景：同一件作品被登记了两个编号——复核员指定 ``keep_id``（保留号）与
``drop_id``（撤下号）。合并后评委分派取两个编号的并集，评分按下列口径归并：

- 评委只在一边报过分（另一边为缺项）→ 直接沿用该笔分；
- 两边都报了且分数相同 → 直接沿用该分；
- 两边都报了且分数不同 → 记为冲突，列出评委与两笔原分，由复核员选择保留哪一笔。

确认时服务端会用当前数据库状态重算冲突名单并与预览快照的指纹比对：
冲突名单或任一冲突原分发生变化即拒绝确认并返回当前冲突（乐观并发）。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

CHOICE_KEEP = "keep"  # 保留保留号（keep_id）名下的那笔原分
CHOICE_DROP = "drop"  # 保留撤下号（drop_id）名下的那笔原分，带到保留号
VALID_CHOICES = (CHOICE_KEEP, CHOICE_DROP)

# 规划结果中每个评委条目的 kind
KIND_CONFLICT = "conflict"
KIND_AUTO = "auto"
KIND_MISSING = "missing"


def canonical_conflicts(conflicts: Iterable[dict[str, Any]]) -> list[dict[str, int]]:
    """把冲突名单规范化为只含判定漂移所需字段的形式，并按评委排序。

    漂移判定只关心「哪些评委冲突」以及「两笔原分各是多少」；评委姓名等
    展示字段不参与指纹。
    """
    canon = [
        {
            "judge_id": int(c["judge_id"]),
            "keep_score": c["keep_score"],
            "drop_score": c["drop_score"],
        }
        for c in conflicts
    ]
    canon.sort(key=lambda c: c["judge_id"])
    return canon


def conflicts_fingerprint(conflicts: Iterable[dict[str, Any]]) -> str:
    """冲突名单（含原分）的稳定指纹；名单或原分一变指纹即变。"""
    canon = canonical_conflicts(conflicts)
    blob = json.dumps(canon, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def build_merge_plan(judge_rows: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """把两位编号分派并集上的评委行归并为自动沿用 / 冲突 / 无分三组。

    每行字段：``judge_id, judge_name, assigned_keep, assigned_drop,
    keep_score, drop_score``（分数为 None 表示缺报）。
    """
    auto: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    union_judge_ids: list[int] = []

    for row in judge_rows:
        judge_id = int(row["judge_id"])
        union_judge_ids.append(judge_id)
        base = {
            "judge_id": judge_id,
            "judge_name": row.get("judge_name"),
            "assigned_keep": bool(row["assigned_keep"]),
            "assigned_drop": bool(row["assigned_drop"]),
            "keep_score": row["keep_score"],
            "drop_score": row["drop_score"],
        }
        ks, ds = base["keep_score"], base["drop_score"]
        if ks is not None and ds is not None and ks != ds:
            conflicts.append({**base, "kind": KIND_CONFLICT})
        elif ks is not None:
            source = "equal" if ds == ks else "only_keep"
            auto.append({**base, "kind": KIND_AUTO, "score": ks, "source": source})
        elif ds is not None:
            auto.append({**base, "kind": KIND_AUTO, "score": ds, "source": "only_drop"})
        else:
            missing.append({**base, "kind": KIND_MISSING, "score": None, "source": None})

    conflicts.sort(key=lambda c: c["judge_id"])
    auto.sort(key=lambda c: c["judge_id"])
    missing.sort(key=lambda c: c["judge_id"])
    return {
        "union_judge_ids": sorted(union_judge_ids),
        "auto": auto,
        "conflicts": conflicts,
        "missing": missing,
    }


def conflict_public(c: dict[str, Any], keep_id: int, drop_id: int) -> dict[str, Any]:
    """冲突条目的对外 JSON：评委 + 两个编号下的两笔原分。"""
    return {
        "judge_id": c["judge_id"],
        "judge_name": c.get("judge_name"),
        "choice_required": True,
        "keep": {"work_id": keep_id, "score": c["keep_score"]},
        "drop": {"work_id": drop_id, "score": c["drop_score"]},
    }


def chosen_conflict_score(conflict: dict[str, Any], choice: str) -> int:
    """按复核员选择取出冲突中要沿用的那一笔原分。"""
    if choice == CHOICE_KEEP:
        return int(conflict["keep_score"])
    if choice == CHOICE_DROP:
        return int(conflict["drop_score"])
    raise ValueError(f"非法的冲突选择: {choice!r}")
