"""Arrow recognition and blocker analysis."""

from __future__ import annotations

import cv2
import numpy as np

from babanongchang.nlgj.models import DIRECTIONS, Arrow, Board
from babanongchang.nlgj.overlay import coloured_stroke, dark_board
from babanongchang.nlgj.verification import white_board_background


def normalize(image: np.ndarray) -> np.ndarray:
    h, w = image.shape[:2]
    return cv2.resize(image, (720, round(h * 720 / w)))


def head_template() -> np.ndarray:
    template = np.zeros((35, 25), np.uint8)
    cv2.rectangle(template, (9, 2), (15, 17), 255, -1)
    cv2.fillConvexPoly(template, np.array([[4, 17], [20, 17], [12, 32]]), 255)
    return template


def topological_order(blockers: dict[int, set[int]]) -> list[int]:
    remaining = set(blockers)
    order = []
    removed = set()
    while remaining:
        ready = sorted(i for i in remaining if blockers[i] <= removed)
        if not ready:
            break
        order.extend(ready)
        remaining.difference_update(ready)
        removed.update(ready)
    return order


def match_heads(mask: np.ndarray, labels: np.ndarray, targets: set[int],
                arrows: dict[int, Arrow], template_down: np.ndarray,
                scale: float, threshold: float = .80) -> None:
    for rotation, (dx, dy) in enumerate(DIRECTIONS):
        template = np.rot90(template_down, rotation).copy()
        th, tw = template.shape
        result = cv2.matchTemplate(mask, template, cv2.TM_CCOEFF_NORMED)
        ys, xs = np.where(result >= threshold)
        for y, x in zip(ys, xs):
            score = float(result[y, x])
            cx, cy = int(x + tw // 2), int(y + th // 2)
            label = int(labels[cy, cx])
            previous = arrows.get(label)
            if label in targets and (previous is None or score > previous.confidence):
                arrows[label] = Arrow(label, cx, cy, dx, dy, score, scale)


def predict_removal(board: Board, label: int) -> Board:
    labels = board.labels.copy()
    labels[labels == label] = 0
    arrows = {i: arrow for i, arrow in board.arrows.items() if i != label}
    blockers = {i: dependencies - {label} for i, dependencies in board.blockers.items() if i != label}
    return Board(board.image, labels, arrows, blockers, topological_order(blockers),
                 reason="" if arrows else "No arrows", no_tap=board.no_tap)


def fit_board_crop(image: np.ndarray, top: float, bottom: float) -> tuple[float, float]:
    """Include an arrow cut by the configured crop when it still lies on the white playfield.

    The crop is a fixed screen ratio. A stroke that merely ends on that line is complete,
    but the touch check treats it as clipped. Expand only that edge, and only through
    white playfield rows. A stroke that runs into the header, toolbar, or screen edge
    is actually clipped, so the original crop is kept and recognition still refuses it.
    Expanding to the whole playfield is wrong: icons in the white margin become arrows.
    """
    image = normalize(image)
    height, width = image.shape[:2]
    y0, y1 = round(height * top), round(height * bottom)
    span = _playfield_span(image, y0, y1)
    if span is None:
        return top, bottom
    p0, p1 = span
    if p0 >= y0 and p1 + 1 <= y1:
        return top, bottom
    span_top, span_bottom = p0 / height, (p1 + 1) / height
    mask = cv2.bitwise_or(dark_board(image, span_top, span_bottom),
                          coloured_stroke(image, span_top, span_bottom))
    count, _, stats, _ = cv2.connectedComponentsWithStats(mask)
    new_y0, new_y1 = y0, y1
    for index in range(1, count):
        x, y, box_width, box_height, area = stats[index]
        if area < 35:
            continue
        touches_top = y <= y0 + 1 < y + box_height
        touches_bottom = y < y1 and y + box_height >= y1 - 1
        if not touches_top and not touches_bottom:
            continue
        if (x <= 1 or x + box_width >= width - 1
                or (touches_top and y <= p0 + 1)
                or (touches_bottom and y + box_height >= p1)):
            return top, bottom
        if touches_top:
            new_y0 = min(new_y0, int(y) - 2)
        if touches_bottom:
            new_y1 = max(new_y1, int(y + box_height) + 2)
    new_y0 = max(new_y0, p0)
    new_y1 = min(new_y1, p1 + 1)
    if new_y0 >= new_y1:
        return top, bottom
    return (top if new_y0 == y0 else new_y0 / height,
            bottom if new_y1 == y1 else new_y1 / height)


def _playfield_span(image: np.ndarray, y0: int, y1: int) -> tuple[int, int] | None:
    height, width = image.shape[:2]
    bright = np.min(image, axis=2) > 235
    gutter = np.r_[0:min(18, width), max(0, width - 18):width]
    side = bright[:, gutter].mean(axis=1)
    full = bright.mean(axis=1)
    rows = np.nonzero((side >= .85) & (full >= .15))[0]
    if len(rows) == 0:
        return None
    breaks = np.where(np.diff(rows) > 8)[0]
    starts = np.r_[rows[0], rows[breaks + 1]]
    ends = np.r_[rows[breaks], rows[-1]]
    mid = (y0 + y1) // 2
    for start, end in zip(starts, ends):
        if start <= mid <= end:
            return int(start), int(end)
    return None


def recognize(image: np.ndarray, top: float = .146, bottom: float = .824,
              extra_mask: np.ndarray | None = None) -> Board:
    image = normalize(image)
    top, bottom = fit_board_crop(image, top, bottom)
    h, w = image.shape[:2]
    y0, y1 = round(h * top), round(h * bottom)
    empty = np.zeros((h, w), np.int32)
    board = Board(image, empty, {}, {}, [])
    if not white_board_background(image, top, bottom):
        board.reason = "Board is dimmed/covered or not on a white game screen"
        return board

    # Keep dark obstacles and the recolouring arrow's current hue. A pale phase
    # is supplied by the caller as the last saturated silhouette.
    mask = cv2.bitwise_or(dark_board(image, top, bottom, board.no_tap),
                          coloured_stroke(image, top, bottom))
    if extra_mask is not None and extra_mask.shape == mask.shape:
        mask = cv2.bitwise_or(mask, extra_mask)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    expected = {i for i in range(1, count) if stats[i, cv2.CC_STAT_AREA] >= 35}
    board.labels = labels
    if not expected:
        board.reason = "No arrows"
        return board
    for i in expected:
        x, y, width, height, _ = stats[i]
        if x <= 1 or x + width >= w - 1 or y <= y0 + 1 or y + height >= y1 - 1:
            board.reason = "An arrow touches the board crop; zoom out or adjust --board-top/bottom"
            return board

    base = head_template()
    # The first scale handles the current default zoom; other scales are fallback.
    scales = (1., .9, 1.1, .8, 1.2, .7, 1.3, .6, 1.45, .5, 1.6, .4, 1.75)
    for scale in scales:
        scaled = cv2.resize(base, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
        match_heads(mask, labels, expected, board.arrows, scaled, scale)
        if set(board.arrows) == expected:
            break
    # Dense boards rasterize tiny heads differently per scale; calibrate from the
    # most confident heads overall and the most confident head at each scale.
    ranked = sorted(board.arrows.values(), key=lambda arrow: arrow.confidence, reverse=True)
    seeds = ranked[:2]
    for arrow in ranked:
        if all(arrow.scale != seed.scale for seed in seeds):
            seeds.append(arrow)
    seeds.sort(key=lambda arrow: arrow.confidence, reverse=True)
    for seed in seeds:
        missing = expected - set(board.arrows)
        if not missing or seed.confidence < .88:
            break
        radius = max(10, round(20 * seed.scale))
        if not (radius < seed.x < w - radius and radius < seed.y < h - radius):
            continue
        patch = np.uint8(labels[seed.y - radius:seed.y + radius + 1,
                                seed.x - radius:seed.x + radius + 1] == seed.label) * 255
        rotation = DIRECTIONS.index((seed.dx, seed.dy))
        patch = np.rot90(patch, -rotation).copy()
        half_width = round(12 * seed.scale)
        template = patch[radius - round(7 * seed.scale):radius + round(17 * seed.scale) + 1,
                         radius - half_width:radius + half_width + 1]
        match_heads(mask, labels, missing, board.arrows, template, seed.scale, threshold=.86)
    # Refine scale gaps only after calibration, without replacing calibrated heads.
    # Earlier refinement can mistake tight bends for heads and skip calibration.
    sorted_scales = sorted(scales)
    for lower, upper in zip(sorted_scales, sorted_scales[1:]):
        missing = expected - set(board.arrows)
        if not missing:
            break
        scale = (lower + upper) / 2
        scaled = cv2.resize(base, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
        match_heads(mask, labels, missing, board.arrows, scaled, scale)
    missing = expected - set(board.arrows)
    if missing:
        board.reason = f"Unrecognized strokes/animation: {len(missing)} components"
        return board

    for label, arrow in board.arrows.items():
        x, y, dx, dy = arrow.x, arrow.y, arrow.dx, arrow.dy
        margin = max(2, round(2 * arrow.scale))
        if dx:
            rows = labels[max(0, y - margin):y + margin + 1]
            ray = rows[:, x:] if dx > 0 else rows[:, :x + 1]
        else:
            cols = labels[:, max(0, x - margin):x + margin + 1]
            ray = cols[y:] if dy > 0 else cols[:y + 1]
        # Specks below the arrow area threshold are UI residue, not obstacles.
        board.blockers[label] = set(map(int, np.unique(ray))) & expected - {label}

    board.order = topological_order(board.blockers)
    if len(board.order) != len(board.arrows):
        board.reason = "Dependency cycle or unknown obstacle; refusing to guess"
    return board


def annotate(board: Board) -> np.ndarray:
    image = board.image.copy()
    for label, arrow in board.arrows.items():
        color = (0, 150, 0) if not board.blockers.get(label) else (0, 80, 240)
        cv2.arrowedLine(image, (arrow.x, arrow.y),
                       (arrow.x + arrow.dx * 25, arrow.y + arrow.dy * 25), color, 2)
        cv2.putText(image, str(label), (arrow.x + 6, arrow.y - 6),
                    cv2.FONT_HERSHEY_SIMPLEX, .35, color, 1)
    return image


def report(board: Board) -> dict:
    return {"valid": board.valid, "reason": board.reason, "arrows": len(board.arrows),
            "order": board.order,
            "ready": [i for i, deps in board.blockers.items() if not deps],
            "heads": {i: vars(a) for i, a in board.arrows.items()}}
