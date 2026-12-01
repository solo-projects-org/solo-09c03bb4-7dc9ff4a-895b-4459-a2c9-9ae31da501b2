#!/usr/bin/env bash
# 重复编号合并：可试跑、带断言的端到端请求脚本。
#
# 场景（可用全新数据库跑一遍；合并不可逆，重复运行请先重置）：
#   docker compose up --build            # 另一个终端
#   bash examples/merge_demo.sh
#   # 或重置卷后重跑：docker compose down -v && docker compose up --build
#
# 可用 BASE=http://host:port 覆盖地址。依赖 curl 与 jq。
set -euo pipefail
BASE="${BASE:-http://localhost:8000}"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
: > "$TMP/status"
: > "$TMP/body"

if ! command -v jq >/dev/null 2>&1; then
  echo "本脚本用 jq 解析响应；请先安装 jq（Debian: apt-get install -y jq）。" >&2
  exit 2
fi

pp() { jq . 2>/dev/null || python3 -m json.tool; }

# req METHOD PATH [JSON_BODY]：打印请求/响应，并把状态码与响应体存到 $TMP。
req() {
  local method="$1" path="$2" body="${3:-}"
  echo "==> $method $BASE$path"
  if [ -n "$body" ]; then
    curl -sS -o "$TMP/body" -w '%{http_code}' \
      -X "$method" -H 'Content-Type: application/json' \
      --data "$body" "$BASE$path" > "$TMP/status"
  else
    curl -sS -o "$TMP/body" -w '%{http_code}' \
      -X "$method" "$BASE$path" > "$TMP/status"
  fi
  echo "    HTTP $(cat "$TMP/status")"
  pp < "$TMP/body"
  echo
}

jqr() { jq -r "$1" "$TMP/body"; }

expect_status() {
  local want="$1" got
  got="$(cat "$TMP/status")"
  if [ "$got" != "$want" ]; then
    echo "❌ 期望 HTTP $want，实际 HTTP $got：" >&2
    cat "$TMP/body" >&2
    exit 1
  fi
  echo "  ✅ HTTP $got 符合预期"
}

expect_jq() { # JQ_EXPR EXPECTED
  local expr="$1" want="$2" got
  got="$(jqr "$expr")"
  if [ "$got" != "$want" ]; then
    echo "❌ jq $expr：期望 [$want]，实际 [$got]" >&2
    cat "$TMP/body" >&2
    exit 1
  fi
  echo "  ✅ $expr = $want"
}

echo "############ 0. 服务健康与前置检查 ############"
req GET /health
expect_status 200
req GET /works
# 本脚本固定把 4（皮影）作为保留号、5（漆器）作为撤下号；二者都必须还在名单里。
if ! jq -e '[.works[].id] | index(4) and index(5)' "$TMP/body" >/dev/null; then
  echo "❌ 当前库中编号 4/5 不都在名单里（可能已跑过合并）。" >&2
  echo "   请用全新数据库重试：docker compose down -v && docker compose up --build" >&2
  exit 1
fi
echo "  ✅ 编号 4、5 均为未合并的在册作品"
echo

echo "############ 1. 构造「同一件作品登记两次」的报分现场 ############"
echo '### 评委乙（获派 1,2,4）：只在保留边 4 报 87（撤下边 5 未分派给乙）'
req PUT /judges/2/scores '{"scores":[{"work_id":4,"score":87}]}'
expect_status 200

echo '### 评委丙（获派 3,4,5）：4 与 5 两边都报 90（同分，将直接沿用）'
req PUT /judges/3/scores '{"scores":[{"work_id":3,"score":88},{"work_id":4,"score":90},{"work_id":5,"score":90}]}'
expect_status 200

echo '### 评委丁（获派 4,5,6）：4=91、5=82 两边分数不同（冲突，需复核员选择）'
req PUT /judges/4/scores '{"scores":[{"work_id":4,"score":91},{"work_id":5,"score":82},{"work_id":6,"score":86}]}'
expect_status 200
echo

echo "############ 2. 发起合并预览：保留号 4，撤下号 5 ############"
req POST /merges '{"keep_id":4,"drop_id":5}'
expect_status 201
MID="$(jqr '.merge_id')"
FP1="$(jqr '.fingerprint')"
expect_jq '.status' 'pending'
expect_jq '.union_judge_ids | join(",")' '2,3,4'
expect_jq '.conflicts | length' '1'
expect_jq '.conflicts[0].judge_id' '4'
expect_jq '.conflicts[0].keep.score' '91'
expect_jq '.conflicts[0].drop.score' '82'
expect_jq '.auto_resolved[] | select(.judge_id==3) | .source' 'equal'
expect_jq '.auto_resolved[] | select(.judge_id==2) | .source' 'only_keep'
echo "  → merge_id=$MID，预览指纹=$FP1；冲突评委：评委丁（4 号下 91 / 5 号下 82）"
echo

echo "############ 3. 等待确认期间，评委照常换报 ############"
echo '### 评委丁把保留边 4 的分数 91 改成 95（冲突原分发生变化）'
req PUT /judges/4/scores '{"scores":[{"work_id":4,"score":95},{"work_id":5,"score":82},{"work_id":6,"score":86}]}'
expect_status 200
echo '### 评委乙把非冲突的保留边分数 87 改成 88（确认时应带入最新值）'
req PUT /judges/2/scores '{"scores":[{"work_id":4,"score":88}]}'
expect_status 200
echo

echo "############ 4. 用旧预览指纹确认 → 必须 409 退回并返回当前冲突 ############"
STALE_DECISION="$(jq -n --arg fp "$FP1" '{fingerprint:$fp, decisions:[{judge_id:4,choice:"keep"}]}')"
req POST "/merges/$MID/confirm" "$STALE_DECISION"
expect_status 409
expect_jq '.detail.error' 'conflicts_changed'
expect_jq '.detail.current_conflicts[0].keep.score' '95'
expect_jq '.detail.current_conflicts[0].drop.score' '82'
FP2="$(jqr '.detail.fingerprint')"
echo "  → 退回成功；当前冲突指纹=$FP2，当前冲突为 丁：4 号下 95 / 5 号下 82"
echo

echo "############ 5. 复核员按当前冲突选择沿用撤下笔（5 号下 82），重新确认 ############"
FRESH_DECISION="$(jq -n --arg fp "$FP2" '{fingerprint:$fp, decisions:[{judge_id:4,choice:"drop"}]}')"
req POST "/merges/$MID/confirm" "$FRESH_DECISION"
expect_status 200
expect_jq '.status' 'confirmed'
expect_jq '.carried_scores[] | select(.judge_id==2) | .score' '88'
expect_jq '.carried_scores[] | select(.judge_id==3) | .score' '90'
expect_jq '.carried_scores[] | select(.judge_id==4) | .score' '82'
expect_jq '.resolved_conflicts[0].choice' 'drop'
expect_jq '.removed_pairs | length' '5'
expect_jq '.recomputed_pairs | length' '4'
echo

echo "############ 6. 核对合并后的名单 / 分派 / 评分 / 汇总 ############"
req GET /works
expect_jq '[.works[].id] | join(",")' '1,2,3,4,6'

req GET /judges
expect_jq '[.judges[] | select(.id==2) | .assigned_works[]] | join(",")' '1,2,4'
expect_jq '[.judges[] | select(.id==3) | .assigned_works[]] | join(",")' '3,4'
expect_jq '[.judges[] | select(.id==4) | .assigned_works[]] | join(",")' '4,6'

req GET /judges/4/scores
expect_jq '[.scores[] | "\(.work_id):\(.score)"] | join(",")' '4:82,6:86'
req GET /judges/3/scores
expect_jq '[.scores[] | "\(.work_id):\(.score)"] | join(",")' '3:88,4:90'
req GET /judges/2/scores
expect_jq '[.scores[] | "\(.work_id):\(.score)"] | join(",")' '1:null,2:null,4:88'

req GET /pairs/3/4
expect_status 200
expect_jq '.decided' 'true'
expect_jq '.certain_outcome' 'b_leads'
req GET /pairs/4/6
expect_jq '.certain_outcome' 'b_leads'
req GET /pairs/4/5
expect_status 404
req GET /pairs
expect_jq '.pairs | length' '10'
echo

echo "############ 7. 旧号报分被退回并告知保留号；已合并编号不能再次合并 ############"
req PUT /judges/3/scores '{"scores":[{"work_id":3,"score":80},{"work_id":4,"score":81},{"work_id":5,"score":70}]}'
expect_status 409
expect_jq '.detail.error' 'work_retired'
expect_jq '.detail.merged_work_id' '5'
expect_jq '.detail.retained_work_id' '4'

req POST /merges '{"keep_id":4,"drop_id":6}'
expect_status 409
expect_jq '.detail.error' 'work_already_merged'

req GET "/merges/$MID"
expect_status 200
expect_jq '.status' 'confirmed'

echo
echo "🎉 合并试跑全部断言通过："
echo "   - 冲突预览列出评委与两笔原分（丁：4=91 vs 5=82）"
echo "   - 确认期间换报被漂移检测拦下（409 + 当前冲突 95/82）"
echo "   - 按当前冲突选择后合并生效：分派并集、最新非冲突分（乙=88）、"
echo "     冲突选择分（丁取旧号 82）、汇总重算、旧号 5 从名单与对查询移除"
echo "   - 带旧号 5 的整份报分被 409 退回并告知保留号 4；编号 4 不能二次合并"
