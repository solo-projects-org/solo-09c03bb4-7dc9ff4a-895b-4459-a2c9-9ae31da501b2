"""SQLite 存储：同场固定的作品名单、评委分派、评分与成对汇总。

重复作品编号合并相关的表：
- ``merge_sessions``：一次合并预览/确认流程（pending → confirmed/cancelled），
  保存预览时的冲突名单快照与指纹；
- ``retired_works``：已撤下旧编号 → 保留号的墓碑映射。撤下的 ``works`` 行
  会被删除（名单与作品对查询自然不再出现），但映射保留，用于把仍带旧号的
  整份报分退回并告知保留号。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from itertools import combinations
from typing import Mapping

from .merge import build_merge_plan, chosen_conflict_score, canonical_conflicts
from .summary import build_payload

SCHEMA = """
CREATE TABLE IF NOT EXISTS works (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS judges (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS assignments (
    judge_id INTEGER NOT NULL REFERENCES judges (id),
    work_id  INTEGER NOT NULL REFERENCES works (id),
    PRIMARY KEY (judge_id, work_id)
);
CREATE TABLE IF NOT EXISTS scores (
    judge_id INTEGER NOT NULL REFERENCES judges (id),
    work_id  INTEGER NOT NULL REFERENCES works (id),
    score    INTEGER NOT NULL CHECK (score BETWEEN 0 AND 100),
    PRIMARY KEY (judge_id, work_id)
);
CREATE TABLE IF NOT EXISTS pair_summaries (
    work_a     INTEGER NOT NULL REFERENCES works (id),
    work_b     INTEGER NOT NULL REFERENCES works (id),
    payload    TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (work_a, work_b)
);
CREATE TABLE IF NOT EXISTS merge_sessions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    keep_work_id      INTEGER NOT NULL,
    drop_work_id      INTEGER NOT NULL,
    status            TEXT NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'confirmed', 'cancelled')),
    fingerprint       TEXT NOT NULL,
    snapshot          TEXT NOT NULL,
    decisions         TEXT,
    result            TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    confirmed_at      TEXT
);
CREATE TABLE IF NOT EXISTS retired_works (
    work_id             INTEGER PRIMARY KEY,
    retained_work_id    INTEGER NOT NULL,
    merge_id            INTEGER NOT NULL,
    retired_at          TEXT NOT NULL
);
"""

# 同一场展览固定的作品名单与评委分派（种子数据，系统不提供修改接口；
# 唯一的名单变更来自复核员确认的重复编号合并）。
SEED_WORKS = [
    (1, "青瓷"), (2, "山水"), (3, "剪纸"),
    (4, "皮影"), (5, "漆器"), (6, "刺绣"),
]
SEED_JUDGES = [
    (1, "评委甲"), (2, "评委乙"), (3, "评委丙"), (4, "评委丁"),
]
SEED_ASSIGNMENTS = [
    (1, 1), (1, 2), (1, 3),
    (2, 1), (2, 2), (2, 4),
    (3, 3), (3, 4), (3, 5),
    (4, 4), (4, 5), (4, 6),
]


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(db_path: str) -> sqlite3.Connection:
    # timeout：连接级忙等上限，写者串行等待而不是立刻报 database is locked。
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    # WAL：写事务未提交时，读连接仍能看到旧快照（重算期间可查旧结果）。
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    if conn.execute("SELECT COUNT(*) AS c FROM works").fetchone()["c"] == 0:
        conn.executemany("INSERT INTO works (id, name) VALUES (?, ?)", SEED_WORKS)
        conn.executemany("INSERT INTO judges (id, name) VALUES (?, ?)", SEED_JUDGES)
        conn.executemany(
            "INSERT INTO assignments (judge_id, work_id) VALUES (?, ?)", SEED_ASSIGNMENTS)
    work_ids = [r["id"] for r in conn.execute("SELECT id FROM works ORDER BY id")]
    for a, b in combinations(work_ids, 2):
        exists = conn.execute(
            "SELECT 1 FROM pair_summaries WHERE work_a=? AND work_b=?", (a, b)).fetchone()
        if exists is None:
            _upsert_pair_summary(conn, a, b)


def _common_judge_rows(conn, work_a, work_b):
    return conn.execute(
        """
        SELECT j.id AS judge_id, sa.score AS score_a, sb.score AS score_b
          FROM judges j
          JOIN assignments aa ON aa.judge_id = j.id AND aa.work_id = ?
          JOIN assignments ab ON ab.judge_id = j.id AND ab.work_id = ?
          LEFT JOIN scores sa ON sa.judge_id = j.id AND sa.work_id = ?
          LEFT JOIN scores sb ON sb.judge_id = j.id AND sb.work_id = ?
         ORDER BY j.id
        """,
        (work_a, work_b, work_a, work_b),
    ).fetchall()


def _upsert_pair_summary(conn, work_a, work_b) -> None:
    rows = _common_judge_rows(conn, work_a, work_b)
    judge_rows = [(r["judge_id"], r["score_a"], r["score_b"]) for r in rows]
    payload = build_payload(work_a, work_b, judge_rows)
    now = utcnow()
    conn.execute(
        """
        INSERT INTO pair_summaries (work_a, work_b, payload, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (work_a, work_b) DO UPDATE SET
            payload = excluded.payload,
            updated_at = excluded.updated_at
        """,
        (work_a, work_b, json.dumps(payload, ensure_ascii=False), now),
    )


def recompute_pairs_for_judge(conn, judge_id: int):
    """重算所有以该评委为共同评委的作品对，返回作品对列表。

    调用方须已持有写事务：本函数与评分写入在同一事务中提交或回滚，
    保证换报和新汇总一起生效，失败时一起回滚。
    """
    work_ids = [r["work_id"] for r in conn.execute(
        "SELECT work_id FROM assignments WHERE judge_id=? ORDER BY work_id", (judge_id,))]
    pairs = list(combinations(work_ids, 2))
    for a, b in pairs:
        _upsert_pair_summary(conn, a, b)
    return pairs


def recompute_pairs_for_work(conn, work_id: int):
    """重算所有涉及某作品编号的作品对，返回 ``[[a, b], ...]``（a<b）。

    合并后保留号的分派与评分都变了，而撤下号已从名单删除，因此只需
    以合并后的状态重算保留号与其余每件作品的配对汇总。调用方须持有写事务。
    """
    others = [r["id"] for r in conn.execute(
        "SELECT id FROM works WHERE id <> ? ORDER BY id", (work_id,))]
    pairs = []
    for other in others:
        a, b = sorted((work_id, other))
        _upsert_pair_summary(conn, a, b)
        pairs.append([a, b])
    return pairs


# ---------- 重复编号合并 ----------

def get_work(conn, work_id: int):
    return conn.execute("SELECT id, name FROM works WHERE id=?", (work_id,)).fetchone()


def get_retired_work(conn, work_id: int):
    """返回旧编号的撤下映射；未撤下返回 None。"""
    return conn.execute(
        "SELECT work_id, retained_work_id, merge_id, retired_at "
        "FROM retired_works WHERE work_id=?",
        (work_id,),
    ).fetchone()


def confirmed_merge_involving(conn, work_ids, exclude_merge_id: int | None = None):
    """若任一编号已出现在某个已确认合并中（保留号或撤下号），返回该会话行。

    规则要求两个编号都「未参与过合并」；已撤下的编号其 works 行已删除，
    通常先在存在性检查处 404/409，这里主要拦住仍在名单里的旧保留号被二次合并。
    """
    ids = [int(w) for w in work_ids]
    if not ids:
        return None
    placeholders = ",".join("?" for _ in ids)
    sql = (
        "SELECT * FROM merge_sessions WHERE status='confirmed' "
        f"AND (keep_work_id IN ({placeholders}) OR drop_work_id IN ({placeholders}))"
    )
    params = list(ids) + list(ids)
    if exclude_merge_id is not None:
        sql += " AND id <> ?"
        params.append(exclude_merge_id)
    sql += " ORDER BY id LIMIT 1"
    return conn.execute(sql, params).fetchone()


def fetch_merge_judge_rows(conn, keep_id: int, drop_id: int):
    """两个编号分派并集上的全部评委，及其在两个编号下的当前分数。

    只在任一侧有分派的评委才进入并集；分数 LEFT JOIN，缺报为 None。
    """
    return conn.execute(
        """
        SELECT j.id AS judge_id,
               j.name AS judge_name,
               CASE WHEN ak.judge_id IS NOT NULL THEN 1 ELSE 0 END AS assigned_keep,
               CASE WHEN ad.judge_id IS NOT NULL THEN 1 ELSE 0 END AS assigned_drop,
               sk.score AS keep_score,
               sd.score AS drop_score
          FROM judges j
          JOIN (
                SELECT judge_id FROM assignments WHERE work_id = ?
                UNION
                SELECT judge_id FROM assignments WHERE work_id = ?
              ) u ON u.judge_id = j.id
          LEFT JOIN assignments ak ON ak.judge_id = j.id AND ak.work_id = ?
          LEFT JOIN assignments ad ON ad.judge_id = j.id AND ad.work_id = ?
          LEFT JOIN scores sk ON sk.judge_id = j.id AND sk.work_id = ?
          LEFT JOIN scores sd ON sd.judge_id = j.id AND sd.work_id = ?
         ORDER BY j.id
        """,
        (keep_id, drop_id, keep_id, drop_id, keep_id, drop_id),
    ).fetchall()


def merge_plan(conn, keep_id: int, drop_id: int) -> dict:
    """读取当前状态并生成合并规划（auto/conflicts/missing + 并集评委）。"""
    rows = [dict(r) for r in fetch_merge_judge_rows(conn, keep_id, drop_id)]
    return build_merge_plan(rows)


def create_merge_session(conn, keep_id: int, drop_id: int, conflicts: list[dict],
                         fingerprint: str) -> int:
    now = utcnow()
    cur = conn.execute(
        """
        INSERT INTO merge_sessions
            (keep_work_id, drop_work_id, status, fingerprint, snapshot,
             created_at, updated_at)
        VALUES (?, ?, 'pending', ?, ?, ?, ?)
        """,
        (keep_id, drop_id, fingerprint,
         json.dumps(canonical_conflicts(conflicts), ensure_ascii=False), now, now),
    )
    return int(cur.lastrowid)


def get_merge_session(conn, merge_id: int):
    return conn.execute(
        "SELECT * FROM merge_sessions WHERE id=?", (merge_id,)).fetchone()


def apply_merge(conn, session: Mapping, decisions_by_judge: dict[int, str]) -> dict:
    """在调用方已持有的写事务内执行合并，全部改动同生共死。

    步骤：分派并集落到保留号 → 按最新评分与复核选择归并评分到保留号 →
    删除撤下号的评分/分派/汇总行与名单行 → 写墓碑映射与会话结果 →
    按合并后的分派和分数重算保留号相关作品对。

    返回可直接放进 HTTP 响应的结果摘要。
    """
    merge_id = int(session["id"])
    keep_id = int(session["keep_work_id"])
    drop_id = int(session["drop_work_id"])
    now = utcnow()

    # 以事务内最新状态重新规划（确认时的漂移检查已保证冲突名单/原分未变）。
    plan = merge_plan(conn, keep_id, drop_id)

    carried: list[tuple[int, int, str]] = []
    resolved: list[dict] = []
    for item in plan["auto"]:
        carried.append((int(item["judge_id"]), int(item["score"]), item["source"]))
    for conflict in plan["conflicts"]:
        judge_id = int(conflict["judge_id"])
        choice = decisions_by_judge[judge_id]  # 入口已校验覆盖全部冲突
        score = chosen_conflict_score(conflict, choice)
        carried.append((judge_id, score, f"decision_{choice}"))
        resolved.append({
            "judge_id": judge_id,
            "judge_name": conflict.get("judge_name"),
            "choice": choice,
            "keep_score": conflict["keep_score"],
            "drop_score": conflict["drop_score"],
            "carried_score": score,
        })

    # 受影响的旧作品对（撤下号参与的全部汇总），先记录再删除。
    removed_pairs = [
        sorted((int(r["work_a"]), int(r["work_b"])))
        for r in conn.execute(
            "SELECT work_a, work_b FROM pair_summaries "
            "WHERE work_a=? OR work_b=? ORDER BY work_a, work_b",
            (drop_id, drop_id),
        ).fetchall()
    ]

    # 1) 评委分派取并集，统一落到保留号（已有主键行忽略）。
    conn.execute(
        """
        INSERT OR IGNORE INTO assignments (judge_id, work_id)
        SELECT judge_id, ? FROM assignments WHERE work_id = ?
        UNION
        SELECT judge_id, ? FROM assignments WHERE work_id = ?
        """,
        (keep_id, keep_id, keep_id, drop_id),
    )

    # 2) 评分归并到保留号：清空保留号旧分后写入归并结果
    #    （保留号原有每一笔分都已包含在规划中：自动沿用或冲突选择）。
    conn.execute("DELETE FROM scores WHERE work_id=?", (keep_id,))
    conn.executemany(
        "INSERT INTO scores (judge_id, work_id, score) VALUES (?, ?, ?)",
        [(judge_id, keep_id, score) for judge_id, score, _source in carried],
    )

    # 3) 撤下号名下的评分与分派全部移除。
    conn.execute("DELETE FROM scores WHERE work_id=?", (drop_id,))
    conn.execute("DELETE FROM assignments WHERE work_id=?", (drop_id,))

    # 4) 撤下号的作品对汇总移除（作品对查询不再出现旧号）。
    conn.execute(
        "DELETE FROM pair_summaries WHERE work_a=? OR work_b=?",
        (drop_id, drop_id),
    )

    # 5) 撤下的编号从作品名单移除；墓碑映射保留旧号→保留号。
    conn.execute("DELETE FROM works WHERE id=?", (drop_id,))
    conn.execute(
        "INSERT INTO retired_works (work_id, retained_work_id, merge_id, retired_at) "
        "VALUES (?, ?, ?, ?)",
        (drop_id, keep_id, merge_id, now),
    )

    result = {
        "merge_id": merge_id,
        "keep_id": keep_id,
        "drop_id": drop_id,
        "merged_assignments": plan["union_judge_ids"],
        "carried_scores": [
            {"judge_id": j, "score": s, "source": src} for j, s, src in carried
        ],
        "resolved_conflicts": resolved,
        "no_score_judges": [j["judge_id"] for j in plan["missing"]],
        "recomputed_pairs": [],
        "removed_pairs": removed_pairs,
        "retired_work_id": drop_id,
    }

    # 6) 汇总按合并后的分派和分数重算：保留号与其余每件作品的配对。
    result["recomputed_pairs"] = recompute_pairs_for_work(conn, keep_id)

    # 7) 会话落定（与名单/分派/评分/汇总改动同一事务，一起提交或回滚）。
    conn.execute(
        """
        UPDATE merge_sessions
           SET status='confirmed', decisions=?, result=?, confirmed_at=?, updated_at=?
         WHERE id=?
        """,
        (json.dumps(decisions_by_judge, ensure_ascii=False),
         json.dumps(result, ensure_ascii=False), now, now, merge_id),
    )
    return result
