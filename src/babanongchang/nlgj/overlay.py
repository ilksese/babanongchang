"""Board foreground extraction, app overlays, and safe tap points."""

from __future__ import annotations

import cv2
import numpy as np

from babanongchang.nlgj.models import Board


def dark_board(image: np.ndarray, top: float, bottom: float,
               no_tap: list[tuple[int, int, int, int]] | None = None) -> np.ndarray:
    mask = cv2.inRange(image, (0, 0, 0), (115, 100, 100))
    # A blocked arrow turns red and remains a real obstacle on this game's board.
    red = cv2.inRange(image, (40, 25, 180), (180, 160, 255))
    mask = cv2.bitwise_or(mask, red)
    h = mask.shape[0]
    mask[:round(h * top)] = 0
    mask[round(h * bottom):] = 0
    return remove_edge_overlays(mask, no_tap)


# White JPEG noise on this board stays under 20. A lower gate picks up that noise;
# a hue gate cannot, because the recolouring arrow changes continuously and a
# screenshot is only one phase.
CHROMA_MIN = 24


def coloured_stroke(image: np.ndarray, top: float, bottom: float) -> np.ndarray:
    """Saturated stroke on the white playfield, independent of hue.

    Consecutive frames are nearly the same colour, so a short-interval diff
    either misses the arrow or keeps only a torn edge that fails head matching.
    Chroma still separates a visible phase from white cells and from dark strokes.
    """
    blue, green, red = cv2.split(image)
    brightest = np.maximum(np.maximum(blue, green), red)
    chroma = cv2.subtract(brightest, np.minimum(np.minimum(blue, green), red))
    mask = np.uint8((chroma >= CHROMA_MIN) & (brightest >= 80)) * 255
    height = mask.shape[0]
    mask[:round(height * top)] = 0
    mask[round(height * bottom):] = 0
    # Red and dark phases are already obstacles. Keeping them here would make a
    # departed coloured arrow look still present whenever any dark stroke remains.
    mask[dark_board(image, top, bottom) > 0] = 0
    return _thin_strokes(mask)


def held_coloured_stroke(image: np.ndarray, held: np.ndarray | None) -> np.ndarray | None:
    """Keep the last saturated silhouette through a pale phase.

    A pale phase is outside both the dark/red ranges and the chroma gate, and
    it is too close to the previous frame to diff. The arrow has not moved, so
    the last silhouette is still that stroke while those cells are not white.
    """
    if held is None or not stroke_still_there(image, held):
        return None
    return held


def stroke_still_there(image: np.ndarray, stroke: np.ndarray) -> bool:
    if stroke.shape[:2] != image.shape[:2]:
        return False
    ys, xs = np.nonzero(stroke)
    if len(xs) < 35:
        return False
    darkest = image[ys, xs].min(axis=1)
    # White cells are min > 235. A pale phase still darkens a large share of the
    # silhouette; departure leaves almost all of it white, including JPEG noise.
    return int(np.count_nonzero(darkest <= 235)) >= max(35, int(.4 * len(xs)))


def foreground_stable(current: np.ndarray, previous: np.ndarray | None) -> bool:
    """True when the dark mask is still, or only one stroke flickered.

    The recolouring arrow enters and leaves the dark/red range as its phase
    changes. That one component must not block a tap. Two changed strokes
    means the board actually moved.
    """
    if previous is None or current.shape != previous.shape:
        return False
    changed = np.uint8(((current > 0) | (previous > 0)) & (current != previous)) * 255
    count, _, stats, _ = cv2.connectedComponentsWithStats(changed)
    big = sum(int(stats[i, cv2.CC_STAT_AREA]) >= 35 for i in range(1, count))
    return big <= 1


def _thin_strokes(mask: np.ndarray) -> np.ndarray:
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    if count <= 1:
        return mask
    distance = None
    unit = mask.shape[1] / 720
    for index in range(1, count):
        area = int(stats[index, cv2.CC_STAT_AREA])
        if area < 35:
            mask[labels == index] = 0
            continue
        if distance is None:
            distance = cv2.distanceTransform(mask, cv2.DIST_L2, 5)
        # Buttons and glows are solid. Arrow strokes, including a large head, stay thinner.
        if distance[labels == index].max() >= 8 * unit:
            mask[labels == index] = 0
    return mask


def remove_edge_overlays(mask: np.ndarray,
                         no_tap: list[tuple[int, int, int, int]] | None = None) -> np.ndarray:
    # Floating side buttons are solid blobs anchored to the screen edge; arrow strokes stay thin.
    w = mask.shape[1]
    unit = w / 720
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    distance = None
    for i in range(1, count):
        x, width = stats[i, cv2.CC_STAT_LEFT], stats[i, cv2.CC_STAT_WIDTH]
        if x > 3 * unit and x + width < w - 3 * unit:
            continue
        if distance is None:
            distance = cv2.distanceTransform(mask, cv2.DIST_L2, 5)
        component = labels == i
        if distance[component].max() >= 8 * unit:
            mask[component] = 0
            if no_tap is not None:
                y, height = stats[i, cv2.CC_STAT_TOP], stats[i, cv2.CC_STAT_HEIGHT]
                # Blob (2,682)-(46,756) had touch bounds (2,594)-(76,800); keep a small margin.
                inward, up, down = round(36 * unit), round(96 * unit), round(52 * unit)
                x0 = 0 if x <= 3 * unit else x - inward
                x1 = w - 1 if x + width >= w - 3 * unit else x + width + inward
                no_tap.append((int(x0), int(y - up), int(x1), int(y + height + down)))
    return mask


def tap_point(board: Board, label: int) -> tuple[int, int] | None:
    arrow = board.arrows[label]

    def blocked(x: int, y: int) -> bool:
        return any(x0 <= x <= x1 and y0 <= y <= y1 for x0, y0, x1, y1 in board.no_tap)

    if not blocked(arrow.x, arrow.y):
        return arrow.x, arrow.y
    # Tap the arrow body instead: the stroke center farthest from any overlay.
    body = np.uint8(board.labels == label)
    distance = cv2.distanceTransform(body, cv2.DIST_L2, 3)
    ys, xs = np.nonzero(body)
    keep = np.array([not blocked(int(x), int(y)) for x, y in zip(xs, ys)], bool)
    if not keep.any():
        return None
    xs, ys = xs[keep], ys[keep]
    depth = distance[ys, xs]
    center = depth >= depth.max() - .5
    xs, ys = xs[center], ys[center]
    gap = np.full(len(xs), np.inf)
    for x0, y0, x1, y1 in board.no_tap:
        dx = np.maximum(np.maximum(x0 - xs, xs - x1), 0)
        dy = np.maximum(np.maximum(y0 - ys, ys - y1), 0)
        gap = np.minimum(gap, np.hypot(dx, dy))
    best = int(np.argmax(gap))
    return int(xs[best]), int(ys[best])
