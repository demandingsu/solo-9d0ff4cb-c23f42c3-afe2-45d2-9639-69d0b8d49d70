"""坏拍位修复的端到端测试。

覆盖任务要求：
- 建谱 / 单独改拍 / 重排三条写入路径只收有限拍，1e309 等溢出值一律 422 且整次写入取消；
- 旧库中已写入的 Inf 坏拍位：详情与重排历史仍可查，坏拍位显示 null 并列出待补拍音符；
- 乐手可经 /timing 单独补拍，或在 /runs 的 timings 中一起补齐；
- 仍有坏拍位的重排返回 422 并列出音符、不写库；
- 补齐后仍排不出时照常 409 指法冲突，原谱保留。
"""
import json
import math
import os
import sqlite3
import tempfile

import pytest
from fastapi.testclient import TestClient

STANDARD = [40, 45, 50, 55, 59, 64]


@pytest.fixture()
def client(monkeypatch):
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    monkeypatch.setenv("TABLET_DB_PATH", tmp.name)
    import importlib

    from app import db as db_module, main as main_module

    importlib.reload(db_module)
    importlib.reload(main_module)
    with TestClient(main_module.app, raise_server_exceptions=False) as c:
        yield c, tmp.name, db_module
    try:
        os.unlink(tmp.name)
    except OSError:
        pass


def raw_post(client: TestClient, url: str, raw: str):
    return client.post(url, content=raw, headers={"content-type": "application/json"})


def create_good_song(client: TestClient, notes=None, max_fret=12, max_span=4):
    return client.post(
        "/songs",
        json={
            "title": "demo",
            "strings": STANDARD,
            "max_fret": max_fret,
            "max_span": max_span,
            "notes": notes
            or [
                {"pitch": 64, "start_beat": 0, "end_beat": 1},
                {"pitch": 67, "start_beat": 0, "end_beat": 1},
            ],
        },
    )


def seed_legacy_song(db_path: str, *, bad_pitch=64, bad_end="inf", with_run=True):
    """直接往旧库写一条带坏拍位（Inf）的乐谱，模拟修复前版本写出的脏数据。"""
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO songs (title, tuning, max_fret, max_span, current_run_version) "
            "VALUES (?,?,?,?,0)",
            ("旧库坏拍谱", json.dumps(STANDARD), 12, 4),
        )
        song_id = cur.lastrowid
        # seq0：止拍是溢出的 Inf；保留一份旧指法，模拟“曾经排好、后被坏改拍写坏”。
        conn.execute(
            """INSERT INTO notes
               (song_id, seq, pitch, start_beat, end_beat, fixed_string, fixed_fret,
                cur_string, cur_fret)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (song_id, 0, bad_pitch, 0.0, float(bad_end), None, None, 6, 0),
        )
        bad_note_id = conn.execute(
            "SELECT id FROM notes WHERE song_id=? AND seq=0", (song_id,)
        ).fetchone()[0]
        # seq1：完好的同响音。
        conn.execute(
            """INSERT INTO notes
               (song_id, seq, pitch, start_beat, end_beat, fixed_string, fixed_fret,
                cur_string, cur_fret)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (song_id, 1, 67, 0.0, 1.0, None, None, 5, 8),
        )
        if with_run:
            # 旧版本把含 Infinity 的快照写进了 runs 表（json 默认允许 NaN/Inf 令牌）。
            bad_result = json.dumps(
                {
                    "feasible": False,
                    "assignments": {},
                    "changed_note_ids": [],
                    "conflicts": [
                        {
                            "code": "unsatisfiable",
                            "message": "旧冲突记录",
                            "note_ids": [bad_note_id],
                            "detail": {
                                "notes": {
                                    str(bad_note_id): {
                                        "pitch": bad_pitch,
                                        "start_beat": 0.0,
                                        "end_beat": float("inf"),
                                    }
                                }
                            },
                        }
                    ],
                    "candidates": {},
                }
            )
            bad_request = json.dumps(
                {
                    "fixes": [],
                    "timings": [
                        {"note_id": bad_note_id, "start_beat": 0.0, "end_beat": float("inf")}
                    ],
                }
            )
            conn.execute(
                "INSERT INTO runs (song_id, status, request, result) VALUES (?,?,?,?)",
                (song_id, "infeasible", bad_request, bad_result),
            )
        conn.commit()
        return song_id, bad_note_id
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. 新写入路径：非有限拍一律 422，且整次写入取消
# ---------------------------------------------------------------------------


def test_create_rejects_overflow_end_beat_422_and_writes_nothing(client):
    c, db_path, _ = client
    r = raw_post(
        c,
        "/songs",
        '{"title":"溢出止拍","strings":[40,45,50,55,59,64],"max_fret":12,"max_span":4,'
        '"notes":[{"pitch":64,"start_beat":0,"end_beat":1e309}]}',
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert isinstance(detail, list)
    locs = [".".join(str(p) for p in x.get("loc", [])) for x in detail]
    assert any("end_beat" in loc for loc in locs), locs
    assert any("有限" in x.get("msg", "") for x in detail)
    # 关键：422 响应本身是合法 JSON（错误 input 里的 Inf 已被清洗），不是 500。
    assert c.get("/songs").json()["songs"] == []
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM songs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 0
    finally:
        conn.close()


@pytest.mark.parametrize(
    "raw_note",
    [
        '{"pitch":64,"start_beat":1e309,"end_beat":2}',
        '{"pitch":64,"start_beat":0,"end_beat":Infinity}',
        '{"pitch":64,"start_beat":0,"end_beat":NaN}',
        '{"pitch":64,"start_beat":-Infinity,"end_beat":1}',
    ],
)
def test_create_rejects_other_non_finite_beats(client, raw_note):
    c, _, _ = client
    r = raw_post(
        c,
        "/songs",
        '{"title":"坏拍","strings":[40,45,50,55,59,64],"max_fret":12,"max_span":4,'
        f'"notes":[{raw_note}]}}',
    )
    assert r.status_code == 422, r.text
    assert c.get("/songs").json()["songs"] == []


def test_create_accepts_large_but_finite_beat(client):
    c, _, _ = client
    r = raw_post(
        c,
        "/songs",
        '{"title":"超大但有限","strings":[40,45,50,55,59,64],"max_fret":12,"max_span":4,'
        '"notes":[{"pitch":64,"start_beat":0,"end_beat":1e308}]}',
    )
    assert r.status_code == 201, r.text
    note = r.json()["notes"][0]
    assert note["end_beat"] == 1e308
    assert r.json()["needs_timing"] == []


def test_timing_endpoint_rejects_overflow_without_changing_value(client):
    c, db_path, _ = client
    body = create_good_song(c).json()
    sid = body["song"]["id"]
    nid = body["notes"][0]["id"]
    r = raw_post(
        c,
        f"/songs/{sid}/timing",
        f'{{"note_id":{nid},"start_beat":0,"end_beat":1e309}}',
    )
    assert r.status_code == 422, r.text
    after = c.get(f"/songs/{sid}").json()
    note = next(n for n in after["notes"] if n["id"] == nid)
    assert note["start_beat"] == 0
    assert note["end_beat"] == 1
    conn = sqlite3.connect(db_path)
    try:
        stored = conn.execute("SELECT end_beat FROM notes WHERE id=?", (nid,)).fetchone()[0]
        assert stored == 1.0
    finally:
        conn.close()


def test_run_timings_reject_overflow_atomically(client):
    c, _, _ = client
    body = create_good_song(c).json()
    sid = body["song"]["id"]
    nid = body["notes"][0]["id"]
    r = raw_post(
        c,
        f"/songs/{sid}/runs",
        f'{{"timings":[{{"note_id":{nid},"start_beat":0,"end_beat":1e309}}]}}',
    )
    assert r.status_code == 422, r.text
    after = c.get(f"/songs/{sid}?include_runs=true").json()
    assert after["song"]["current_run_version"] == 0
    note = next(n for n in after["notes"] if n["id"] == nid)
    assert note["end_beat"] == 1
    assert after["runs"] == []


# ---------------------------------------------------------------------------
# 2. 旧库坏拍位：详情/历史可查，null 展示并列出待补拍音符
# ---------------------------------------------------------------------------


def test_legacy_detail_and_runs_still_open_with_null_bad_beats(client):
    c, db_path, _ = client
    sid, bad_id = seed_legacy_song(db_path)

    r = c.get(f"/songs/{sid}")
    assert r.status_code == 200, r.text
    data = r.json()
    by_seq = {n["seq"]: n for n in data["notes"]}
    assert by_seq[0]["end_beat"] is None  # 坏止拍显示为 null
    assert by_seq[0]["start_beat"] == 0
    assert by_seq[1]["end_beat"] == 1
    assert data["song"]["timing_complete"] is False
    assert data["missing_timing_note_ids"] == [bad_id]
    assert len(data["needs_timing"]) == 1
    gap = data["needs_timing"][0]
    assert gap["note_id"] == bad_id
    assert gap["missing_beats"] == ["end_beat"]
    assert any("补拍" in p for p in data["song"]["layout_problems"])

    # 列表也能查。
    assert c.get("/songs").json()["songs"][-1]["id"] == sid

    # 带历史 run（快照里含 Infinity）的详情同样必须 200，且坏拍位清洗为 null。
    rr = c.get(f"/songs/{sid}?include_runs=true")
    assert rr.status_code == 200, rr.text
    runs = rr.json()["runs"]
    assert len(runs) == 1
    assert runs[0]["status"] == "infeasible"
    conflict_detail = runs[0]["result"]["conflicts"][0]["detail"]["notes"][str(bad_id)]
    assert conflict_detail["end_beat"] is None
    assert runs[0]["request"]["timings"][0]["end_beat"] is None


def test_legacy_song_can_be_repaired_via_timing_endpoint(client):
    c, db_path, _ = client
    sid, bad_id = seed_legacy_song(db_path)

    r = c.post(
        f"/songs/{sid}/timing",
        json={"note_id": bad_id, "start_beat": 0, "end_beat": 2},
    )
    assert r.status_code == 200, r.text
    assert r.json()["note"]["end_beat"] == 2

    data = c.get(f"/songs/{sid}").json()
    assert data["needs_timing"] == []
    assert data["missing_timing_note_ids"] == []
    assert data["song"]["timing_complete"] is True
    assert data["song"]["layout_valid"] is True  # 旧指法仍合法
    note = next(n for n in data["notes"] if n["id"] == bad_id)
    assert note["end_beat"] == 2


def test_legacy_rerun_without_repair_lists_notes_and_rejects(client):
    c, db_path, _ = client
    sid, bad_id = seed_legacy_song(db_path)

    r = c.post(f"/songs/{sid}/runs", json={})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "missing_beats"
    assert detail["note_ids"] == [bad_id]
    assert detail["notes"][0]["missing_beats"] == ["end_beat"]

    # 退回且不写任何东西：库里仍是 Inf，版本不变，历史仍只有播种的那一条。
    conn = sqlite3.connect(db_path)
    try:
        stored = conn.execute(
            "SELECT end_beat FROM notes WHERE id=?", (bad_id,)
        ).fetchone()[0]
        assert math.isinf(stored)
        assert conn.execute("SELECT current_run_version FROM songs WHERE id=?", (sid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM runs WHERE song_id=?", (sid,)).fetchone()[0] == 1
    finally:
        conn.close()

    # 详情依旧可开、仍列出该音符。
    data = c.get(f"/songs/{sid}").json()
    assert data["missing_timing_note_ids"] == [bad_id]


def test_legacy_rerun_with_timings_repairs_and_arranges(client):
    c, db_path, _ = client
    sid, bad_id = seed_legacy_song(db_path)

    r = c.post(
        f"/songs/{sid}/runs",
        json={"timings": [{"note_id": bad_id, "start_beat": 0, "end_beat": 1}]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["run"]["version"] == 1
    note = next(n for n in body["notes"] if n["id"] == bad_id)
    assert note["start_beat"] == 0
    assert note["end_beat"] == 1
    assert note["current"] == {"string": 6, "fret": 0}  # 保留旧的空弦指法

    data = c.get(f"/songs/{sid}").json()
    assert data["needs_timing"] == []
    assert data["song"]["current_run_version"] == 1

    conn = sqlite3.connect(db_path)
    try:
        stored = conn.execute("SELECT end_beat FROM notes WHERE id=?", (bad_id,)).fetchone()[0]
        assert math.isfinite(stored) and stored == 1.0
        assert conn.execute("SELECT COUNT(*) FROM runs WHERE song_id=?", (sid,)).fetchone()[0] == 2
    finally:
        conn.close()


def test_legacy_repaired_but_unarrangeable_returns_conflict_and_keeps_original(client):
    c, db_path, _ = client
    # 坏拍音符音高 100，超出六弦 + 12 品范围：补齐拍位后仍排不出。
    sid, bad_id = seed_legacy_song(db_path, bad_pitch=100)

    r = c.post(
        f"/songs/{sid}/runs",
        json={"timings": [{"note_id": bad_id, "start_beat": 0, "end_beat": 1}]},
    )
    assert r.status_code == 409, r.text
    codes = [x["code"] for x in r.json()["conflict"]]
    assert "no_placement" in codes

    # 保留原谱：坏拍位没有被这次失败的重排持久化，版本不变。
    conn = sqlite3.connect(db_path)
    try:
        stored = conn.execute("SELECT end_beat FROM notes WHERE id=?", (bad_id,)).fetchone()[0]
        assert math.isinf(stored)
        assert conn.execute("SELECT current_run_version FROM songs WHERE id=?", (sid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM runs WHERE song_id=?", (sid,)).fetchone()[0] == 2
    finally:
        conn.close()

    # 冲突后详情与历史仍可查（新写入的 infeasible run 快照也是严格 JSON 安全的）。
    dr = c.get(f"/songs/{sid}?include_runs=true")
    assert dr.status_code == 200, dr.text
    assert dr.json()["missing_timing_note_ids"] == [bad_id]
    assert len(dr.json()["runs"]) == 2


def test_docs_and_openapi_available(client):
    c, _, _ = client
    assert c.get("/docs").status_code == 200
    spec = c.get("/openapi.json")
    assert spec.status_code == 200
    paths = spec.json()["paths"]
    assert "/songs" in paths
    assert "/songs/{song_id}/timing" in paths
    assert "/songs/{song_id}/runs" in paths
