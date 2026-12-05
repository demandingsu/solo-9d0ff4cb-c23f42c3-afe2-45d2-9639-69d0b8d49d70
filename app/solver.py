"""换谱求解器：为乐句中的每个音选择弦和品。

约束：
1. 每个音必须落在某根弦的 0..max_fret 品之间，且音高匹配。
2. 一个音从 start_beat（含）到 end_beat（不含）占用所选的弦；同一根弦上
   时间区间重叠的音不能共存（半开区间，所以前音在止拍处让出该弦）。
3. 同响（时间上重叠）的音必然落在不同弦上，由约束 2 直接保证。
4. 同一瞬间按住的非零品的最高与最低之差不超过 max_span（手张得开）。等价于
   任何两个时间重叠、且都不是空弦的音，品数之差不超过 max_span；空弦（0 品）
   不参与跨度计算。非同时按住的音（例如换把后的下一句）互不牵制。
5. 固定弦品是硬约束。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

Placement = tuple[int, int]  # (string, fret), string 为 1..6


@dataclass
class NoteSpec:
    id: int
    pitch: int
    start: float
    end: float
    fixed_string: Optional[int] = None
    fixed_fret: Optional[int] = None
    current_string: Optional[int] = None
    current_fret: Optional[int] = None

    @property
    def fixed(self) -> Optional[Placement]:
        if self.fixed_string is None or self.fixed_fret is None:
            return None
        return (self.fixed_string, self.fixed_fret)

    @property
    def current(self) -> Optional[Placement]:
        if self.current_string is None or self.current_fret is None:
            return None
        return (self.current_string, self.current_fret)


@dataclass
class Conflict:
    code: str
    message: str
    note_ids: list[int]
    detail: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "message": self.message,
            "note_ids": self.note_ids,
            "detail": self.detail,
        }


@dataclass
class SolveResult:
    feasible: bool
    assignments: dict[int, Placement]
    changed_note_ids: list[int]
    conflicts: list[Conflict]
    all_candidates: dict[int, list[Placement]]

    def to_dict(self) -> dict:
        return {
            "feasible": self.feasible,
            "assignments": {
                str(note_id): {"string": s, "fret": f}
                for note_id, (s, f) in self.assignments.items()
            },
            "changed_note_ids": self.changed_note_ids,
            "conflicts": [c.to_dict() for c in self.conflicts],
            "candidates": {
                str(note_id): [{"string": s, "fret": f} for s, f in pairs]
                for note_id, pairs in self.all_candidates.items()
            },
        }


def _overlaps(a: NoteSpec, b: NoteSpec) -> bool:
    """半开区间 [start, end) 是否重叠。"""
    return a.start < b.end and b.start < a.end


def reachable(note: NoteSpec, strings: list[int], max_fret: int) -> list[Placement]:
    """该音所有能发出目标音高的 (弦, 品)，按 (品, 弦) 排序。"""
    pairs: list[Placement] = []
    for string_index, open_pitch in enumerate(strings, start=1):
        fret = note.pitch - open_pitch
        if 0 <= fret <= max_fret:
            pairs.append((string_index, fret))
    pairs.sort(key=lambda p: (p[1], p[0]))
    return pairs


def _allowed(note: NoteSpec, all_candidates: dict[int, list[Placement]]) -> list[Placement]:
    fixed = note.fixed
    if fixed is not None:
        return [fixed]
    return all_candidates[note.id]


def _candidate_order(
    note: NoteSpec, pair: Placement
) -> tuple[int, int, int]:
    """优先保留现用弦品，再优先低品、低编号弦，结果可复现。"""
    return (0 if pair == note.current else 1, pair[1], pair[0])


def _precheck(
    notes: list[NoteSpec],
    strings: list[int],
    max_fret: int,
    max_span: int,
    all_candidates: dict[int, list[Placement]],
) -> list[Conflict]:
    conflicts: list[Conflict] = []

    for note in notes:
        candidates = all_candidates[note.id]
        if not candidates:
            conflicts.append(
                Conflict(
                    code="no_placement",
                    message=(
                        f"音 {note.id}（音高 {note.pitch}）在现有六根弦和 0..{max_fret} 品上"
                        "没有可弹的位置"
                    ),
                    note_ids=[note.id],
                    detail={"pitch": note.pitch, "max_fret": max_fret},
                )
            )
            continue
        fixed = note.fixed
        if fixed is not None and fixed not in candidates:
            conflicts.append(
                Conflict(
                    code="invalid_fixed",
                    message=(
                        f"音 {note.id} 固定的第 {fixed[0]} 弦 {fixed[1]} 品发不出音高 "
                        f"{note.pitch}（或超出最高品 {max_fret}）"
                    ),
                    note_ids=[note.id],
                    detail={
                        "pitch": note.pitch,
                        "fixed": {"string": fixed[0], "fret": fixed[1]},
                    },
                )
            )

    # 同一瞬间最多只能有 6 个音（六根弦）。
    times = sorted({n.start for n in notes})
    for t in times:
        sounding = [n.id for n in notes if n.start <= t < n.end]
        if len(sounding) > 6:
            conflicts.append(
                Conflict(
                    code="too_many_simultaneous",
                    message=f"第 {t:g} 拍同时有 {len(sounding)} 个音发声，超过六根弦",
                    note_ids=sounding,
                    detail={"beat": t, "count": len(sounding)},
                )
            )
            break

    # 时间重叠且两者都只有唯一可选弦（含固定项）时，必然撞弦。
    for i, a in enumerate(notes):
        allowed_a = _allowed(a, all_candidates)
        strings_a = {s for s, _ in allowed_a}
        if len(strings_a) != 1:
            continue
        only_a = next(iter(strings_a))
        for b in notes[i + 1 :]:
            if not _overlaps(a, b):
                continue
            if a.fixed is not None and b.fixed is not None:
                continue  # fixed_string_overlap 会给出更准确的诊断
            allowed_b = _allowed(b, all_candidates)
            strings_b = {s for s, _ in allowed_b}
            if strings_b == {only_a}:
                conflicts.append(
                    Conflict(
                        code="forced_string_clash",
                        message=(
                            f"音 {a.id} 与音 {b.id} 时间重叠，但两者都只能在第 {only_a} 弦上弹"
                        ),
                        note_ids=[a.id, b.id],
                        detail={"string": only_a, "overlap": [max(a.start, b.start), min(a.end, b.end)]},
                    )
                )

    # 固定项之间：同弦重叠，或同时按住的按品跨度超过限制。
    fixed_notes = [n for n in notes if n.fixed is not None]
    for i, a in enumerate(fixed_notes):
        for b in fixed_notes[i + 1 :]:
            if not _overlaps(a, b):
                continue
            if a.fixed[0] == b.fixed[0]:
                conflicts.append(
                    Conflict(
                        code="fixed_string_overlap",
                        message=(
                            f"音 {a.id} 与音 {b.id} 的固定指法都在第 {a.fixed[0]} 弦，"
                            "但时间重叠"
                        ),
                        note_ids=[a.id, b.id],
                        detail={"string": a.fixed[0]},
                    )
                )
            elif a.fixed[1] > 0 and b.fixed[1] > 0 and abs(a.fixed[1] - b.fixed[1]) > max_span:
                conflicts.append(
                    Conflict(
                        code="fixed_span_exceeded",
                        message=(
                            f"音 {a.id}（{a.fixed[1]} 品）与音 {b.id}（{b.fixed[1]} 品）"
                            f"同时按住，相差 {abs(a.fixed[1] - b.fixed[1])} 品，"
                            f"超过乐手设定的 {max_span} 品"
                        ),
                        note_ids=[a.id, b.id],
                        detail={
                            "frets": [a.fixed[1], b.fixed[1]],
                            "max_span": max_span,
                        },
                    )
                )

    return conflicts


def _search(
    notes: list[NoteSpec],
    allowed: dict[int, list[Placement]],
    max_span: int,
) -> Optional[dict[int, Placement]]:
    """回溯搜索；返回第一个可行解。

    剪枝 1：同弦上时间重叠的音不能共存。
    剪枝 2：与任一已摆放且时间重叠、并且都按品（>0）的音，品差不得超过 max_span。
    """
    ordered = sorted(
        notes,
        key=lambda n: (
            0 if n.fixed is not None else 1,
            len(allowed[n.id]),
            n.start,
            n.id,
        ),
    )
    intervals: dict[int, list[tuple[float, float, int]]] = {s: [] for s in range(1, 7)}
    assignments: dict[int, Placement] = {}
    by_id = {n.id: n for n in notes}

    def can_place(note: NoteSpec, pair: Placement) -> bool:
        string, fret = pair
        for other_start, other_end, other_id in intervals[string]:
            if other_id == note.id:
                continue
            if note.start < other_end and other_start < note.end:
                return False
        if fret == 0:
            return True
        for other_id, (_, other_fret) in assignments.items():
            if other_id == note.id or other_fret == 0:
                continue
            other = by_id[other_id]
            if note.start < other.end and other.start < note.end:
                if abs(fret - other_fret) > max_span:
                    return False
        return True

    def visit(index: int) -> bool:
        if index == len(ordered):
            return True
        note = ordered[index]
        pairs = sorted(allowed[note.id], key=lambda p: _candidate_order(note, p))
        for pair in pairs:
            if not can_place(note, pair):
                continue
            string, fret = pair
            assignments[note.id] = pair
            intervals[string].append((note.start, note.end, note.id))
            if visit(index + 1):
                return True
            intervals[string].pop()
            assignments.pop(note.id, None)
        return False

    if visit(0):
        return dict(assignments)
    return None


def _minimal_conflict_set(
    notes: list[NoteSpec],
    allowed: dict[int, list[Placement]],
    max_span: int,
) -> list[int]:
    """删除法求一个仍在规模上最小的不可满足音集合（MUS）。"""
    subset = list(notes)
    kept_ids = {n.id for n in subset}
    for note in list(notes):
        if note.id not in kept_ids:
            continue
        trial = [n for n in subset if n.id != note.id]
        if not trial:
            continue
        if _search(trial, allowed, max_span) is None:
            subset = trial
            kept_ids.discard(note.id)
    return sorted(n.id for n in subset)


def solve_phrase(
    notes: list[NoteSpec],
    strings: list[int],
    max_fret: int,
    max_span: int,
) -> SolveResult:
    all_candidates = {n.id: reachable(n, strings, max_fret) for n in notes}
    allowed = {n.id: _allowed(n, all_candidates) for n in notes}

    conflicts = _precheck(notes, strings, max_fret, max_span, all_candidates)
    if conflicts:
        return SolveResult(
            feasible=False,
            assignments={},
            changed_note_ids=[],
            conflicts=conflicts,
            all_candidates=all_candidates,
        )

    assignments = _search(notes, allowed, max_span)
    if assignments is None:
        mus_ids = _minimal_conflict_set(notes, allowed, max_span)
        mus_notes = [n for n in notes if n.id in mus_ids]
        detail = {
            "max_span": max_span,
            "max_fret": max_fret,
            "notes": {
                str(n.id): {
                    "pitch": n.pitch,
                    "start_beat": n.start,
                    "end_beat": n.end,
                    "fixed": {"string": n.fixed[0], "fret": n.fixed[1]} if n.fixed else None,
                    "candidates": [
                        {"string": s, "fret": f} for s, f in all_candidates[n.id]
                    ],
                }
                for n in mus_notes
            },
            "suggestion": (
                "可调整这些音的起止拍、解除某个固定项，或放宽跨度/最高品后重排"
            ),
        }
        conflict = Conflict(
            code="unsatisfiable",
            message=(
                "这些音的弦位与手位约束无法同时满足（以下为最小冲突集合，"
                f"{len(mus_ids)} 个音）"
            ),
            note_ids=mus_ids,
            detail=detail,
        )
        return SolveResult(
            feasible=False,
            assignments={},
            changed_note_ids=[],
            conflicts=[conflict],
            all_candidates=all_candidates,
        )

    changed: list[int] = []
    for note in notes:
        previous = note.current
        if previous is not None and previous != assignments[note.id]:
            changed.append(note.id)
    changed.sort()

    return SolveResult(
        feasible=True,
        assignments=assignments,
        changed_note_ids=changed,
        conflicts=[],
        all_candidates=all_candidates,
    )


def validate_layout(
    notes: list[NoteSpec],
    strings: list[int],
    max_fret: int,
    max_span: int,
) -> tuple[bool, list[str]]:
    """检查 notes 上保存的 current 弦品是否仍然构成合法指法。"""
    problems: list[str] = []
    placed: list[tuple[NoteSpec, Placement]] = []
    for note in notes:
        if not (
            isinstance(note.start, (int, float))
            and isinstance(note.end, (int, float))
            and math.isfinite(note.start)
            and math.isfinite(note.end)
        ):
            problems.append(f"音 {note.id} 的起止拍缺失或不是有限数，需补拍")
            continue
        current = note.current
        if current is None:
            problems.append(f"音 {note.id} 尚未排版")
            continue
        string, fret = current
        if not 1 <= string <= 6:
            problems.append(f"音 {note.id} 的弦号 {string} 不在 1..6")
            continue
        if not 0 <= fret <= max_fret:
            problems.append(f"音 {note.id} 的品 {fret} 超出 0..{max_fret}")
            continue
        if strings[string - 1] + fret != note.pitch:
            problems.append(f"音 {note.id} 的弦品发不出音高 {note.pitch}")
            continue
        if note.fixed is not None and note.fixed != current:
            problems.append(f"音 {note.id} 的现用指法与固定项不一致，需重排")
        placed.append((note, current))

    for i, (a, pa) in enumerate(placed):
        for b, pb in placed[i + 1 :]:
            if pa[0] == pb[0] and _overlaps(a, b):
                problems.append(f"音 {a.id} 与音 {b.id} 在第 {pa[0]} 弦上时间重叠")
            if (
                _overlaps(a, b)
                and pa[1] > 0
                and pb[1] > 0
                and abs(pa[1] - pb[1]) > max_span
            ):
                problems.append(
                    f"音 {a.id}（{pa[1]} 品）与音 {b.id}（{pb[1]} 品）同时按住，"
                    f"跨度超过限制 {max_span} 品"
                )

    return (not problems, problems)
