# 展评作品对比报分系统

给展评复核员用的报分 / 查询服务：评委报送（或整份换报）获派作品的分数，系统预先算好
每对作品的对比汇总，复核员直接查询**哪些作品对结果已定、可以停止催分**。

同一作品被登记成两个编号时，复核员可用**重复编号合并 API** 把两个编号下的分派与评分
归到指定保留号：冲突评分先列出评委与两笔原分、由复核员逐笔选择，确认时做漂移检测，
等待期间评委换报不会被挡住。

## 运行

```bash
# Docker（推荐）
docker compose up --build
# 服务在 http://localhost:8000 ，交互文档 http://localhost:8000/docs

# 本地开发（Python 3.11+）
pip install -r requirements.txt -r requirements-dev.txt
python -m uvicorn app.main:app --reload

# 自测
python -m pytest -q

# 可试跑的请求示例（服务启动后执行）
bash examples/demo.sh          # 报分 / 换报 / 汇总全流程
bash examples/merge_demo.sh    # 重复编号合并全流程（含确认期间换报的漂移退回）
# merge_demo.sh 固定使用编号 4/5 演练且合并不可逆；重复试跑请先重置：
#   docker compose down -v && docker compose up --build
```

数据存 SQLite（`DB_PATH` 环境变量指定，容器内默认 `/data/exhibition.db`，挂卷持久化）。
首次启动自动建表并写入同一场展览**固定的**种子数据：6 件作品（青瓷/山水/剪纸/皮影/漆器/刺绣）、
4 位评委及其作品分派。除复核员确认的**重复编号合并**会撤下旧编号、把分派并到保留号外，
系统不提供其他修改名单与分派的接口。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/works` `/judges` | 固定作品名单、评委及其分派（已撤下的旧编号不在名单中） |
| GET | `/judges/{id}/scores` | 该评委当前报送（缺项为 `null`） |
| PUT | `/judges/{id}/scores` | 整份报送/换报：`{"scores":[{"work_id":1,"score":92},...]}` |
| GET | `/pairs` | 全部作品对汇总清单，可用 `?decided=true`、`?status=no_common_judge` 过滤 |
| GET | `/pairs/{a}/{b}` | 一对作品的对比汇总（顺序任意，视角自动调整） |
| POST | `/merges` | 合并预览：指定两个未参与过合并的编号与保留号，返回自动归并项、冲突清单与指纹 |
| GET | `/merges/{id}` | 合并会话状态；附按当前数据重算的 `current_conflicts` / `drifted` |
| POST | `/merges/{id}/confirm` | 确认合并：逐冲突评委选择 `keep`/`drop`；冲突漂移时 409 并返回当前冲突 |
| POST | `/merges/{id}/cancel` | 放弃待确认预览（不改动任何数据） |

### 报送规则

- 分数为 **0~100 的整数**（布尔、浮点、数字字符串一律 422）；只能报**获派**的作品；
  同一作品重复报送 422。
- **允许缺项**：未列出的获派作品记为缺分。重复 PUT 即**整份换报**，覆盖旧报送
  （PUT 幂等，重试安全）；传空列表等于清空该评委全部报送。
- 换报与受影响作品对的汇总重算在**同一事务**中提交：一起生效；任一步失败整体回滚，
  **保留原评分与原汇总**（有测试模拟重算抛错验证）。

### 汇总口径

- 比较两件作品时**只统计同时获派这两件的评委**：高分作品得一票，同分弃权。
- **已报分数固定，缺分可取 0~100 任一整数**，因此一票可能有多种去向；逐评委做集合 DP
  求出所有可达票型，按 `a_leads` / `tie` / `b_leads` 分组列出**全部可能**
  （`possible_outcomes`，元素为 `[a 得票, b 得票]`）。
- 只剩一种结果时 `decided=true`、`certain_outcome` 给出确定结果——**这就是可停催分的作品对**；
  否则 `message` 提示仍需催分。
- **无评委同时获派两件**时 `status=no_common_judge` 并单独提示"无法比较"
  （这要靠补派评委解决，而不是催分）。
- 查询**只读**预计算的 `pair_summaries` 表，不在查询时重算。

### 并发语义（SQLite WAL）

- 写事务（换报+重算）未提交期间，读连接看到**旧快照**：重算期间仍可查旧结果。
- 多个评委同时报送时写者串行等待（`busy_timeout`），都能完成而不是报 `database is locked`。
- 以上两条均有存储层测试覆盖（`tests/test_api.py` 末尾两个用例）。

### 重复编号合并（复核员）

同一件作品登记了两个编号（`keep_id` 保留、`drop_id` 撤下）时走两阶段流程：

1. **预览** `POST /merges`。请求两种写法等价：
   `{"keep_id":4,"drop_id":5}` 或 `{"work_ids":[5,4],"keep_id":4}`
   （`keep_id` 必须是两个编号之一）。两个编号都必须存在且**未参与过任何已确认合并**，
   否则 404 / 409 并给出既往合并信息。响应给出：
   - `union_judge_ids`：合并后分派并集的评委；
   - `auto_resolved`：每位评委的自动归并结果——只报了一边（`only_keep`/`only_drop`）
     或两边同分（`equal`）时直接沿用该分；
   - `conflicts`：两边都报且分数不同的评委，逐条列出 `judge_id/judge_name` 与
     `keep`（保留号下原分）、`drop`（撤下号下原分）两笔原分；
   - `fingerprint`：冲突名单（评委 + 两笔原分）的稳定指纹，供确认时做乐观校验；
   - `merge_id`：待确认会话（`pending`）。
2. **等待确认期间评委照常 `PUT /judges/{id}/scores` 换报**，预览会话不持锁、不冻结数据。
3. **确认** `POST /merges/{merge_id}/confirm`：
   ```json
   {"fingerprint": "<预览或上次 409 返回的 fingerprint>",
    "decisions": [{"judge_id": 4, "choice": "drop"}]}
   ```
   `choice` 为 `keep`（沿用保留号那笔）或 `drop`（把撤下号那笔带到保留号）。
   `decisions` 必须恰好覆盖当前全部冲突评委，否则 422。
   - 服务端在写事务内**重算当前冲突并比对指纹**：冲突名单有变（新增/消失评委）或任一
     冲突原分有变 → **409 `conflicts_changed` 退回**，响应 `detail.current_conflicts`
     即当前冲突、`detail.fingerprint` 为新指纹；会话仍为 `pending`，复核员据此重新
     选择后可再次确认（也可 `GET /merges/{id}` 看 `current_conflicts`）。
   - 指纹一致才执行合并；**自动归并项在确认时读取最新分数**（等待期间的换报会被带入，
     包括只报一边的分数更新；若自动项在等待期间变成新冲突，名单漂移检查会拦下）。
4. **生效内容（同一事务，一起提交；任一步失败整体回滚，保留已提交数据）**：
   - 评委分派取两个编号的**并集**，统一落到保留号；撤下号的分派删除；
   - 评分按上述口径归并到保留号（冲突取复核选择的原分），撤下号评分删除；
   - 撤下号从 `works` 名单删除 → `GET /works` 与 `/pairs`、`/pairs/{a}/{b}`
     （旧号返回 404）不再出现；涉及撤下号的 `pair_summaries` 行删除；
   - 按合并后的分派和分数**重算保留号与其余每件作品的全部汇总**；
   - 写 `retired_works` 墓碑映射（旧号 → 保留号 + 合并会话）与已确认会话结果。
5. **旧号报分拦截**：合并后任何 `PUT /judges/{id}/scores` 的整份报送只要仍带撤下号，
   一律 **409 `work_retired` 整份退回**，响应与报错文案都给出 `retained_work_id`
   （保留号）；对保留号的报送不受影响。已参与过合并的保留号也不能再与其他编号合并。
6. `POST /merges/{id}/cancel` 可放弃预览，不改动任何数据。

可直接试跑的完整请求序列（服务在 `localhost:8000`）：

```bash
# 现场：丁在 4/5 两边分数不同（91 vs 82）；丙两边同分 90；乙只报 4=87
curl -sS -X PUT localhost:8000/judges/4/scores -H 'Content-Type: application/json' \
  -d '{"scores":[{"work_id":4,"score":91},{"work_id":5,"score":82},{"work_id":6,"score":86}]}'
# 预览合并 4(保留) + 5(撤下)
curl -sS -X POST localhost:8000/merges -H 'Content-Type: application/json' \
  -d '{"keep_id":4,"drop_id":5}' | jq
# 等待期间丁换报（保留边 91→95），随后用旧指纹确认 → 409 + 当前冲突
curl -sS -X PUT localhost:8000/judges/4/scores -H 'Content-Type: application/json' \
  -d '{"scores":[{"work_id":4,"score":95},{"work_id":5,"score":82},{"work_id":6,"score":86}]}'
curl -sS -X POST localhost:8000/merges/1/confirm -H 'Content-Type: application/json' \
  -d '{"fingerprint":"<上一步 fingerprint>","decisions":[{"judge_id":4,"choice":"keep"}]}' | jq
# 按 409 返回的新指纹，选择沿用撤下笔 82，再次确认 → 200 合并生效
curl -sS -X POST localhost:8000/merges/1/confirm -H 'Content-Type: application/json' \
  -d '{"fingerprint":"<409 中的 fingerprint>","decisions":[{"judge_id":4,"choice":"drop"}]}' | jq
# 旧号 5 的整份报分被退回并告知保留号 4
curl -sS -X PUT localhost:8000/judges/3/scores -H 'Content-Type: application/json' \
  -d '{"scores":[{"work_id":5,"score":70}]}' | jq
```

一键带断言的试跑：`bash examples/merge_demo.sh`（脚本内部自动完成上述换报、漂移退回、
重新确认与全部结果核对；合并不可逆，重复跑请先 `docker compose down -v` 重置卷）。

## 实测结果（本环境 Python 3.11.2）

- 全量自测 **54 passed**：常规环境 `pip install -r requirements.txt -r requirements-dev.txt`
  后执行 `python -m pytest -q`（本沙箱无系统 pip，依赖装在 `/tmp/pylibs`，实测命令为
  `PYTHONPATH=/tmp/pylibs python3 -m pytest -q`）。
  其中原 30 个用例全部保持通过；新增 `tests/test_merge.py` 24 个用例，覆盖合并预览分类、
  两种请求写法、非法入参 422、未知资源 404、确认期间原分变化/新冲突出现的 409 漂移退回、
  同会话按新指纹重新确认成功、分派并集与最新非冲突分带入、冲突选择落分、保留号编号更大时
  的方向对称与并集新增分派、名单/分派/评分/汇总一次性生效、重算失败整体回滚且会话仍
  pending、旧号报分 409 并告知保留号、已合并编号禁止二次合并、决策覆盖校验、取消预览，
  以及指纹纯逻辑。
- 本地 `uvicorn app.main:app`（与容器 `CMD` 同一启动命令）起服务后：
  - 重跑 `examples/demo.sh` 全流程通过：报送 → 缺分时的多种可能 → 换报后作品对 (1,2)
    变为 `decided=true / tie` → `/pairs?decided=true` 仍给出 8 对可停催 →
    (1,5) 提示无共同评委 → 非法报送 422 且原分不变；
  - 新脚本 `examples/merge_demo.sh` **全部断言通过（exit 0）**，完整试跑：
    预览 (4 保留 / 5 撤下) 列出冲突「评委丁：4 号 91 vs 5 号 82」与自动项
    （丙两边同分 90、乙只报 4=87）→ 等待期间丁把 4 号改成 95、乙把 4 号改成 88 →
    旧指纹确认返回 **409 `conflicts_changed` + 当前冲突（95/82）与新指纹** →
    按新指纹选择沿用撤下笔 82 再次确认 **200** → 核对 `/works` 为 1,2,3,4,6、
    评委分派并集（丙 [3,4]、丁 [4,6]）、丁在保留号 4 下为 82、乙为等待期最新值 88、
    (3,4) 与 (4,6) 重算为确定结果、`/pairs/4/5` 404、`/pairs` 剩 10 对 →
    带旧号 5 的整份报分 **409 `work_retired` 且 `retained_work_id=4`** →
    编号 4 再合并被 **409 `work_already_merged`**。
- `docker-compose.yml` 已通过 YAML 解析校验，Dockerfile 仅复制 `app/`（新增
  `app/merge.py` 随镜像自动打包）且依赖未变；**本环境没有 Docker 守护进程/CLI
  （无 `/var/run/docker.sock`），镜像构建与 `compose up` 未实际执行**；
  容器内启动命令已在本地用同一 uvicorn 命令实测，`merge_demo.sh` 即按
  `http://localhost:8000` 的 compose 端口映射编写。

## 已实现 / 已验证 / 未完成（合并功能交付说明）

**已实现**

- `POST /merges` 合并预览（支持 `keep_id`+`drop_id` 与 `work_ids`+`keep_id` 两种入参）：
  校验两编号存在且未参与过已确认合并；计算分派并集；自动归并（单边有分 / 两边同分直接沿用）；
  冲突逐条列出评委与两笔原分；生成冲突指纹并落 `pending` 会话快照。
- `POST /merges/{id}/confirm` 两阶段确认：写事务内重算冲突并做指纹漂移检测，
  冲突名单或原分有变 → 409 + `current_conflicts` + 新指纹；一致则校验决策覆盖后，
  在**同一事务**内完成分派并集、评分归并（冲突取选择笔、自动项取确认时最新分）、
  撤下号评分/分派/汇总/名单行删除、墓碑映射、会话落定与保留号全部作品对汇总重算；
  任何失败回滚，保留合并前数据。
- `GET /merges/{id}`（含实时 `current_conflicts`/`drifted`）与 `POST /merges/{id}/cancel`。
- `PUT /judges/{id}/scores` 对仍带撤下旧号的整份报送一律 409 退回并返回/文案告知保留号。
- 撤下编号从 `/works` 与 `/pairs`（含单对查询 404）移除；已合并编号（含旧保留号）
  不能再参与合并。
- 新增 `tests/test_merge.py`（24 用例）与可试跑、带断言的 `examples/merge_demo.sh`；
  README 补全 API、口径与 curl 序列。

**已验证**

- 全量 `pytest`：53 passed（含原 30 个回归用例）。
- 本地 uvicorn 实跑 `examples/merge_demo.sh`：exit 0，脚本内 40 余项断言全部通过，
  重点验证了「确认期间换报 → 漂移退回并返回当前冲突 → 按新冲突/新指纹确认成功」
  以及「等待期非冲突换报（乙 87→88）被最新带入」。
- 本地 uvicorn 实跑原 `examples/demo.sh`：exit 0，原有汇总口径与非法报送回退行为不变；
  两份服务日志无 traceback。
- 回滚路径有测试：模拟合并后重算抛错 → 500，名单/评分/汇总/会话状态/墓碑全部保持合并前。

**未完成 / 已知限制**

- 未在真实 Docker 守护进程中执行 `docker compose up --build`（本沙箱无 Docker）；
  请在有 Docker 的环境按 README 运行 `bash examples/merge_demo.sh` 做最终验收。
- 合并为**单向且受「两编号均未参与过合并」约束**：确认后保留号也不能再与其他编号合并
  （严格按题面规则）；如需「合并后继续并第三个编号」需要额外的链式合并/重开流程。
- 无认证鉴权与操作人记录：合并确认/取消与报分一样，任何能访问服务者均可操作；
  生产需加登录/令牌与审计日志（合并会话表已保存决策、结果与时间戳，但未记录操作人）。
- 没有合并历史列表/管理 UI 与冲突选择的网页界面；目前通过 HTTP/脚本完成复核。
- 冲突选择粒度为「每位冲突评委选 keep 或 drop 整笔」，不支持手工改分（题面要求是选留哪一笔）。
- 仅支持单一场次与固定种子分派；重复编号的产生（登记入口）不在本次范围内，
  演练复用了种子中的两个在册编号并通过既有报送接口构造两笔原分。
