"""API 端到端测试：建谱、重排、固定、改拍、冲突不落库。"""
import os
import tempfile

import pytest
from fastapi.testclient import TestClient

STANDARD = [40, 45, 50, 55, 59, 64]


@pytest.fixture()
def client(monkeypatch):
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    monkeypatch.setenv("TABLET_DB_PATH", tmp.name)
    # db 模块在导入时读取路径，必须重新加载。
    import importlib
    from app import db as db_module, main as main_module

    importlib.reload(db_module)
    importlib.reload(main_module)
    with TestClient(main_module.app) as c:
        yield c
    os.unlink(tmp.name)


def _create(client, notes, max_fret=12, max_span=4):
    r = client.post(
        "/songs",
        json={
            "title": "demo",
            "strings": STANDARD,
            "max_fret": max_fret,
            "max_span": max_span,
            "notes": notes,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_create_and_run_refingering(client):
    body = _create(
        client,
        [
            {"pitch": 64, "start_beat": 0, "end_beat": 1},
            {"pitch": 67, "start_beat": 0, "end_beat": 1},
        ],
    )
    song_id = body["song"]["id"]
    r = client.post(f"/songs/{song_id}/runs", json={})
    assert r.status_code == 200, r.text
    notes = {n["id"]: n["current"] for n in r.json()["notes"]}
    assert notes[body["notes"][0]["id"]] == {"string": 6, "fret": 0}
    assert r.json()["song"]["layout_valid"] is True
    assert r.json()["song"]["current_run_version"] == 1


def test_rerun_prefers_existing_layout(client):
    body = _create(
        client,
        [{"pitch": 64, "start_beat": 0, "end_beat": 1}],
    )
    song_id = body["song"]["id"]
    client.post(f"/songs/{song_id}/runs", json={})
    r = client.post(f"/songs/{song_id}/runs", json={})
    assert r.status_code == 200
    assert r.json()["run"]["changed_note_ids"] == []


def test_fix_note_then_rerun_keeps_it(client):
    body = _create(
        client,
        [{"pitch": 64, "start_beat": 0, "end_beat": 1}],
    )
    song_id = body["song"]["id"]
    note_id = body["notes"][0]["id"]
    r = client.post(f"/songs/{song_id}/fix", json={"note_id": note_id, "string": 4, "fret": 9})
    assert r.status_code == 200
    assert r.json()["note"]["fixed"] == {"string": 4, "fret": 9}
    r = client.post(f"/songs/{song_id}/runs", json={})
    assert r.status_code == 200
    note = next(n for n in r.json()["notes"] if n["id"] == note_id)
    assert note["current"] == {"string": 4, "fret": 9}
    # 首次排版，不存在"旧指法"，因此不算改弹。
    assert r.json()["run"]["changed_note_ids"] == []


def test_fix_rejects_mismatched_pitch(client):
    body = _create(client, [{"pitch": 64, "start_beat": 0, "end_beat": 1}])
    song_id = body["song"]["id"]
    note_id = body["notes"][0]["id"]
    r = client.post(f"/songs/{song_id}/fix", json={"note_id": note_id, "string": 1, "fret": 0})
    assert r.status_code == 422
    assert "不符" in r.json()["detail"]


def test_fix_inside_run_applies_atomically(client):
    body = _create(
        client,
        [
            {"pitch": 64, "start_beat": 0, "end_beat": 1},
            {"pitch": 71, "start_beat": 0, "end_beat": 1},
        ],
    )
    song_id = body["song"]["id"]
    ids = [n["id"] for n in body["notes"]]
    r = client.post(
        f"/songs/{song_id}/runs",
        json={"fixes": [{"note_id": ids[0], "string": 5, "fret": 5}]},
    )
    assert r.status_code == 200
    notes = {n["id"]: n for n in r.json()["notes"]}
    assert notes[ids[0]]["fixed"] == {"string": 5, "fret": 5}
    assert notes[ids[0]]["current"] == {"string": 5, "fret": 5}


def test_timing_correction_via_run_avoids_overlap(client):
    body = _create(
        client,
        [
            {"pitch": 64, "start_beat": 0, "end_beat": 2},
            {"pitch": 64, "start_beat": 1, "end_beat": 3},
        ],
    )
    song_id = body["song"]["id"]
    note_id = body["notes"][1]["id"]
    r = client.post(
        f"/songs/{song_id}/runs",
        json={"timings": [{"note_id": note_id, "start_beat": 2, "end_beat": 3}]},
    )
    assert r.status_code == 200
    note = next(n for n in r.json()["notes"] if n["id"] == note_id)
    assert note["start_beat"] == 2
    assert note["end_beat"] == 3


def test_conflict_preserves_current_tab_and_fixes(client):
    notes = [
        {"pitch": 47, "start_beat": 0, "end_beat": 1},
        {"pitch": 48, "start_beat": 0, "end_beat": 1},
        {"pitch": 49, "start_beat": 0, "end_beat": 1},
    ]
    body = _create(client, notes, max_fret=10, max_span=7)
    song_id = body["song"]["id"]
    ids = [n["id"] for n in body["notes"]]
    # 先固定一个音，确保冲突后它仍在。
    client.post(f"/songs/{song_id}/fix", json={"note_id": ids[0], "string": 2, "fret": 2})
    r = client.post(
        f"/songs/{song_id}/runs",
        json={"timings": [{"note_id": ids[1], "start_beat": 0.5, "end_beat": 1.5}]},
    )
    assert r.status_code == 409
    payload = r.json()
    assert payload["conflict"][0]["code"] == "unsatisfiable"
    assert payload["message"].startswith("无法重排")
    # 库内固定项与拍位保持原样，版本不变。
    after = client.get(f"/songs/{song_id}").json()
    assert after["song"]["current_run_version"] == 0
    note = next(n for n in after["notes"] if n["id"] == ids[1])
    assert note["start_beat"] == 0
    assert after["notes"][0]["fixed"] == {"string": 2, "fret": 2}


def test_invalid_fixed_in_run_returns_conflict(client):
    body = _create(client, [{"pitch": 64, "start_beat": 0, "end_beat": 1}])
    song_id = body["song"]["id"]
    note_id = body["notes"][0]["id"]
    r = client.post(
        f"/songs/{song_id}/runs",
        json={"fixes": [{"note_id": note_id, "string": 1, "fret": 0}]},
    )
    assert r.status_code == 409
    assert r.json()["conflict"][0]["code"] == "invalid_fixed"


def test_timing_endpoint(client):
    body = _create(client, [{"pitch": 64, "start_beat": 0, "end_beat": 1}])
    song_id = body["song"]["id"]
    note_id = body["notes"][0]["id"]
    r = client.post(
        f"/songs/{song_id}/timing",
        json={"note_id": note_id, "start_beat": 2, "end_beat": 3},
    )
    assert r.status_code == 200
    assert r.json()["note"]["start_beat"] == 2


def test_stale_version_rejected(client):
    body = _create(client, [{"pitch": 64, "start_beat": 0, "end_beat": 1}])
    song_id = body["song"]["id"]
    client.post(f"/songs/{song_id}/runs", json={})
    r = client.post(
        f"/songs/{song_id}/runs", json={"expected_version": 0}
    )
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "stale_version"


def test_song_list_and_delete(client):
    body = _create(client, [{"pitch": 64, "start_beat": 0, "end_beat": 1}])
    song_id = body["song"]["id"]
    assert client.get("/songs").json()["songs"][0]["id"] == song_id
    assert client.delete(f"/songs/{song_id}").status_code == 204
    assert client.get(f"/songs/{song_id}").status_code == 404


def test_notes_limit_enforced(client):
    notes = [{"pitch": 60, "start_beat": 0, "end_beat": 1}] * 13
    r = client.post(
        "/songs",
        json={"title": "too many", "strings": STANDARD, "max_fret": 12, "max_span": 4, "notes": notes},
    )
    assert r.status_code == 422
