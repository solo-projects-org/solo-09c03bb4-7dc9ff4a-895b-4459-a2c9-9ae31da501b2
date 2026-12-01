"""展评作品对比报分系统 API。

- 评委报送 / 整份换报获派作品的 0~100 整数分，允许缺项；
- 换报与受影响作品对的汇总重算在同一事务中提交，失败则整体回滚；
- 查询只读预先算好的汇总表，不重算。
"""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request

from . import db as dbmod
from .merge import (
    VALID_CHOICES,
    conflict_public,
    conflicts_fingerprint,
)
from .schemas import MergeConfirmIn, MergeCreateIn, SubmissionIn
from .summary import flip_payload


def create_app(db_path: str | None = None) -> FastAPI:
    db_path = db_path or os.environ.get("DB_PATH", "exhibition.db")
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        conn = dbmod.connect(db_path)
        try:
            dbmod.init_db(conn)
        finally:
            conn.close()
        yield

    app = FastAPI(title="展评作品对比报分系统", version="1.0.0", lifespan=lifespan)
    app.state.db_path = db_path

    def get_conn(request: Request):
        conn = dbmod.connect(request.app.state.db_path)
        try:
            yield conn
        finally:
            conn.close()

    @app.get("/")
    def index():
        return {"service": "展评作品对比报分系统", "docs": "/docs", "health": "/health"}

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/works")
    def list_works(conn=Depends(get_conn)):
        rows = conn.execute("SELECT id, name FROM works ORDER BY id").fetchall()
        return {"works": [dict(r) for r in rows]}

    @app.get("/judges")
    def list_judges(conn=Depends(get_conn)):
        rows = conn.execute("SELECT id, name FROM judges ORDER BY id").fetchall()
        judges = []
        for r in rows:
            works = [x["work_id"] for x in conn.execute(
                "SELECT work_id FROM assignments WHERE judge_id=? ORDER BY work_id",
                (r["id"],))]
            judges.append({"id": r["id"], "name": r["name"], "assigned_works": works})
        return {"judges": judges}

    @app.get("/judges/{judge_id}/scores")
    def judge_scores(judge_id: int, conn=Depends(get_conn)):
        judge = conn.execute(
            "SELECT id, name FROM judges WHERE id=?", (judge_id,)).fetchone()
        if judge is None:
            raise HTTPException(404, f"评委 {judge_id} 不存在")
        rows = conn.execute(
            """
            SELECT a.work_id, s.score
              FROM assignments a
              LEFT JOIN scores s ON s.judge_id = a.judge_id AND s.work_id = a.work_id
             WHERE a.judge_id = ?
             ORDER BY a.work_id
            """,
            (judge_id,),
        ).fetchall()
        return {
            "judge_id": judge_id,
            "scores": [{"work_id": r["work_id"], "score": r["score"]} for r in rows],
        }

    @app.put("/judges/{judge_id}/scores")
    def replace_scores(judge_id: int, body: SubmissionIn, conn=Depends(get_conn)):
        """整份换报：覆盖该评委全部旧报送；未列出的获派作品记为缺项。

        评分写入与受影响作品对的汇总重算在同一事务中完成：
        一起生效；任一步失败则整体回滚，保留原评分与原汇总。
        """
        judge = conn.execute("SELECT id FROM judges WHERE id=?", (judge_id,)).fetchone()
        if judge is None:
            raise HTTPException(404, f"评委 {judge_id} 不存在")
        assigned = {r["work_id"] for r in conn.execute(
            "SELECT work_id FROM assignments WHERE judge_id=?", (judge_id,))}
        seen = set()
        for item in body.scores:
            if item.work_id in seen:
                raise HTTPException(422, f"作品 {item.work_id} 在报送中重复")
            seen.add(item.work_id)
            retired = dbmod.get_retired_work(conn, item.work_id)
            if retired is not None:
                # 整份报分只要带了已撤下的旧号就整份退回，并告知保留号。
                retained_id = retired["retained_work_id"]
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "work_retired",
                        "message": (
                            f"作品编号 {item.work_id} 是已撤下的重复登记号，"
                            f"已并入保留号 {retained_id}；"
                            f"请对保留号 {retained_id} 报送评分，"
                            "本整份报送已退回"
                        ),
                        "merged_work_id": item.work_id,
                        "retained_work_id": retained_id,
                        "merge_id": retired["merge_id"],
                    },
                )
            if item.work_id not in assigned:
                raise HTTPException(422, f"作品 {item.work_id} 未分派给评委 {judge_id}，不能报送")
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM scores WHERE judge_id=?", (judge_id,))
            conn.executemany(
                "INSERT INTO scores (judge_id, work_id, score) VALUES (?, ?, ?)",
                [(judge_id, it.work_id, it.score) for it in body.scores],
            )
            pairs = dbmod.recompute_pairs_for_judge(conn, judge_id)
            conn.execute("COMMIT")
        except HTTPException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        except Exception as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise HTTPException(500, "换报失败，已保留原评分与汇总") from exc
        return {
            "judge_id": judge_id,
            "reported": len(body.scores),
            "missing": sorted(assigned - seen),
            "recomputed_pairs": [list(p) for p in pairs],
        }

    @app.get("/pairs")
    def list_pairs(decided: bool | None = None, status: str | None = None,
                   conn=Depends(get_conn)):
        """全部作品对的汇总清单；decided=true 的即为可停催分的作品对。"""
        rows = conn.execute(
            "SELECT payload FROM pair_summaries ORDER BY work_a, work_b").fetchall()
        items = []
        for r in rows:
            p = json.loads(r["payload"])
            item = {
                "work_a": p["work_a"],
                "work_b": p["work_b"],
                "status": p["status"],
                "common_judges": p["common_judges"],
                "decided": p["decided"],
                "certain_outcome": p["certain_outcome"],
            }
            if decided is not None and item["decided"] != decided:
                continue
            if status is not None and item["status"] != status:
                continue
            items.append(item)
        return {"pairs": items}

    @app.get("/pairs/{work_a}/{work_b}")
    def pair_summary(work_a: int, work_b: int, conn=Depends(get_conn)):
        """两件作品的对比汇总：各自领先 / 平票的所有可能票型。"""
        if work_a == work_b:
            raise HTTPException(400, "同一作品无法与自己比较")
        for w in (work_a, work_b):
            if conn.execute("SELECT 1 FROM works WHERE id=?", (w,)).fetchone() is None:
                raise HTTPException(404, f"作品 {w} 不存在")
        a, b = sorted((work_a, work_b))
        row = conn.execute(
            "SELECT payload FROM pair_summaries WHERE work_a=? AND work_b=?",
            (a, b)).fetchone()
        if row is None:  # 正常不会发生：初始化已为全部作品对建档
            raise HTTPException(404, "该作品对暂无汇总")
        payload = json.loads(row["payload"])
        if (work_a, work_b) != (a, b):
            payload = flip_payload(payload)
        return payload

    # ---------- 重复编号合并（复核员） ----------

    def _merge_preview_body(session_id: int, keep, drop,
                            plan: dict, fingerprint: str) -> dict:
        """组装合并预览/查询响应；conflicts 为对外的「评委 + 两笔原分」结构。"""
        return {
            "merge_id": session_id,
            "status": "pending",
            "keep_id": keep["id"],
            "drop_id": drop["id"],
            "keep_name": keep["name"],
            "drop_name": drop["name"],
            "fingerprint": fingerprint,
            "union_judge_ids": plan["union_judge_ids"],
            "conflicts": [
                conflict_public(c, keep["id"], drop["id"]) for c in plan["conflicts"]
            ],
            "auto_resolved": [
                {
                    "judge_id": a["judge_id"],
                    "judge_name": a["judge_name"],
                    "score": a["score"],
                    "source": a["source"],  # only_keep / only_drop / equal
                    "keep_score": a["keep_score"],
                    "drop_score": a["drop_score"],
                }
                for a in plan["auto"]
            ],
            "no_score_judges": [
                {"judge_id": m["judge_id"], "judge_name": m["judge_name"]}
                for m in plan["missing"]
            ],
            "message": (
                f"有 {len(plan['conflicts'])} 笔两边分数不同的冲突，"
                "请逐评委选择保留哪一笔；其余评分将按规则直接归并"
                if plan["conflicts"]
                else "没有冲突：只报一边或两边同分的评分将直接归并，可直接确认"
            ),
        }

    @app.post("/merges", status_code=201)
    def create_merge(body: MergeCreateIn, conn=Depends(get_conn)):
        """发起合并预览：校验两个编号均未参与过合并，列出自动归并项与冲突。

        预览会创建一条 pending 合并会话并保存冲突快照；等待确认期间评委
        仍可正常换报，确认时做漂移检测。
        """
        keep_id, drop_id = body.keep_id, body.drop_id
        keep = dbmod.get_work(conn, keep_id)
        drop = dbmod.get_work(conn, drop_id)
        if keep is None or drop is None:
            missing_id = keep_id if keep is None else drop_id
            retired = dbmod.get_retired_work(conn, missing_id)
            if retired is not None:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "work_already_merged",
                        "message": (
                            f"编号 {missing_id} 已作为撤下号并入保留号 "
                            f"{retired['retained_work_id']}，不能再次参与合并"
                        ),
                        "merged_work_id": missing_id,
                        "retained_work_id": retired["retained_work_id"],
                    },
                )
            raise HTTPException(404, f"作品 {missing_id} 不存在")
        prior = dbmod.confirmed_merge_involving(conn, [keep_id, drop_id])
        if prior is not None:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "work_already_merged",
                    "message": (
                        f"编号 {keep_id}/{drop_id} 中已有编号参与过合并 "
                        f"（合并会话 {prior['id']}：保留 {prior['keep_work_id']}、"
                        f"撤下 {prior['drop_work_id']}）；两个编号都必须未参与过合并"
                    ),
                    "merge_id": prior["id"],
                    "keep_work_id": prior["keep_work_id"],
                    "drop_work_id": prior["drop_work_id"],
                },
            )
        plan = dbmod.merge_plan(conn, keep_id, drop_id)
        fingerprint = conflicts_fingerprint(plan["conflicts"])
        try:
            conn.execute("BEGIN IMMEDIATE")
            merge_id = dbmod.create_merge_session(
                conn, keep_id, drop_id, plan["conflicts"], fingerprint)
            conn.execute("COMMIT")
        except Exception as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise HTTPException(500, "创建合并预览失败") from exc
        resp = _merge_preview_body(merge_id, keep, drop, plan, fingerprint)
        resp["hint"] = (
            "确认接口 POST /merges/{id}/confirm，body 为 "
            '{"fingerprint": "<本响应 fingerprint>", "decisions": '
            '[{"judge_id": 1, "choice": "keep|drop"}]}'
        )
        return resp

    @app.get("/merges/{merge_id}")
    def get_merge(merge_id: int, conn=Depends(get_conn)):
        """查看合并会话；同时返回按当前数据重算的冲突与指纹，供漂移后刷新。"""
        session = dbmod.get_merge_session(conn, merge_id)
        if session is None:
            raise HTTPException(404, f"合并会话 {merge_id} 不存在")
        keep = dbmod.get_work(conn, session["keep_work_id"])
        drop = dbmod.get_work(conn, session["drop_work_id"])
        plan = dbmod.merge_plan(
            conn, session["keep_work_id"], session["drop_work_id"])
        current_fp = conflicts_fingerprint(plan["conflicts"])
        payload = {
            "merge_id": merge_id,
            "status": session["status"],
            "keep_id": session["keep_work_id"],
            "drop_id": session["drop_work_id"],
            "keep_name": keep["name"] if keep else None,
            "drop_name": drop["name"] if drop else None,
            "fingerprint": session["fingerprint"],
            "snapshot_conflicts": json.loads(session["snapshot"]),
            "current_fingerprint": current_fp,
            "drifted": current_fp != session["fingerprint"],
            "current_conflicts": [
                conflict_public(c, session["keep_work_id"], session["drop_work_id"])
                for c in plan["conflicts"]
            ],
            "decisions": json.loads(session["decisions"]) if session["decisions"] else None,
            "result": json.loads(session["result"]) if session["result"] else None,
            "created_at": session["created_at"],
            "updated_at": session["updated_at"],
            "confirmed_at": session["confirmed_at"],
        }
        return payload

    @app.post("/merges/{merge_id}/confirm")
    def confirm_merge(merge_id: int, body: MergeConfirmIn, conn=Depends(get_conn)):
        """确认合并。

        先在写事务内重算当前冲突并与复核员依据的指纹比对：冲突名单或其中
        原分有变 → 409 退回并返回 ``current_conflicts``；一致则校验选择覆盖
        全部冲突，并在同一事务内完成分派并集、评分归并、名单移除与全部受影响
        汇总重算——一起生效，失败整体回滚、保留已提交数据。
        """
        try:
            conn.execute("BEGIN IMMEDIATE")
            session = dbmod.get_merge_session(conn, merge_id)
            if session is None:
                raise HTTPException(404, f"合并会话 {merge_id} 不存在")
            if session["status"] != "pending":
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "merge_not_pending",
                        "message": f"合并会话 {merge_id} 状态为 {session['status']}，不能确认",
                        "status": session["status"],
                    },
                )
            keep_id, drop_id = session["keep_work_id"], session["drop_work_id"]
            if dbmod.get_work(conn, keep_id) is None or dbmod.get_work(conn, drop_id) is None:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "merge_targets_gone",
                        "message": "待合并的编号已不存在（可能已被另一个合并会话处理），本次确认退回",
                        "keep_id": keep_id,
                        "drop_id": drop_id,
                    },
                )
            prior = dbmod.confirmed_merge_involving(
                conn, [keep_id, drop_id], exclude_merge_id=merge_id)
            if prior is not None:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "work_already_merged",
                        "message": "两个编号中已有编号被其他合并会话确认合并，本次确认退回",
                        "merge_id": prior["id"],
                    },
                )

            plan = dbmod.merge_plan(conn, keep_id, drop_id)
            current_conflicts = plan["conflicts"]
            current_fp = conflicts_fingerprint(current_conflicts)
            base_fp = body.fingerprint or session["fingerprint"]
            if current_fp != base_fp:
                # 冲突名单或其中的原分在等待期间发生了变化：退回并返回当前冲突。
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "conflicts_changed",
                        "message": (
                            "确认时冲突名单或冲突原分已变化，本次确认未生效；"
                            "请核对 current_conflicts 后用新的 fingerprint 重新选择并确认"
                        ),
                        "merge_id": merge_id,
                        "base_fingerprint": base_fp,
                        "fingerprint": current_fp,
                        "current_conflicts": [
                            conflict_public(c, keep_id, drop_id)
                            for c in current_conflicts
                        ],
                    },
                )

            decisions: dict[int, str] = {}
            for d in body.decisions:
                if d.judge_id in decisions:
                    raise HTTPException(
                        422, f"评委 {d.judge_id} 的冲突选择重复提交")
                if d.choice not in VALID_CHOICES:  # pydantic Literal 已拦，双保险
                    raise HTTPException(422, f"非法选择 {d.choice!r}")
                decisions[d.judge_id] = d.choice
            current_ids = {c["judge_id"] for c in current_conflicts}
            given_ids = set(decisions)
            if given_ids != current_ids:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": "decisions_mismatch",
                        "message": "decisions 必须恰好覆盖当前冲突中的每位评委",
                        "missing_judge_ids": sorted(current_ids - given_ids),
                        "unexpected_judge_ids": sorted(given_ids - current_ids),
                        "current_conflicts": [
                            conflict_public(c, keep_id, drop_id)
                            for c in current_conflicts
                        ],
                    },
                )

            result = dbmod.apply_merge(conn, session, decisions)
            conn.execute("COMMIT")
        except HTTPException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        except Exception as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise HTTPException(
                500, "合并失败，已保留合并前的名单、分派、评分与汇总"
            ) from exc
        return {"merge_id": merge_id, "status": "confirmed", **result}

    @app.post("/merges/{merge_id}/cancel")
    def cancel_merge(merge_id: int, conn=Depends(get_conn)):
        """放弃一个待确认的合并预览（不改动任何名单/评分/汇总）。"""
        session = dbmod.get_merge_session(conn, merge_id)
        if session is None:
            raise HTTPException(404, f"合并会话 {merge_id} 不存在")
        if session["status"] != "pending":
            raise HTTPException(
                status_code=409,
                detail={"error": "merge_not_pending",
                        "message": f"合并会话 {merge_id} 状态为 {session['status']}，无需取消"},
            )
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE merge_sessions SET status='cancelled', updated_at=? WHERE id=?",
                (dbmod.utcnow(), merge_id),
            )
            conn.execute("COMMIT")
        except Exception as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise HTTPException(500, "取消合并预览失败") from exc
        return {"merge_id": merge_id, "status": "cancelled"}

    return app


app = create_app()
