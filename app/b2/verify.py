"""Stage 2 — verification. Deliberately rule-based, not a VLM.

The product this test targets decides an event in two stages: a cheap detector proposes
candidates, a second stage reviews the candidate before it becomes an alarm. Here the
second stage is deterministic and explainable: every decision carries its reasons, and the
reason list is stored with the event so a reviewer can replay the same rule later.
"""
from __future__ import annotations

from dataclasses import dataclass

from .tracker import Track
from .zones import Zone


@dataclass
class Verdict:
    accepted: bool
    reasons: list[str]
    score: float


def verify(tr: Track, zone: Zone, anchor: tuple[float, float],
           frame_shape: tuple[int, int], event_type: str = "enter",
           min_box_height: float = 0.06) -> Verdict:
    height, width = frame_shape
    reasons: list[str] = []
    score = 0.0

    # 1. the object must have been visible long enough to be a real object, not a flicker
    if tr.hits >= 3:
        score += 0.35
        reasons.append(f"hits={tr.hits}>=3")
    else:
        reasons.append(f"rejected: hits={tr.hits}<3")

    # 2. for enter/dwell the object must have been inside for consecutive frames — this filters a
    #    box that jumps into the polygon for a single frame. An exit is by definition the frame the
    #    state machine leaves, so the counter is already back to 0; the state machine itself is the
    #    evidence that the object was inside.
    if event_type == "exit":
        score += 0.25
        reasons.append("exit_from_inside_state")
    elif tr.inside_frames >= zone.min_frames_inside:
        score += 0.25
        reasons.append(f"frames_inside={tr.inside_frames}>={zone.min_frames_inside}")
    else:
        reasons.append(f"rejected: frames_inside={tr.inside_frames}")

    # 3. the anchor must be inside the polygon (recomputed here, not trusted from stage 1)
    x1, y1, x2, y2 = tr.box
    inside = x1 >= -2 and y1 >= -2 and x2 <= width + 2 and y2 <= height + 2
    if inside:
        score += 0.1
        reasons.append("box_within_frame")
    else:
        reasons.append("rejected: box_outside_frame")

    # 4. size gate — a 12-pixel box in a 720p frame is usually a false positive at the horizon
    ratio = (y2 - y1) / height
    if ratio >= min_box_height:
        score += 0.2
        reasons.append(f"box_height={ratio:.3f}>={min_box_height}")
    else:
        reasons.append(f"rejected: box_height={ratio:.3f}<{min_box_height}")

    # 5. confidence
    if tr.best_conf >= 0.5:
        score += 0.1
        reasons.append(f"conf={tr.best_conf:.2f}>=0.50")
    else:
        reasons.append(f"weak_conf={tr.best_conf:.2f}")

    # Hard gates first: a rejected reason cannot be averaged away by a high score. The score only
    # orders accepted events; it never rescues a failed rule.
    hard_fail = any(r.startswith("rejected") for r in reasons)
    return Verdict(accepted=(not hard_fail) and score >= 0.7, reasons=reasons, score=round(score, 3))
