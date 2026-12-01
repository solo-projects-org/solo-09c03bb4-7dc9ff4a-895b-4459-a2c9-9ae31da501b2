"""重复编号合并 API 与合并规划的自测。

覆盖任务要求：
- 两个未参与过合并的编号、复核员指定保留号（两种请求写法）；
- 分派取并集；只报一边 / 两边同分直接沿用；两边不同列冲突并逐评委选择；
- 等待确认期间评委照常换报；确认时冲突名单或原分有变 → 409 并返回当前冲突；
- 确认有效时带入最新的非冲突评分；
- 名单、分派、评分、受影响作品对汇总同事务生效，失败回滚保留已提交数据；
- 撤下号从 /works 与 /pairs 查询移除；旧号整份报分 409 并告知保留号；
- 已参与过合并的编号不能再次合并。
"""
import pytest
from fastapi.testclient import TestClient

from app import db as dbmod
from app.main import create_app
from app.merge import conflicts_fingerprint


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def put(client, judge, scores):
    return client.put(f"/judges/{judge}/scores", json={"scores": scores})


def setup_pair_4_5(client):
    """构造 (保留 4 皮影, 撤下 5 漆器) 场景：

    - 评委乙（仅 4 在本对中）只报保留边 work4=87 → only_keep 自动沿用；
    - 评委丙两边都报且同分 90 → equal 自动沿用；
    - 评委丁两边分数不同 4=91 / 5=82 → 冲突，需选择。
    """
    assert put(client, 2, [{"work_id": 4, "score": 87}]).status_code == 200
    assert put(client, 3, [
        {"work_id": 3, "score": 88},
        {"work_id": 4, "score": 90},
        {"work_id": 5, "score": 90},
    ]).status_code == 200
    assert put(client, 4, [
        {"work_id": 4, "score": 91},
        {"work_id": 5, "score": 82},
        {"work_id": 6, "score": 86},
    ]).status_code == 200


def preview(client, keep=4, drop=5, body=None):
    return client.post("/merges", json=body or {"keep_id": keep, "drop_id": drop})


# ---------- 纯逻辑 ----------

def test_fingerprint_tracks_judges_and_scores_order_independent():
    c1 = [{"judge_id": 1, "keep_score": 90, "drop_score": 80}]
    c2 = [{"judge_id": 1, "keep_score": 90, "drop_score": 80}]
    c3 = [{"judge_id": 1, "keep_score": 91, "drop_score": 80}]
    c4 = [
        {"judge_id": 2, "keep_score": 70, "drop_score": 70},  # 同分不算冲突输入
        {"judge_id": 1, "keep_score": 90, "drop_score": 80},
    ]
    assert conflicts_fingerprint(c1) == conflicts_fingerprint(c2)
    assert conflicts_fingerprint(c1) != conflicts_fingerprint(c3)
    # 顺序无关；但多一个冲突评委指纹必变
    assert conflicts_fingerprint(c1) != conflicts_fingerprint(c4)


# ---------- 预览与分类 ----------

def test_preview_classifies_auto_and_conflicts(client):
    setup_pair_4_5(client)
    r = preview(client)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "pending"
    assert body["keep_id"] == 4 and body["drop_id"] == 5
    assert body["keep_name"] == "皮影" and body["drop_name"] == "漆器"
    assert body["union_judge_ids"] == [2, 3, 4]
    assert len(body["fingerprint"]) == 16

    conflicts = body["conflicts"]
    assert len(conflicts) == 1
    c = conflicts[0]
    assert c["judge_id"] == 4 and c["judge_name"] == "评委丁"
    assert c["keep"] == {"work_id": 4, "score": 91}
    assert c["drop"] == {"work_id": 5, "score": 82}
    assert c["choice_required"] is True

    auto = {a["judge_id"]: a for a in body["auto_resolved"]}
    assert set(auto) == {2, 3}
    assert auto[2]["score"] == 87 and auto[2]["source"] == "only_keep"
    assert auto[2]["keep_score"] == 87 and auto[2]["drop_score"] is None
    assert auto[3]["score"] == 90 and auto[3]["source"] == "equal"
    assert auto[3]["keep_score"] == 90 and auto[3]["drop_score"] == 90
    assert body["no_score_judges"] == []


def test_preview_accepts_work_ids_form(client):
    setup_pair_4_5(client)
    r = client.post("/merges", json={"work_ids": [5, 4], "keep_id": 4})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["keep_id"] == 4 and body["drop_id"] == 5
    assert len(body["conflicts"]) == 1


def test_preview_without_conflicts_is_confirmable_with_empty_decisions(client):
    # 评委丙两边同分；评委乙只报保留边 → 无冲突
    put(client, 2, [{"work_id": 4, "score": 87}])
    put(client, 3, [{"work_id": 4, "score": 90}, {"work_id": 5, "score": 90}])
    r = preview(client)
    assert r.status_code == 201
    body = r.json()
    assert body["conflicts"] == []
    assert body["fingerprint"] == conflicts_fingerprint([])
    mid = body["merge_id"]
    r = client.post(f"/merges/{mid}/confirm", json={"decisions": []})
    assert r.status_code == 200, r.text
    # 合并已生效：5 被撤下
    assert [w["id"] for w in client.get("/works").json()["works"]] == [1, 2, 3, 4, 6]


# ---------- 入参 / 资源校验 ----------

@pytest.mark.parametrize("payload", [
    {"keep_id": 1, "drop_id": 1},
    {"keep_id": 1},
    {"drop_id": 2},
    {"keep_id": "1", "drop_id": 2},
    {"keep_id": True, "drop_id": 2},
    {"work_ids": [1], "keep_id": 1},
    {"work_ids": [1, 2, 3], "keep_id": 1},
    {"work_ids": [1, 2], "keep_id": 3},
    {"work_ids": [1, 2]},
])
def test_preview_invalid_payload_422(client, payload):
    assert client.post("/merges", json=payload).status_code == 422


def test_preview_unknown_work_404(client):
    assert preview(client, keep=1, drop=99).status_code == 404
    assert preview(client, keep=99, drop=1).status_code == 404


def test_get_and_confirm_unknown_session_404(client):
    assert client.get("/merges/999").status_code == 404
    assert client.post("/merges/999/confirm", json={"decisions": []}).status_code == 404
    assert client.post("/merges/999/cancel").status_code == 404


# ---------- 等待确认期间换报 → 漂移退回 ----------

def test_conflict_original_score_changed_during_wait_is_rejected(client):
    setup_pair_4_5(client)
    body = preview(client).json()
    mid, fp = body["merge_id"], body["fingerprint"]

    # 等待期间评委丁照常整份换报：保留边原分 91 → 95（撤下边 82 不变）
    r = put(client, 4, [
        {"work_id": 4, "score": 95},
        {"work_id": 5, "score": 82},
        {"work_id": 6, "score": 86},
    ])
    assert r.status_code == 200

    r = client.post(f"/merges/{mid}/confirm",
                    json={"fingerprint": fp,
                          "decisions": [{"judge_id": 4, "choice": "keep"}]})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "conflicts_changed"
    assert detail["base_fingerprint"] == fp
    assert detail["fingerprint"] != fp
    cur = detail["current_conflicts"]
    assert len(cur) == 1
    assert cur[0]["judge_id"] == 4
    assert cur[0]["keep"] == {"work_id": 4, "score": 95}
    assert cur[0]["drop"] == {"work_id": 5, "score": 82}

    # 退回不得产生任何合并效果
    assert [w["id"] for w in client.get("/works").json()["works"]] == [1, 2, 3, 4, 5, 6]
    sess = client.get(f"/merges/{mid}").json()
    assert sess["status"] == "pending" and sess["drifted"] is True
    assert len(client.get("/pairs").json()["pairs"]) == 15
    scores4 = {s["work_id"]: s["score"]
               for s in client.get("/judges/4/scores").json()["scores"]}
    assert scores4 == {4: 95, 5: 82, 6: 86}


def test_new_conflict_appears_during_wait_then_reconfirm_with_current_fp(client):
    # 初始无冲突：丙在 4/5 两边同分 90
    put(client, 3, [{"work_id": 4, "score": 90}, {"work_id": 5, "score": 90}])
    body = preview(client).json()
    mid = body["merge_id"]
    assert body["conflicts"] == []

    # 等待期间丙换报，两边分数变成 90 vs 95 → 新冲突出现
    assert put(client, 3, [
        {"work_id": 3, "score": 88},
        {"work_id": 4, "score": 90},
        {"work_id": 5, "score": 95},
    ]).status_code == 200

    r = client.post(f"/merges/{mid}/confirm", json={"decisions": []})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "conflicts_changed"
    assert detail["current_conflicts"][0]["judge_id"] == 3
    assert detail["current_conflicts"][0]["keep"]["score"] == 90
    assert detail["current_conflicts"][0]["drop"]["score"] == 95

    # 按返回的当前指纹与当前冲突重新选择（保留撤下边 95），确认有效
    r = client.post(f"/merges/{mid}/confirm", json={
        "fingerprint": detail["fingerprint"],
        "decisions": [{"judge_id": 3, "choice": "drop"}],
    })
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "confirmed"
    carried = {c["judge_id"]: c for c in out["carried_scores"]}
    assert carried[3]["score"] == 95 and carried[3]["source"] == "decision_drop"
    # 撤下号已移除
    assert client.get("/pairs/4/5").status_code == 404


# ---------- 确认成功：完整归并 + 最新非冲突分 ----------

def test_successful_merge_applies_union_scores_and_recomputed_summaries(client):
    setup_pair_4_5(client)
    body = preview(client).json()
    mid, fp = body["merge_id"], body["fingerprint"]

    # 等待期间的两类换报：
    # 1) 丁的冲突原分改变 → 第一次确认必被退回；
    # 2) 乙的非冲突（only_keep）分数 87→88 → 确认有效时必须带入最新值。
    assert put(client, 4, [
        {"work_id": 4, "score": 95},
        {"work_id": 5, "score": 82},
        {"work_id": 6, "score": 86},
    ]).status_code == 200
    assert put(client, 2, [{"work_id": 4, "score": 88}]).status_code == 200

    r = client.post(f"/merges/{mid}/confirm",
                    json={"fingerprint": fp,
                          "decisions": [{"judge_id": 4, "choice": "keep"}]})
    assert r.status_code == 409
    cur_fp = r.json()["detail"]["fingerprint"]

    # 复核员面对当前冲突（4=95 保留边 / 5=82 撤下边）选择沿用撤下笔 82
    r = client.post(f"/merges/{mid}/confirm", json={
        "fingerprint": cur_fp,
        "decisions": [{"judge_id": 4, "choice": "drop"}],
    })
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["merge_id"] == mid and out["status"] == "confirmed"
    assert out["keep_id"] == 4 and out["drop_id"] == 5
    assert out["merged_assignments"] == [2, 3, 4]

    carried = {c["judge_id"]: c for c in out["carried_scores"]}
    # 乙：等待期间改后的最新非冲突分 88 被带入
    assert carried[2] == {"judge_id": 2, "score": 88, "source": "only_keep"}
    # 丙：两边同分 90 直接沿用
    assert carried[3] == {"judge_id": 3, "score": 90, "source": "equal"}
    # 丁：冲突按选择取撤下边原分 82（不是等待期间改成的保留边 95）
    assert carried[4]["score"] == 82 and carried[4]["source"] == "decision_drop"
    assert out["resolved_conflicts"] == [{
        "judge_id": 4,
        "judge_name": "评委丁",
        "choice": "drop",
        "keep_score": 95,
        "drop_score": 82,
        "carried_score": 82,
    }]
    assert out["no_score_judges"] == []
    assert out["removed_pairs"] == [
        [1, 5], [2, 5], [3, 5], [4, 5], [5, 6]]
    assert out["recomputed_pairs"] == [[1, 4], [2, 4], [3, 4], [4, 6]]

    # 名单：撤下号 5 消失
    works = client.get("/works").json()["works"]
    assert [w["id"] for w in works] == [1, 2, 3, 4, 6]
    assert all(w["id"] != 5 for w in works)

    # 分派取并集后的评委分派
    judges = {j["id"]: j for j in client.get("/judges").json()["judges"]}
    assert judges[2]["assigned_works"] == [1, 2, 4]
    assert judges[3]["assigned_works"] == [3, 4]      # 5 的分派随旧号移除
    assert judges[4]["assigned_works"] == [4, 6]      # 5 的分派随旧号移除

    # 归并后的评分落在保留号 4 上
    j4 = {s["work_id"]: s["score"]
          for s in client.get("/judges/4/scores").json()["scores"]}
    assert j4 == {4: 82, 6: 86}
    j3 = {s["work_id"]: s["score"]
          for s in client.get("/judges/3/scores").json()["scores"]}
    assert j3 == {3: 88, 4: 90}
    j2 = {s["work_id"]: s["score"]
          for s in client.get("/judges/2/scores").json()["scores"]}
    assert j2 == {1: None, 2: None, 4: 88}

    # 汇总按合并后的分派与分数重算：(3,4) 只有丙共同，3=88 < 4=90
    p34 = client.get("/pairs/3/4").json()
    assert p34["common_judges"] == 1
    assert p34["decided"] is True and p34["certain_outcome"] == "b_leads"
    assert p34["possible_outcomes"] == {
        "a_leads": [], "tie": [], "b_leads": [[0, 1]]}
    # (4,6) 只有丁共同，合并后的 4=82 < 6=86
    p46 = client.get("/pairs/4/6").json()
    assert p46["decided"] is True and p46["certain_outcome"] == "b_leads"
    assert p46["possible_outcomes"]["b_leads"] == [[0, 1]]
    # 撤下号的作品对查询 404；清单只剩 10 对且不含 5
    assert client.get("/pairs/4/5").status_code == 404
    pairs = client.get("/pairs").json()["pairs"]
    assert len(pairs) == 10
    assert all(5 not in (p["work_a"], p["work_b"]) for p in pairs)
    no_common = {(p["work_a"], p["work_b"])
                 for p in client.get("/pairs", params={"status": "no_common_judge"}).json()["pairs"]}
    assert no_common == {(1, 6), (2, 6), (3, 6)}
    decided = {(p["work_a"], p["work_b"])
               for p in client.get("/pairs", params={"decided": "true"}).json()["pairs"]}
    assert (3, 4) in decided and (4, 6) in decided

    # 会话记录为 confirmed 且带结果
    sess = client.get(f"/merges/{mid}").json()
    assert sess["status"] == "confirmed"
    assert sess["decisions"] == {"4": "drop"}
    assert sess["result"]["drop_id"] == 5


def test_old_number_submission_rejected_with_retained_id(client):
    setup_pair_4_5(client)
    body = preview(client).json()
    mid, fp = body["merge_id"], body["fingerprint"]
    r = client.post(f"/merges/{mid}/confirm", json={
        "fingerprint": fp,
        "decisions": [{"judge_id": 4, "choice": "keep"}],
    })
    assert r.status_code == 200, r.text

    # 整份报分只要带旧号 5 就整份退回，并告知保留号 4
    r = put(client, 3, [
        {"work_id": 3, "score": 80},
        {"work_id": 4, "score": 81},
        {"work_id": 5, "score": 70},
    ])
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "work_retired"
    assert detail["merged_work_id"] == 5
    assert detail["retained_work_id"] == 4
    assert "4" in detail["message"]
    # 整份未写入：丙的原分不变
    j3 = {s["work_id"]: s["score"]
          for s in client.get("/judges/3/scores").json()["scores"]}
    assert j3 == {3: 88, 4: 90}

    # 只带旧号同样退回
    r = put(client, 4, [{"work_id": 5, "score": 100}])
    assert r.status_code == 409
    assert r.json()["detail"]["retained_work_id"] == 4

    # 对保留号的正常换报不受影响，且汇总随之重算
    r = put(client, 3, [{"work_id": 3, "score": 95}, {"work_id": 4, "score": 60}])
    assert r.status_code == 200
    p34 = client.get("/pairs/3/4").json()
    assert p34["certain_outcome"] == "a_leads"  # 95 > 60


def test_merged_numbers_cannot_join_another_merge(client):
    setup_pair_4_5(client)
    body = preview(client).json()
    r = client.post(f"/merges/{body['merge_id']}/confirm", json={
        "fingerprint": body["fingerprint"],
        "decisions": [{"judge_id": 4, "choice": "keep"}],
    })
    assert r.status_code == 200, r.text

    # 保留号 4 已参与过合并：与 6 再合并被拒（两个方向都拒）
    r = client.post("/merges", json={"keep_id": 4, "drop_id": 6})
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "work_already_merged"
    r = client.post("/merges", json={"keep_id": 6, "drop_id": 4})
    assert r.status_code == 409

    # 撤下号 5 已不在名单，预览时给出墓碑映射而非普通 404
    r = client.post("/merges", json={"keep_id": 5, "drop_id": 6})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "work_already_merged"
    assert detail["retained_work_id"] == 4


# ---------- 决策校验 ----------

def test_decisions_must_cover_every_conflict(client):
    # (1,2)：甲乙都同时分派两边且分数不同 → 两个冲突
    put(client, 1, [
        {"work_id": 1, "score": 92}, {"work_id": 2, "score": 85},
        {"work_id": 3, "score": 88}])
    put(client, 2, [
        {"work_id": 1, "score": 90}, {"work_id": 2, "score": 95},
        {"work_id": 4, "score": 88}])
    body = preview(client, keep=1, drop=2).json()
    assert {c["judge_id"] for c in body["conflicts"]} == {1, 2}
    mid, fp = body["merge_id"], body["fingerprint"]

    r = client.post(f"/merges/{mid}/confirm", json={
        "fingerprint": fp,
        "decisions": [{"judge_id": 1, "choice": "keep"}]})
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "decisions_mismatch"
    assert r.json()["detail"]["missing_judge_ids"] == [2]

    r = client.post(f"/merges/{mid}/confirm", json={
        "fingerprint": fp,
        "decisions": [
            {"judge_id": 1, "choice": "keep"},
            {"judge_id": 2, "choice": "drop"},
            {"judge_id": 99, "choice": "keep"},
        ]})
    assert r.status_code == 422
    assert r.json()["detail"]["unexpected_judge_ids"] == [99]

    r = client.post(f"/merges/{mid}/confirm", json={
        "fingerprint": fp,
        "decisions": [
            {"judge_id": 1, "choice": "keep"},
            {"judge_id": 1, "choice": "drop"},
            {"judge_id": 2, "choice": "drop"},
        ]})
    assert r.status_code == 422  # 重复评委选择

    r = client.post(f"/merges/{mid}/confirm", json={
        "fingerprint": fp,
        "decisions": [
            {"judge_id": 1, "choice": "maybe"},
            {"judge_id": 2, "choice": "drop"},
        ]})
    assert r.status_code == 422  # 非法 choice 由 pydantic 拦截

    # 全部修正后确认成功
    r = client.post(f"/merges/{mid}/confirm", json={
        "fingerprint": fp,
        "decisions": [
            {"judge_id": 1, "choice": "keep"},   # 沿用 1=92
            {"judge_id": 2, "choice": "drop"},   # 沿用旧号 2 的 95 到保留号 1
        ]})
    assert r.status_code == 200, r.text
    j1 = {s["work_id"]: s["score"]
          for s in client.get("/judges/1/scores").json()["scores"]}
    assert j1 == {1: 92, 3: 88}
    j2 = {s["work_id"]: s["score"]
          for s in client.get("/judges/2/scores").json()["scores"]}
    assert j2 == {1: 95, 4: 88}
    p13 = client.get("/pairs/1/3").json()
    assert p13["certain_outcome"] == "a_leads"  # 92 > 88
    p14 = client.get("/pairs/1/4").json()
    assert p14["certain_outcome"] == "a_leads"  # 95 > 88


# ---------- 失败回滚 ----------

def test_failed_merge_rolls_back_everything(client, monkeypatch):
    setup_pair_4_5(client)
    body = preview(client).json()
    mid, fp = body["merge_id"], body["fingerprint"]
    before_works = client.get("/works").json()
    before_pair = client.get("/pairs/4/5").json()
    before_j4 = client.get("/judges/4/scores").json()

    def boom(conn, work_id):
        raise RuntimeError("模拟合并后重算失败")

    monkeypatch.setattr(dbmod, "recompute_pairs_for_work", boom)
    r = client.post(f"/merges/{mid}/confirm", json={
        "fingerprint": fp,
        "decisions": [{"judge_id": 4, "choice": "keep"}]})
    assert r.status_code == 500

    # 名单 / 评分 / 汇总全部保持合并前
    assert client.get("/works").json() == before_works
    assert client.get("/pairs/4/5").json() == before_pair
    assert client.get("/judges/4/scores").json() == before_j4
    # 会话仍为 pending（状态更新随事务回滚），墓碑未写入
    assert client.get(f"/merges/{mid}").json()["status"] == "pending"
    # 丙对旧号 5 的正常报送仍被接受（说明没有 retired_works 映射）
    assert put(client, 3, [
        {"work_id": 3, "score": 88},
        {"work_id": 4, "score": 90},
        {"work_id": 5, "score": 90},
    ]).status_code == 200


# ---------- 保留号编号更大时的方向对称 + 并集新增分派 ----------

def test_merge_higher_keep_id_union_expands_assignments(client):
    # 保留号 5（漆器，编号更大），撤下号 4（皮影）。
    # 评委乙只分派在撤下边 4（不在保留边 5），只报 4=77 → 并集后应把
    # 乙的分派与 77 分都带到保留号 5（这才是「分派取并集」的扩张情形）。
    assert put(client, 2, [{"work_id": 4, "score": 77}]).status_code == 200
    assert put(client, 3, [
        {"work_id": 3, "score": 88},
        {"work_id": 4, "score": 90},
        {"work_id": 5, "score": 90},
    ]).status_code == 200  # 两边同分 → 直接沿用 90
    assert put(client, 4, [
        {"work_id": 4, "score": 91},   # 撤下边原分
        {"work_id": 5, "score": 82},   # 保留边原分
        {"work_id": 6, "score": 86},
    ]).status_code == 200

    r = client.post("/merges", json={"keep_id": 5, "drop_id": 4})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["keep_id"] == 5 and body["drop_id"] == 4
    c = body["conflicts"][0]
    assert c["judge_id"] == 4
    assert c["keep"] == {"work_id": 5, "score": 82}
    assert c["drop"] == {"work_id": 4, "score": 91}
    mid, fp = body["merge_id"], body["fingerprint"]

    r = client.post(f"/merges/{mid}/confirm", json={
        "fingerprint": fp,
        "decisions": [{"judge_id": 4, "choice": "drop"}],  # 取撤下边 91 带到 5
    })
    assert r.status_code == 200, r.text

    # 撤下号 4 消失，保留号 5 仍在
    assert [w["id"] for w in client.get("/works").json()["works"]] == [1, 2, 3, 5, 6]
    judges = {j["id"]: j for j in client.get("/judges").json()["judges"]}
    assert judges[2]["assigned_works"] == [1, 2, 5]   # 并集给乙新增了保留号 5
    assert judges[3]["assigned_works"] == [3, 5]       # 4 删除，5 保留
    assert judges[4]["assigned_works"] == [5, 6]

    j2 = {s["work_id"]: s["score"]
          for s in client.get("/judges/2/scores").json()["scores"]}
    assert j2 == {1: None, 2: None, 5: 77}            # 单边分随并集带到保留号
    j4 = {s["work_id"]: s["score"]
          for s in client.get("/judges/4/scores").json()["scores"]}
    assert j4 == {5: 91, 6: 86}                       # 冲突选择 drop → 91

    assert client.get("/pairs/4/5").status_code == 404
    p56 = client.get("/pairs/5/6").json()
    assert p56["certain_outcome"] == "a_leads"          # 5=91 > 6=86（视角 a=5）
    p35 = client.get("/pairs/3/5").json()
    assert p35["certain_outcome"] == "b_leads"          # 3=88 < 5=90

    # 旧号 4 报分 → 退回并告知保留号 5
    r = put(client, 2, [{"work_id": 4, "score": 70}])
    assert r.status_code == 409
    assert r.json()["detail"]["retained_work_id"] == 5


# ---------- 取消 ----------

def test_cancel_preview(client):
    setup_pair_4_5(client)
    mid = preview(client).json()["merge_id"]
    r = client.post(f"/merges/{mid}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert client.get(f"/merges/{mid}").json()["status"] == "cancelled"
    r = client.post(f"/merges/{mid}/confirm", json={"decisions": []})
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "merge_not_pending"
    r = client.post(f"/merges/{mid}/cancel")
    assert r.status_code == 409
    # 取消不改动任何数据
    assert [w["id"] for w in client.get("/works").json()["works"]] == [1, 2, 3, 4, 5, 6]
