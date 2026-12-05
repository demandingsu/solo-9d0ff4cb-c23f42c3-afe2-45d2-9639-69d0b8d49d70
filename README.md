# 备用吉他换谱 API

给"临时换了一把备用吉他"的乐手重新排指法：录入六根弦的空弦音高、最高品、跨度上限，
和最多 12 个音（半音编号 + 起止拍），由服务为每个音找出 (弦, 品)。

- 每个音从**起拍（含）到止拍（不含）**占用所选弦；同一根弦上时间重叠的音不能共存。
- 同响的音因此必然分在不同弦上。
- 所有**同一瞬间按住的非零品**（按住的品）的最高品与最低品之差不得超过 `max_span`；
  空弦（0 品）不计，换把后不再同时按住的音互不牵制。
- 固定弦品是硬约束，重排时原样保留。
- 排不出时返回 409 + 冲突说明（含最小冲突音集合），**库内现用谱、固定项、拍位都不改**，版本号也不变。

## 启动

```bash
docker compose up --build
```

打开 <http://localhost:8000/docs> 直接演示。数据在命名卷 `tablet-data` 中的 SQLite 文件
（容器内 `/data/tablet.db`）。

本地不用容器：

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```

## API 一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/health` | 健康检查（compose healthcheck 用） |
| POST | `/songs` | 建谱：标题、6 根空弦音高（1→6 弦）、`max_fret`、`max_span`、1..12 个音 |
| GET | `/songs` | 列表 |
| GET | `/songs/{id}?include_runs=true` | 详情；`include_runs` 返回最近 20 次重排与冲突记录 |
| DELETE | `/songs/{id}` | 删除 |
| POST | `/songs/{id}/runs` | **重排**；请求体可带 `fixes`（固定/解除）与 `timings`（更正起止拍），先应用到内存副本再求解 |
| POST | `/songs/{id}/fix` | 单独固定/解除某音（`string`+`fret`，或两者省略=解除） |
| POST | `/songs/{id}/timing` | 单独更正某音起止拍 |

`/runs` 成功响应的 `run` 字段：

- `changed_note_ids`：相对现用谱**被改弹的音**（此前没有指法的音不算）
- `assignments` / `candidates`：本次结果与每个音的全部候选弦品

冲突码（`409` 响应 `conflict[].code`）：

| code | 含义 |
| --- | --- |
| `no_placement` | 该音在所有弦与 0..`max_fret` 品上都无法发出目标音高 |
| `invalid_fixed` | 固定的弦品发不出该音高，或超最高品 |
| `too_many_simultaneous` | 某一瞬间同响音超过 6 个 |
| `forced_string_clash` | 两个同响音都只有同一根弦可选 |
| `fixed_string_overlap` | 两个固定项在同一弦且时间重叠 |
| `fixed_span_exceeded` | 两个固定项时间重叠、同时按住，品差超过 `max_span` |
| `unsatisfiable` | 组合约束无解；`detail.notes` 给出**最小冲突音集合**及各候选 |
| `stale_version` | 传入的 `expected_version` 与当前版本不符（乐观并发） |

## 语义细节

- 半开区间：前音在止拍处让出弦，所以 `[0,1)` 与 `[1,2)` 可以共用同一根弦。
- 跨度为**同时按住**的约束（两个时间重叠且都按品的音），不是逐音对整首。全部为空弦时跨度为 0，任何 `max_span` 都可解。
- 候选顺序优先保留现用弦品、其次低品、再次低弦号，因此重复重排结果稳定（同一输入同一输出）。
- 联合求解受约束的子集；分离的音组不会拖累彼此。
- 可解但需换位时输出被改弹的 `changed_note_ids`；固定项始终出现在 `assignments` 中。

## 实现

- `app/main.py`：FastAPI 路由、Pydantic 校验、内存副本上应用 `fixes`/`timings`，
  仅当求解成功才在同一 SQLite 事务里写 `notes` 与 `runs`。
- `app/solver.py`：候选枚举 → 预检（无解/固定冲突/同响超 6）→ 回溯搜索（前向剪枝：弦上区间重叠 + 同时按住时的品差）
  → 若失败，用删除法求最小不可满足子集（MUS）。
- `app/db.py`：标准库 `sqlite3`，WAL，`songs` / `notes` / `runs` 三表，run 记录保存请求与结果快照。

## 测试

```bash
pip install -r requirements-dev.txt
pytest -q
```

共 34 个测试：求解器单测 20 个、API 端到端 12 个、随机性质测试 2 个
（每个可行解都过独立校验器；每个 MUS 去掉任一音后必可解）。
另外手工用真实 uvicorn 实例验证了 `/docs`/OpenAPI、并发重排（4 个并发请求仅 1 个 200、
其余 409 `stale_version`）、以及 12 音最坏求解耗时约 0.06s。

## 未做/限制

- 只支持单乐句（每首最多 12 音），没有多乐句分段、推弦/泛音/变调夹等吉他特例。
- 冲突服务端已能诊断；演示里没有可视化指板前端，用 `/docs` 的 JSON 查看。
- 没有鉴权；SQLite 单文件适合作业演示，高并发需换 Postgres。
