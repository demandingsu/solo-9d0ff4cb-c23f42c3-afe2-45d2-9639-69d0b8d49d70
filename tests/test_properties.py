"""随机性质测试：任一首可行解都必须通过独立校验器；不可行时 MUS 最小性成立。"""
import random

from app.solver import NoteSpec, solve_phrase, validate_layout

TUNINGS = [
    [64, 59, 55, 50, 45, 40],  # 标准
    [62, 57, 53, 48, 43, 38],  # 降 D
    [64, 59, 55, 50, 45, 40],
]


def _random_phrase(rng: random.Random, n: int):
    notes = []
    for i in range(n):
        start = rng.choice([0, 0.5, 1, 1.5, 2, 3])
        dur = rng.choice([0.5, 1, 1.5, 2])
        pitch = rng.randint(38, 84)
        notes.append(NoteSpec(i + 1, pitch, start, start + dur))
    return notes


def test_every_feasible_solution_passes_validator():
    rng = random.Random(20261205)
    for _ in range(200):
        tuning = rng.choice(TUNINGS)
        max_fret = rng.choice([8, 12, 17, 24])
        span = rng.choice([0, 2, 4, 6, 9, 12])
        notes = _random_phrase(rng, rng.randint(1, 12))
        result = solve_phrase(notes, tuning, max_fret, span)
        if not result.feasible:
            continue
        placed = [
            NoteSpec(
                n.id,
                n.pitch,
                n.start,
                n.end,
                current_string=result.assignments[n.id][0],
                current_fret=result.assignments[n.id][1],
            )
            for n in notes
        ]
        ok, problems = validate_layout(placed, tuning, max_fret, span)
        assert ok, problems


def test_infeasible_conflict_set_is_minimal():
    rng = random.Random(7)
    for _ in range(100):
        tuning = rng.choice(TUNINGS)
        notes = _random_phrase(rng, rng.randint(2, 7))
        max_fret = rng.choice([5, 8, 12])
        span = rng.choice([0, 2, 3, 5])
        result = solve_phrase(notes, tuning, max_fret, span)
        if result.feasible:
            continue
        unsat = [c for c in result.conflicts if c.code == "unsatisfiable"]
        if not unsat:
            continue
        ids = set(unsat[0].note_ids)
        subset = [n for n in notes if n.id in ids]
        assert solve_phrase(subset, tuning, max_fret, span).feasible is False
        # 去掉其中任一音后必须可满足，否则不是最小冲突集合。
        for note in subset:
            rest = [n for n in subset if n.id != note.id]
            if rest:
                assert solve_phrase(rest, tuning, max_fret, span).feasible is True
