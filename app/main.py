"""FastAPI 应用：换谱（re-fingering）API。

核心语义：
- 一首歌记录六根弦空弦音高、最高品、跨度上限，以及若干乐句（此处以歌为乐句容器）。
- 每个音有音高（半音编号）、起拍、止拍，可固定弦品，可更正起止拍。
- 重排：为每个音找可行的 (弦, 品)，音从起拍到止拍前占用该弦；同响分弦；
  按住的非零品跨度不超过 max_span；固定项原样保留。
- 排不出时返回冲突说明，不写库，现用谱与固定项保持不动。
"""
from __future__ import annotations

import json
import math
from contextlib import asynccontextmanager
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from . import db
from .solver import NoteSpec, solve_phrase, validate_layout


def _finite_beat(value: float) -> float:
    """起止拍只接受有限数：1e309 这类溢出值会被 JSON 解析成 Inf，必须在边界拒绝。"""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise ValueError("起止拍必须是有限数值，不能是溢出值、Infinity 或 NaN（例如 1e309）")
    return float(value)


def _json_safe(value: Any) -> Any:
    """递归清洗响应数据中的非有限浮点，避免 Starlette 以 allow_nan=False 渲染时 500。"""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    lifespan=lifespan,
    title="Tab Re-fingering API",
    version="1.0.0",
    description=(
        "备用吉他换谱 API。录入空弦音高/最高品/乐句，按半音编号与拍位自动排版，"
        "支持固定指法、更正拍位、冲突诊断与 SQLite 存稿。"
    ),
)

MAX_NOTES = 12


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    # Pydantic 的错误对象可能把原始输入（如 1e309 解析出的 Inf）放在 input 里；
    # FastAPI 默认处理器直接用 allow_nan=False 序列化，会把本应是 422 的响应变成 500。
    errors = _json_safe(jsonable_encoder(exc.errors()))
    return JSONResponse(status_code=422, content={"detail": errors})


class NoteIn(BaseModel):
    pitch: int = Field(ge=0, le=127, description="MIDI 式半音编号")
    start_beat: float = Field(ge=0, description="起拍（含），必须是有限数")
    end_beat: float = Field(gt=0, description="止拍（不含），必须是有限数")
    fixed_string: Optional[int] = Field(default=None, ge=1, le=6)
    fixed_fret: Optional[int] = Field(default=None, ge=0)

    @field_validator("start_beat", "end_beat")
    @classmethod
    def _finite_beats(cls, v: float) -> float:
        return _finite_beat(v)

    @model_validator(mode="after")
    def _check(self):
        if self.end_beat <= self.start_beat:
            raise ValueError("end_beat 必须大于 start_beat")
        if (self.fixed_string is None) != (self.fixed_fret is None):
            raise ValueError("fixed_string 与 fixed_fret 必须同时给出或同时省略")
        return self


class SongIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    strings: list[int] = Field(
        min_length=6, max_length=6, description="六根弦空弦音高，自 1 弦至 6 弦"
    )
    max_fret: int = Field(ge=0, le=24)
    max_span: int = Field(ge=0, le=24, description="按住的最高/最低非零品最大差")
    notes: list[NoteIn] = Field(min_length=1, max_length=MAX_NOTES)

    @model_validator(mode="after")
    def _check_strings(self):
        for pitch in self.strings:
            if not 0 <= pitch <= 127:
                raise ValueError("空弦音高须在 0..127")
        return self


class FixIn(BaseModel):
    note_id: int
    string: Optional[int] = Field(default=None, ge=1, le=6)
    fret: Optional[int] = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _check(self):
        if (self.string is None) != (self.fret is None):
            raise ValueError("string 与 fret 必须同时给出；两者都省略表示解除固定")
        return self


class TimingIn(BaseModel):
    note_id: int
    start_beat: float = Field(ge=0, description="起拍（含），必须是有限数")
    end_beat: float = Field(gt=0, description="止拍（不含），必须是有限数")

    @field_validator("start_beat", "end_beat")
    @classmethod
    def _finite_beats(cls, v: float) -> float:
        return _finite_beat(v)

    @model_validator(mode="after")
    def _check(self):
        if self.end_beat <= self.start_beat:
            raise ValueError("end_beat 必须大于 start_beat")
        return self


class RunIn(BaseModel):
    fixes: list[FixIn] = Field(default_factory=list, description="本次重排前应用/解除的固定项")
    timings: list[TimingIn] = Field(default_factory=list, description="本次重排前更正的起止拍")
    expected_version: Optional[int] = Field(
        default=None,
        description="乐观并发：若与当前 current_run_version 不符则拒绝",
    )


def _load_song(conn, song_id: int) -> dict:
    row = conn.execute("SELECT * FROM songs WHERE id=?", (song_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="歌曲不存在")
    return db.row_to_song(row)


def _load_notes(conn, song_id: int) -> list[dict]:
    return [
        db.row_to_note(r)
        for r in conn.execute(
            "SELECT * FROM notes WHERE song_id=? ORDER BY seq", (song_id,)
        ).fetchall()
    ]


def _specs(notes: list[dict], strings: list[int]) -> list[NoteSpec]:
    return [
        NoteSpec(
            id=n["id"],
            pitch=n["pitch"],
            start=n["start_beat"],
            end=n["end_beat"],
            fixed_string=n["fixed"]["string"] if n["fixed"] else None,
            fixed_fret=n["fixed"]["fret"] if n["fixed"] else None,
            current_string=n["current"]["string"] if n["current"] else None,
            current_fret=n["current"]["fret"] if n["current"] else None,
        )
        for n in notes
    ]


_BEAT_FIELDS = ("start_beat", "end_beat")
_BEAT_LABELS = {"start_beat": "起拍", "end_beat": "止拍"}


def _is_finite_beat(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
    )


def _beat_gaps(notes: list[dict]) -> list[dict[str, Any]]:
    """列出拍位缺失/非有限（旧库坏数据）的音符，供详情展示与重排拦截。"""
    gaps: list[dict[str, Any]] = []
    for n in notes:
        missing = [f for f in _BEAT_FIELDS if not _is_finite_beat(n.get(f))]
        if missing:
            gaps.append(
                {
                    "note_id": n["id"],
                    "seq": n["seq"],
                    "pitch": n["pitch"],
                    "missing_beats": missing,
                    "start_beat": n["start_beat"] if _is_finite_beat(n["start_beat"]) else None,
                    "end_beat": n["end_beat"] if _is_finite_beat(n["end_beat"]) else None,
                }
            )
    return gaps


def _song_payload(conn, song: dict, include_runs: bool = False) -> dict:
    notes = _load_notes(conn, song["id"])
    gaps = _beat_gaps(notes)
    if gaps:
        # 坏拍位无法参与区间/跨度校验；详情仍须 200 打开，并明确列出待补拍音符。
        ok = False
        problems = [
            f"音 {g['note_id']}（第 {g['seq'] + 1} 个音，音高 {g['pitch']}）的"
            + "、".join(_BEAT_LABELS[f] for f in g["missing_beats"])
            + "缺失或为非有限值（如溢出的 1e309），请补拍后再重排"
            for g in gaps
        ]
    else:
        ok, problems = validate_layout(
            _specs(notes, song["strings"]),
            song["strings"],
            song["max_fret"],
            song["max_span"],
        )
    payload = {
        "song": {
            "id": song["id"],
            "title": song["title"],
            "strings": song["strings"],
            "max_fret": song["max_fret"],
            "max_span": song["max_span"],
            "current_run_id": song["current_run_id"],
            "current_run_version": song["current_run_version"],
            "layout_valid": ok,
            "layout_problems": problems,
            "timing_complete": not gaps,
        },
        "notes": notes,
        # 需要补拍的音符（坏拍位在 notes 中已显示为 null）。
        "needs_timing": gaps,
        "missing_timing_note_ids": [g["note_id"] for g in gaps],
    }
    if include_runs:
        runs = conn.execute(
            "SELECT * FROM runs WHERE song_id=? ORDER BY id DESC LIMIT 20",
            (song["id"],),
        ).fetchall()
        payload["runs"] = [
            {
                "id": r["id"],
                "status": r["status"],
                "created_at": r["created_at"],
                "request": db.safe_json_loads(r["request"]),
                "result": db.safe_json_loads(r["result"]),
            }
            for r in runs
        ]
    return payload


@app.get("/health", tags=["meta"])
def health():
    return {"status": "ok"}


@app.post("/songs", status_code=201, tags=["songs"])
def create_song(payload: SongIn):
    with db.connection() as conn:
        cur = conn.execute(
            "INSERT INTO songs (title, tuning, max_fret, max_span) VALUES (?,?,?,?)",
            (payload.title, json.dumps(payload.strings), payload.max_fret, payload.max_span),
        )
        song_id = cur.lastrowid
        for seq, note in enumerate(payload.notes):
            conn.execute(
                """INSERT INTO notes
                   (song_id, seq, pitch, start_beat, end_beat, fixed_string, fixed_fret)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    song_id,
                    seq,
                    note.pitch,
                    note.start_beat,
                    note.end_beat,
                    note.fixed_string,
                    note.fixed_fret,
                ),
            )
        song = _load_song(conn, song_id)
        return _song_payload(conn, song)


@app.get("/songs", tags=["songs"])
def list_songs():
    with db.connection() as conn:
        rows = conn.execute("SELECT * FROM songs ORDER BY id").fetchall()
        return {"songs": [db.row_to_song(r) for r in rows]}


@app.get("/songs/{song_id}", tags=["songs"])
def get_song(song_id: int, include_runs: bool = False):
    with db.connection() as conn:
        song = _load_song(conn, song_id)
        return _song_payload(conn, song, include_runs=include_runs)


@app.delete("/songs/{song_id}", status_code=204, tags=["songs"])
def delete_song(song_id: int):
    with db.connection() as conn:
        _load_song(conn, song_id)
        conn.execute("DELETE FROM songs WHERE id=?", (song_id,))
    return Response(status_code=204)


@app.post(
    "/songs/{song_id}/runs",
    tags=["refingering"],
    summary="重排乐句（可附带固定/拍位更正）",
    responses={
        422: {
            "description": (
                "请求体校验失败（如起止拍为 1e309/Infinity/NaN 等非有限值），或库内仍有"
                "本次 timings 未补齐的坏拍位（detail.code=missing_beats，含 note_ids/notes）。"
                "整次写入取消，库内数据不变。"
            )
        },
        409: {
            "description": (
                "无法重排。响应含 conflict 列表（code/message/note_ids/detail），"
                "库内现用谱、固定项与拍位保持不变，版本号不变。"
            )
        },
    },
)
def run_refingering(song_id: int, payload: RunIn):
    """按当前录入 + 本次固定/拍位更正，重排整首乐句。

    成功时把新指法写入 notes.cur_*，并记录一次 run。
    失败时返回 409 与冲突诊断，库内现用谱、固定项、拍位一律不改。
    """
    with db.connection() as conn:
        # 读-改-写全程持写锁，避免两个并发重排互相覆盖（配合 expected_version）。
        conn.execute("BEGIN IMMEDIATE")
        song = _load_song(conn, song_id)
        if (
            payload.expected_version is not None
            and payload.expected_version != song["current_run_version"]
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "stale_version",
                    "message": "乐谱已被其他操作更新，请重新读取后再试",
                    "current_version": song["current_run_version"],
                },
            )

        notes = _load_notes(conn, song_id)
        by_id = {n["id"]: n for n in notes}

        pending_fixes = {f.note_id: f for f in payload.fixes}
        pending_timings = {t.note_id: t for t in payload.timings}
        for note_id in list(pending_fixes) + list(pending_timings):
            if note_id not in by_id:
                raise HTTPException(
                    status_code=422, detail=f"音符 {note_id} 不属于歌曲 {song_id}"
                )

        # 仅在内存副本上应用，成功且无冲突后才持久化。
        trial_notes = [dict(n) for n in notes]
        trial_by_id = {n["id"]: n for n in trial_notes}
        for note_id, fix in pending_fixes.items():
            n = trial_by_id[note_id]
            n["fixed"] = (
                {"string": fix.string, "fret": fix.fret}
                if fix.string is not None and fix.fret is not None
                else None
            )
        for note_id, timing in pending_timings.items():
            n = trial_by_id[note_id]
            n["start_beat"] = timing.start_beat
            n["end_beat"] = timing.end_beat

        # 旧库坏拍位可能没有被本次 timings 覆盖：列出音符并退回，不做任何写入。
        gaps = _beat_gaps(trial_notes)
        if gaps:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "missing_beats",
                    "message": (
                        "仍有音符的起止拍缺失或为非有限值，请先用 "
                        "POST /songs/{id}/timing 单独补拍，或在本次重排的 timings 中"
                        "把这些音符的起止拍一并补齐后再重排"
                    ),
                    "note_ids": [g["note_id"] for g in gaps],
                    "notes": gaps,
                },
            )

        specs = _specs(trial_notes, song["strings"])
        result = solve_phrase(specs, song["strings"], song["max_fret"], song["max_span"])

        request_snapshot = {
            "fixes": [f.model_dump() for f in payload.fixes],
            "timings": [t.model_dump() for t in payload.timings],
        }

        if not result.feasible:
            conn.execute(
                "INSERT INTO runs (song_id, status, request, result) VALUES (?,?,?,?)",
                (
                    song_id,
                    "infeasible",
                    json.dumps(request_snapshot, allow_nan=False),
                    json.dumps(result.to_dict(), allow_nan=False),
                ),
            )
            # 失败不写 notes：现用谱与固定项保持原样，仅把请求和诊断记进 runs 供复查。
            return _conflict_response(conn, song, result)

        new_version = song["current_run_version"] + 1
        cur = conn.execute(
            "INSERT INTO runs (song_id, status, request, result) VALUES (?,?,?,?)",
            (
                song_id,
                "ok",
                json.dumps(request_snapshot, allow_nan=False),
                json.dumps(result.to_dict(), allow_nan=False),
            ),
        )
        run_id = cur.lastrowid

        for spec in specs:
            pair = result.assignments[spec.id]
            note = trial_by_id[spec.id]
            note["current"] = {"string": pair[0], "fret": pair[1]}
            note["fixed"] = (
                {"string": spec.fixed_string, "fret": spec.fixed_fret}
                if spec.fixed_string is not None and spec.fixed_fret is not None
                else None
            )
            conn.execute(
                """UPDATE notes SET start_beat=?, end_beat=?, fixed_string=?, fixed_fret=?,
                   cur_string=?, cur_fret=? WHERE id=? AND song_id=?""",
                (
                    note["start_beat"],
                    note["end_beat"],
                    note["fixed"]["string"] if note["fixed"] else None,
                    note["fixed"]["fret"] if note["fixed"] else None,
                    pair[0],
                    pair[1],
                    spec.id,
                    song_id,
                ),
            )
        conn.execute(
            "UPDATE songs SET current_run_id=?, current_run_version=?, updated_at="
            "strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
            (run_id, new_version, song_id),
        )
        song = _load_song(conn, song_id)
        payload_out = _song_payload(conn, song)
        payload_out["run"] = {
            "id": run_id,
            "version": new_version,
            "changed_note_ids": result.changed_note_ids,
            "assignments": result.to_dict()["assignments"],
            "candidates": result.to_dict()["candidates"],
        }
        return payload_out


def _conflict_response(conn, song: dict, result):
    body = _song_payload(conn, song)
    body["conflict"] = result.to_dict()["conflicts"]
    body["candidates"] = result.to_dict()["candidates"]
    body["message"] = "无法重排，现用谱与固定项均保持不变"
    # 用 409 表示业务冲突（不是格式错误）；_json_safe + allow_nan=False 保证
    # 任何残留的非有限浮点都不会让响应变成非法 JSON 或触发 500。
    return Response(
        content=json.dumps(_json_safe(body), ensure_ascii=False, allow_nan=False),
        status_code=409,
        media_type="application/json",
    )


@app.post("/songs/{song_id}/fix", tags=["refingering"])
def set_fix(song_id: int, payload: FixIn):
    """单独固定/解除某个音的弦品（不触发重排）。"""
    with db.connection() as conn:
        song = _load_song(conn, song_id)
        row = conn.execute(
            "SELECT * FROM notes WHERE id=? AND song_id=?", (payload.note_id, song_id)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="音符不存在")
        note = db.row_to_note(row)
        if payload.string is not None and payload.fret is not None:
            if payload.fret > song["max_fret"]:
                raise HTTPException(
                    status_code=422,
                    detail=f"品 {payload.fret} 超过最高品 {song['max_fret']}",
                )
            expected = song["strings"][payload.string - 1] + payload.fret
            if expected != note["pitch"]:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"第 {payload.string} 弦 {payload.fret} 品发 {expected}，"
                        f"与音高 {note['pitch']} 不符"
                    ),
                )
        conn.execute(
            "UPDATE notes SET fixed_string=?, fixed_fret=? WHERE id=? AND song_id=?",
            (payload.string, payload.fret, payload.note_id, song_id),
        )
        return {"note": db.row_to_note(conn.execute(
            "SELECT * FROM notes WHERE id=?", (payload.note_id,)
        ).fetchone())}


@app.post("/songs/{song_id}/timing", tags=["refingering"])
def correct_timing(song_id: int, payload: TimingIn):
    """更正某个音的起止拍（不触发重排）。"""
    with db.connection() as conn:
        _load_song(conn, song_id)
        row = conn.execute(
            "SELECT * FROM notes WHERE id=? AND song_id=?", (payload.note_id, song_id)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="音符不存在")
        conn.execute(
            "UPDATE notes SET start_beat=?, end_beat=? WHERE id=? AND song_id=?",
            (payload.start_beat, payload.end_beat, payload.note_id, song_id),
        )
        return {"note": db.row_to_note(conn.execute(
            "SELECT * FROM notes WHERE id=?", (payload.note_id,)
        ).fetchone())}
