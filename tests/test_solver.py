from app.solver import (
    NoteSpec,
    reachable,
    solve_phrase,
    validate_layout,
)

STANDARD = [40, 45, 50, 55, 59, 64]


def test_reachable_respects_max_fret_and_tuning():
    note = NoteSpec(1, 64, 0, 1)
    pairs = reachable(note, STANDARD, 12)
    assert pairs == [(6, 0), (5, 5), (4, 9)]
    assert reachable(note, STANDARD, 4) == [(6, 0)]


def test_reachable_empty_when_out_of_range():
    assert reachable(NoteSpec(1, 100, 0, 1), STANDARD, 12) == []


def test_simultaneous_notes_use_distinct_strings():
    notes = [
        NoteSpec(1, 64, 0, 1),
        NoteSpec(2, 67, 0, 1),
    ]
    result = solve_phrase(notes, STANDARD, 12, 4)
    assert result.feasible
    strings = [p[0] for p in result.assignments.values()]
    assert len(set(strings)) == 2


def test_half_open_interval_allows_next_note_on_same_string():
    # 音 1 在 1 拍让出弦，音 2 可在同一根弦上从 1 拍起。
    notes = [NoteSpec(1, 64, 0, 1), NoteSpec(2, 64, 1, 2)]
    result = solve_phrase(notes, STANDARD, 12, 4)
    assert result.feasible
    assert result.assignments[1] == result.assignments[2]


def test_sustained_overlap_forces_different_string():
    notes = [NoteSpec(1, 64, 0, 2), NoteSpec(2, 64, 0, 1)]
    result = solve_phrase(notes, STANDARD, 12, 4)
    assert result.feasible
    assert result.assignments[1][0] != result.assignments[2][0]


def test_span_limit_is_enforced():
    # 音 2 只能弹在 6 弦 12 品；音 1 与它同响不能占 6 弦，只剩 5 弦 5 品或
    # 4 弦 9 品，距 12 品分别为 7 和 3，均超出 2 品跨度。
    notes = [
        NoteSpec(1, 64, 0, 1),
        NoteSpec(2, 76, 0, 1),
    ]
    result = solve_phrase(notes, STANDARD, 12, 2)
    assert not result.feasible
    assert any(c.code == "unsatisfiable" for c in result.conflicts)


def test_open_strings_do_not_count_towards_span():
    notes = [NoteSpec(1, 64, 0, 1), NoteSpec(2, 67, 0, 1)]
    result = solve_phrase(notes, STANDARD, 12, 4)
    assert result.feasible
    assert result.assignments[1] == (6, 0)  # 空弦
    assert result.assignments[2] == (5, 8)
    # 空弦不参与跨度：真正同时按住的只有 8 品。
    frets = [f for _, f in result.assignments.values() if f > 0]
    assert max(frets) - min(frets) == 0


def test_span_is_not_global_across_non_overlapping_notes():
    # 先低把位、后高把位：两个音不重叠，换把不受跨度限制。
    notes = [
        NoteSpec(1, 40, 0, 1),   # 6 弦空弦
        NoteSpec(2, 76, 1, 2),   # 6 弦 12 品 或 5 弦 17 品 ...
    ]
    result = solve_phrase(notes, STANDARD, 17, 0)
    assert result.feasible
    assert result.assignments[1][1] == 0
    assert result.assignments[2][1] > 0


def test_span_applies_to_simultaneous_fretted_notes():
    notes = [
        NoteSpec(1, 64, 0, 2),  # 4 弦 9 品 或 5 弦 5 品
        NoteSpec(2, 76, 0, 2),  # 6 弦 12 品 或 5 弦 17 品
    ]
    result = solve_phrase(notes, STANDARD, 17, 2)
    assert result.feasible
    a, b = result.assignments[1], result.assignments[2]
    frets = [f for _, f in (a, b) if f > 0]
    assert max(frets) - min(frets) <= 2


def test_fixed_placement_is_kept():
    notes = [
        NoteSpec(1, 64, 0, 1, fixed_string=4, fixed_fret=9),
        NoteSpec(2, 71, 0, 1),
    ]
    result = solve_phrase(notes, STANDARD, 12, 4)
    assert result.feasible
    assert result.assignments[1] == (4, 9)


def test_previous_layout_is_preferred_and_changes_marked():
    notes = [
        NoteSpec(1, 64, 0, 1, current_string=5, current_fret=5),
        NoteSpec(2, 67, 1, 2, current_string=6, current_fret=3),
    ]
    result = solve_phrase(notes, STANDARD, 12, 4)
    assert result.feasible
    assert result.assignments[1] == (5, 5)
    assert result.assignments[2] == (6, 3)
    assert result.changed_note_ids == []


def test_changed_note_ids_when_current_no_longer_valid():
    # 音 2 的 fixed 迫使它换弦，音 1 保留。
    notes = [
        NoteSpec(1, 64, 0, 1, current_string=4, current_fret=9),
        NoteSpec(2, 71, 0, 1, fixed_string=6, fixed_fret=7, current_string=5, current_fret=12),
    ]
    result = solve_phrase(notes, STANDARD, 12, 10)
    assert result.feasible
    assert result.assignments[2] == (6, 7)
    assert result.changed_note_ids == [2]


def test_fixed_string_overlap_reports_conflict():
    notes = [
        NoteSpec(1, 64, 0, 1, fixed_string=6, fixed_fret=0),
        NoteSpec(2, 64, 0, 1, fixed_string=6, fixed_fret=0),
    ]
    result = solve_phrase(notes, STANDARD, 12, 4)
    assert not result.feasible
    assert result.conflicts[0].code == "fixed_string_overlap"
    assert result.conflicts[0].note_ids == [1, 2]


def test_fixed_span_exceeded_reports_conflict():
    notes = [
        NoteSpec(1, 72, 0, 1, fixed_string=4, fixed_fret=17),
        NoteSpec(2, 72, 0, 1, fixed_string=5, fixed_fret=13),
    ]
    result = solve_phrase(notes, STANDARD, 17, 3)
    assert not result.feasible
    assert any(c.code == "fixed_span_exceeded" for c in result.conflicts)


def test_invalid_fixed_placement_rejected():
    notes = [NoteSpec(1, 64, 0, 1, fixed_string=1, fixed_fret=0)]
    result = solve_phrase(notes, STANDARD, 12, 4)
    assert not result.feasible
    assert result.conflicts[0].code == "invalid_fixed"


def test_no_placement_reported_for_impossible_pitch():
    notes = [NoteSpec(1, 100, 0, 1)]
    result = solve_phrase(notes, STANDARD, 12, 4)
    assert not result.feasible
    assert result.conflicts[0].code == "no_placement"


def test_too_many_simultaneous_notes():
    notes = [NoteSpec(i, 60, 0, 1) for i in range(1, 8)]
    result = solve_phrase(notes, STANDARD, 12, 12)
    assert not result.feasible
    assert result.conflicts[0].code == "too_many_simultaneous"


def test_validate_layout_accepts_good_tab():
    notes = [
        NoteSpec(1, 64, 0, 1, current_string=6, current_fret=0),
        NoteSpec(2, 67, 0, 1, current_string=5, current_fret=8),
    ]
    ok, problems = validate_layout(notes, STANDARD, 12, 4)
    assert ok and problems == []


def test_validate_layout_rejects_overlapping_same_string():
    notes = [
        NoteSpec(1, 64, 0, 1, current_string=4, current_fret=9),
        NoteSpec(2, 69, 0, 1, current_string=4, current_fret=14),
    ]
    ok, problems = validate_layout(notes, STANDARD, 14, 12)
    assert not ok
    assert any("重叠" in p for p in problems)


def test_validate_layout_rejects_span_violation():
    # 4 弦 17 品与 5 弦 5 品同时按住，相差 12 品 > 3。
    notes = [
        NoteSpec(1, 72, 0, 1, current_string=4, current_fret=17),
        NoteSpec(2, 64, 0, 1, current_string=5, current_fret=5),
    ]
    ok, problems = validate_layout(notes, STANDARD, 17, 3)
    assert not ok
    assert any("跨度" in p for p in problems)
