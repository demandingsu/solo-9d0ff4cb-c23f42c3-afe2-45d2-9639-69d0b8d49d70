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
| POST | `/songs` | 建谱：标题、6 根空弦音高（1→6 弦）、`max_fret`、`max_span`、1..12 个音；起止拍只收有限数，`1e309`/`Infinity`/`NaN` 等非有限值一律 422 且整次写入取消 |
| GET | `/songs` | 列表 |
| GET | `/songs/{id}?include_runs=true` | 详情；`include_runs` 返回最近 20 次重排与冲突记录。旧库坏拍位显示为 `null`，顶层 `needs_timing` / `missing_timing_note_ids` 列出需要补拍的音符 |
| DELETE | `/songs/{id}` | 删除 |
| POST | `/songs/{id}/runs` | **重排**；请求体可带 `fixes`（固定/解除）与 `timings`（更正起止拍，可一并补齐旧谱坏拍），先应用到内存副本再求解；仍有坏拍位时返回 422 `missing_beats` 并列出音符、不写库 |
| POST | `/songs/{id}/fix` | 单独固定/解除某音（`string`+`fret`，或两者省略=解除） |
| POST | `/songs/{id}/timing` | 单独更正某音起止拍；非有限拍返回 422 且不改库 |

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

## 拍位有限性与旧库坏拍兼容

- 三个写入入口（`POST /songs` 的 `notes`、`POST /songs/{id}/timing`、`POST /songs/{id}/runs` 的 `timings`）
  的 `start_beat`/`end_beat` 都只接受**有限数**：JSON 里的 `1e309` 会被解析成 `Infinity`，
  `Infinity`/`-Infinity`/`NaN` 同理，校验失败返回 **422**（标准 Pydantic 错误列表，错误里的非有限
  `input` 会被清洗为 `null`，保证 422 响应本身可被严格 JSON 序列化）。
- 422 在进入路由前发生，建谱的歌曲与音符在同一事务内，**整次写入取消**，不会留下半首坏谱。
- 对修复前已经落库的坏拍（SQLite 中存为 `Inf`，表现为 `end_beat` 极大导致详情 500），读取层把
  非有限拍位归一为 `null`：`GET /songs/{id}` 与 `?include_runs=true` 始终 200 可开；
  历史 `runs.request/result` 快照里的 `Infinity` 也在读取时递归清洗为 `null`，重排历史照常可查。
- 详情响应额外给出：
  - `notes[].start_beat` / `notes[].end_beat`：坏拍位为 `null`；
  - `needs_timing`：待补拍音符列表，每项含 `note_id`、`seq`、`pitch`、`missing_beats`；
  - `missing_timing_note_ids`：这些音符的 ID 列表；
  - `song.timing_complete` 与 `song.layout_problems` 中的中文提示。
- 补拍有两种方式：`POST /songs/{id}/timing` 逐个更正；或 `POST /songs/{id}/runs` 的 `timings`
  一次补齐（成功时随本次排版一起持久化）。
- 重排时若应用完本次 `timings` 仍有坏拍位，返回 **422**，`detail.code = "missing_beats"`，
  `detail.note_ids` 与 `detail.notes` 列出所有待补拍音符；此时不求解、不写 `notes`/`runs`、版本不变。
- 补齐拍位后若仍排不出，行为与原有冲突流程完全一致：返回 409 + `conflict` 诊断（含最小冲突音集合），
  库内现用谱、固定项与拍位一律不改，版本号不变（失败请求仍记入 `runs` 供复查）。

## 实现

- `app/main.py`：FastAPI 路由、Pydantic 校验（起止拍 `math.isfinite` 边界）、自定义
  `RequestValidationError` 处理器（清洗错误体中的非有限 `input`，避免 422 响应被
  `allow_nan=False` 序列化二次打成 500）、内存副本上应用 `fixes`/`timings`，
  坏拍位拦截（422 `missing_beats`），仅当求解成功才在同一 SQLite 事务里写 `notes` 与 `runs`。
- `app/solver.py`：候选枚举 → 预检（无解/固定冲突/同响超 6）→ 回溯搜索（前向剪枝：弦上区间重叠 + 同时按住时的品差）
  → 若失败，用删除法求最小不可满足子集（MUS）；`validate_layout` 对缺失/非有限拍位给出问题而非抛异常。
- `app/db.py`：标准库 `sqlite3`，WAL，`songs` / `notes` / `runs` 三表，run 记录保存请求与结果快照；
  读取音符与 run JSON 快照时把旧库遗留的 `Inf`/`NaN` 递归归一为 `null`。

## 测试

```bash
pip install -r requirements-dev.txt
pytest -q
```

共 48 个测试：求解器单测 20 个、API 端到端 12 个、随机性质测试 2 个
（每个可行解都过独立校验器；每个 MUS 去掉任一音后必可解）、
`tests/test_beat_repair.py` 坏拍修复 14 个（`1e309`/`Infinity`/`NaN` 在三条写入路径返回 422
且不落库；手工播种含 `Inf` 音符与 `Infinity` 快照的旧库，验证详情/历史 200、null 展示、
`needs_timing` 列出音符、`/timing` 与重排 `timings` 两条补拍路径、残留坏拍 422 退回、
补齐后 `no_placement` 409 且原谱保留、`/docs` 与 OpenAPI 可用）。
另外手工用真实 uvicorn 实例验证了 `/docs`/OpenAPI、并发重排（4 个并发请求仅 1 个 200、
其余 409 `stale_version`）、以及 12 音最坏求解耗时约 0.06s。
本次修复后另用 `uvicorn app.main:app`（与 Dockerfile CMD 相同）+ curl 跑过 24 项 HTTP 实测，
全部符合预期，包括线上报文原样发送 `end_beat: 1e309` 得到 422、旧库三首坏谱的补拍与冲突流程；
另做了 4 并发重排核对，结果仍为 1 个 200、3 个 409 `stale_version`。

## 未做/限制

- 只支持单乐句（每首最多 12 音），没有多乐句分段、推弦/泛音/变调夹等吉他特例。
- 冲突服务端已能诊断；演示里没有可视化指板前端，用 `/docs` 的 JSON 查看。
- 没有鉴权；SQLite 单文件适合作业演示，高并发需换 Postgres。
