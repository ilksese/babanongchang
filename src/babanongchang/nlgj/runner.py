"""Main play loop: observe, tap, verify, and handle popups and ads."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import json
import re
from time import strftime

import cv2
import numpy as np

from babanongchang.nlgj.device import AdScroller, GameDevice, GameReader
from babanongchang.nlgj.fast import fast_sequence, tap_sequence
from babanongchang.nlgj.models import Board
from babanongchang.nlgj.options import GameOptions
from babanongchang.runtime import Clock, SYSTEM_CLOCK
from babanongchang.nlgj.overlay import (
    coloured_stroke, dark_board, foreground_stable, held_coloured_stroke, tap_point,
)
from babanongchang.nlgj.popups import AdWait, popup_action, revive_action, streak_action
from babanongchang.nlgj.recognition import annotate, fit_board_crop, normalize, predict_removal, recognize, report
from babanongchang.nlgj.verification import arrow_has_left, heart_count, heart_lost, white_board_background
from babanongchang.logs import silent_log


def play(
    options: GameOptions, *, device: GameDevice, reader: GameReader,
    clock: Clock = SYSTEM_CLOCK, log: Callable[[str], None] = silent_log,
    record_events: bool = False,
) -> None:
    out = options.output
    out.mkdir(parents=True, exist_ok=True)
    deadline = clock.monotonic() + options.max_minutes * 60
    events = (out / "events.jsonl").open("a", buffering=1) if record_events else None

    def event(kind: str, *, console: bool = True, **data: object) -> None:
        entry = {"time": strftime("%Y-%m-%dT%H:%M:%S"), "event": kind, **data}
        line = json.dumps(entry, ensure_ascii=False)
        if console:
            log(line)
        if events is not None:
            events.write(line + "\n")

    event("start", package=device.package)
    completed = 0
    last_action = clock.monotonic()
    last_count = None
    last_hearts = None
    pending = None
    pending_mask = None
    pending_after = None
    previous_mask = None
    pending_since = 0.
    held_stroke = None
    last_level = None
    level_active = False
    won = False
    restarts = 0
    ad_wait = None
    coin_attempted = False
    coin_attempted_at = 0.
    predicted_board = None
    ad_scroller = None
    next_level_ready_at = None
    fast_round_count = None
    fast_no_progress = 0
    # Successful clicks stay in the diagnostic file. The console only receives a click when that step fails.
    recent_ops: list[dict[str, object]] = []

    def remember_tap(**data: object) -> None:
        recent_ops.append(data)
        event("tap-arrow", console=False, **data)

    def stop(reason: str, *, failed_step: bool = False, **data: object) -> None:
        if failed_step and recent_ops:
            if len(recent_ops) == 1:
                data["operation"] = recent_ops[0]
            else:
                data["operations"] = list(recent_ops)
        event("stop", reason=reason, level=last_level, **data)

    try:
        # Finish an in-progress revival ad before honoring the normal run deadline.
        while options.target is not None or clock.monotonic() < deadline or ad_wait is not None:
            image = device.screenshot()
            cv2.imwrite(str(out / "latest.png"), image)
            top, bottom = fit_board_crop(image, options.board_top, options.board_bottom)
            mask = dark_board(image, top, bottom)
            stable = foreground_stable(mask, previous_mask)
            previous_mask = mask.copy()
            background_ready = white_board_background(image, top, bottom)
            if (ad_wait is None and predicted_board is not None and pending_after is not None
                    and np.array_equal(mask, pending_after) and background_ready):
                # Reuse geometry only when every remaining foreground pixel is unchanged.
                board = replace(predicted_board, image=image)
            elif (ad_wait is None and pending is not None and background_ready
                  and clock.monotonic() - pending_since < 5):
                hearts = heart_count(image)
                if heart_lost(last_hearts, hearts, final_tap=last_count == 1):
                    stop("Lost a heart; saving screen for diagnosis", failed_step=True)
                    break
                clock.sleep(.15)
                continue
            elif ad_wait is not None and not (background_ready and heart_count(image)):
                board = Board(image, np.zeros(mask.shape, np.int32), {}, {}, [], reason="Ad")
            else:
                # Consecutive colours are too close to diff. Hold the last saturated
                # silhouette so a pale phase does not drop the arrow or tear its head.
                frame = image if image.shape[1] == 720 else normalize(image)
                seen = coloured_stroke(frame, top, bottom)
                if np.count_nonzero(seen) >= 35:
                    held_stroke = seen
                    extra = None
                else:
                    extra = held_coloured_stroke(frame, held_stroke)
                    if extra is None:
                        held_stroke = None
                board = recognize(image, top, bottom, extra)
            if ad_wait is not None:
                needs_ocr = ad_wait.entered_at is None or ad_wait.return_requested_at is not None
                lines = reader.read(image) if needs_ocr else []
                header_matches = [re.search(r"\u5173\u5361[:\uff1a]?(\d+)", line[0]) for line in lines
                                  if line[3] < .14 * image.shape[0] and line[1] >= .90]
                levels = [int(match[1]) for match in header_matches if match]
                header_level = bool(levels) and (last_level is None or last_level in levels)
                if header_level and heart_count(image) and (board.valid or board.reason == "No arrows"):
                    if ad_scroller is not None:
                        ad_scroller.stop()
                        ad_scroller = None
                    if last_level is None:
                        last_level = levels[0]
                        level_active = True
                    event("revived", level=last_level)
                    recent_ops.clear()
                    ad_wait = None
                    last_count = last_hearts = pending = pending_mask = pending_after = None
                    fast_round_count = None
                    fast_no_progress = 0
                    predicted_board = None
                    previous_mask = None
                    held_stroke = None
                    last_action = clock.monotonic()
                    continue
                now = clock.monotonic()
                if now - ad_wait.started > options.ad_timeout:
                    stop("Rewarded-ad entry/return not confirmed before timeout",
                         visible_text=" ".join(line[0] for line in lines))
                    break
                if ad_wait.return_requested_at is not None:
                    event("ad-return-wait", seconds=round(now - ad_wait.return_requested_at, 1))
                    clock.sleep(1.)
                    continue
                if not ad_wait.confirm_entry(lines, image.shape[0], now):
                    event("ad-wait-entry", visible_text=" ".join(line[0] for line in lines))
                    clock.sleep(.5)
                    continue
                ad_scroller = AdScroller(device, clock)
                ad_scroller.start()
                ad_wait.start_scrolling(clock.monotonic())
                event("ad-scroll-start", mode="continuous-up-down", seconds=ad_wait.scroll_seconds)
                clock.sleep(ad_wait.remaining(clock.monotonic()) or 0.)
                ad_scroller.stop()
                if isinstance(ad_scroller.error, KeyboardInterrupt):
                    raise ad_scroller.error
                if ad_scroller.error is not None:
                    raise RuntimeError(f"Ad scrolling failed: {ad_scroller.error}")
                event("ad-scroll-stop", swipes=ad_scroller.swipes, reason="scroll-finished",
                      seconds=ad_wait.scroll_seconds)
                ad_scroller = None

                reward_image = device.screenshot()
                cv2.imwrite(str(out / "latest.png"), reward_image)
                reward_lines = reader.read(reward_image)
                reward_text = " ".join(line[0] for line in reward_lines)
                now = clock.monotonic()
                if not ad_wait.reward_issued(reward_lines, reward_image.shape[0]):
                    stop(f"Reward not confirmed after {ad_wait.scroll_seconds:g}s ad browse",
                         visible_text=reward_text)
                    break
                action = ad_wait.close_action(reward_image, reward_lines, now)
                if action is None:
                    stop("Reward confirmed but no safe return control found",
                         visible_text=reward_text)
                    break
                x, y, reason = action
                event("ad-close", action=reason, x=x, y=y)
                device.tap(x, y)
                ad_wait.return_requested_at = clock.monotonic()
                clock.sleep(1.)
                continue
            if board.valid:
                coin_attempted = False
                if not stable and pending is None:
                    clock.sleep(.25)
                    continue
                hearts = heart_count(image)
                if last_hearts and hearts and hearts < last_hearts:
                    stop("Lost a heart; saving screen for diagnosis", failed_step=True)
                    break
                if hearts:
                    last_hearts = hearts
                count = len(board.arrows)
                if not level_active:
                    lines = reader.read(image[:round(image.shape[0] * .14)])
                    for text, _, _, _ in lines:
                        match = re.search(r"\u5173\u5361[:\uff1a]?(\d+)", text)
                        if match:
                            last_level = int(match[1])
                    level_active = True
                    event("level", level=last_level, arrows=count)
                    cv2.imwrite(str(out / f"level-{last_level}-start.png"), image)
                if last_count is not None and count > last_count:
                    stop("Unexpected board growth/change; refusing stale actions", failed_step=True)
                    break
                if pending is not None:
                    if not arrow_has_left(mask, pending_mask, count, last_count, pending_after):
                        if clock.monotonic() - pending_since >= 10:
                            stop("Arrow did not leave after tap; no repeated guessing", failed_step=True)
                            break
                        clock.sleep(.4)
                        continue
                    event("verified", remaining=count)
                    recent_ops.clear()
                    pending = None
                    pending_mask = None
                cv2.imwrite(str(out / "annotated.png"), annotate(board))
                if options.dry_run:
                    (out / "report.json").write_text(json.dumps(report(board), indent=2))
                    event("dry-run", arrows=count, order=board.order)
                    break
                if options.mode == "fast":
                    if fast_round_count is not None:
                        if count < fast_round_count:
                            recent_ops.clear()
                            fast_no_progress = 0
                        else:
                            fast_no_progress += 1
                        if fast_no_progress >= 2:
                            stop("Fast mode removed no arrows in two rounds; refusing to guess", failed_step=True)
                            break
                    sequence = fast_sequence(board)
                    if not sequence:
                        stop("Only arrows covered by an app overlay are free; tap manually")
                        break
                    event("fast-round", remaining=count, taps=len(sequence))

                    def fast_tap(index: int, label: int, x: int, y: int) -> None:
                        arrow = board.arrows[label]
                        remember_tap(mode="fast", index=index, x=x, y=y,
                                     direction=[arrow.dx, arrow.dy], confidence=round(arrow.confidence, 3),
                                     **({} if (x, y) == (arrow.x, arrow.y) else {"head": [arrow.x, arrow.y]}))

                    tap_sequence(device, sequence, fast_tap, clock=clock)
                    last_count = fast_round_count = count
                    previous_mask = None
                    last_action = clock.monotonic()
                    continue
                points = {i: tap_point(board, i) for i, deps in board.blockers.items() if not deps}
                ready = [i for i, point in points.items() if point is not None]
                if not ready:
                    stop("Only arrows covered by an app overlay are free; tap manually")
                    break
                # Remove short arrows first to reduce animation time.
                label = min(ready, key=lambda i: np.count_nonzero(board.labels == i))
                arrow = board.arrows[label]
                x, y = points[label]
                remember_tap(remaining=count, x=x, y=y,
                             direction=[arrow.dx, arrow.dy], confidence=round(arrow.confidence, 3),
                             **({} if (x, y) == (arrow.x, arrow.y) else {"head": [arrow.x, arrow.y]}))
                device.tap(x, y)
                last_count = count
                pending = (x, y)
                pending_mask = board.labels == label
                pending_after = mask.copy()
                pending_after[pending_mask] = 0
                predicted_board = predict_removal(board, label)
                pending_since = clock.monotonic()
                last_action = clock.monotonic()
                clock.sleep(options.delay)
                continue

            if options.dry_run:
                event("dry-run", reason=board.reason)
                break
            # A moving arrow can be temporarily split into unrecognizable fragments.
            moving = ("Unrecognized strokes/animation" in board.reason
                      or "touches the board crop" in board.reason)
            if (moving and (pending is not None or fast_round_count is not None)
                    and clock.monotonic() - last_action < 5):
                clock.sleep(.2)
                continue
            lines = reader.read(image)
            text = " ".join(line[0] for line in lines)
            if options.revive_ads:
                resumed_ad = AdWait(clock.monotonic())
                if resumed_ad.confirm_entry(lines, image.shape[0], clock.monotonic()):
                    ad_wait = resumed_ad
                    event("ad-entered", resumed=True)
                    continue
            if options.revive_ads:
                action = revive_action(image, lines)
                if action:
                    x, y, reason = action
                    if last_level is None:
                        for word, _, _, y_text in lines:
                            match = re.search(r"\u5173\u5361[:\uff1a]?(\d+)", word)
                            if match and y_text < .14 * image.shape[0]:
                                last_level = int(match[1])
                                level_active = True
                    event("revive", action=reason, x=x, y=y)
                    device.tap(x, y)
                    if reason == "revive-watch-ad":
                        ad_wait = AdWait(clock.monotonic())
                    last_action = clock.monotonic()
                    clock.sleep(1.)
                    continue
            decision = streak_action(image, lines, options.streak_policy)
            if decision:
                if coin_attempted:
                    if clock.monotonic() - coin_attempted_at >= 10:
                        stop("Streak transaction did not leave dialog; no duplicate spending")
                        break
                    clock.sleep(.5)
                    continue
                confirmation = device.screenshot()
                confirmed = streak_action(confirmation, reader.read(confirmation), options.streak_policy)
                if confirmed != decision:
                    event("wait", reason="Streak price/balance/dialog changed during confirmation")
                    clock.sleep(.5)
                    continue
                x, y, reason, balance, price = decision
                event("streak", action=reason, balance=balance, cost=price, x=x, y=y)
                device.tap(x, y)
                coin_attempted = True
                coin_attempted_at = last_action = clock.monotonic()
                clock.sleep(1.)
                continue
            if ("\u6062\u590d\u60a8\u7684\u8fde\u80dc" in text
                    and "\u6b8b\u5fcd\u653e\u5f03" in text and "\u514d\u8d39" not in text
                    and "\u83b7\u5f97\u798f\u5229" not in text):
                stop("Streak policy disabled or balance/price not confidently recognized",
                     visible_text=text)
                break
            victory_words = ("\u4e0b\u4e00\u5173", "\u606d\u559c\u901a\u5173", "\u901a\u5173\u6210\u529f", "\u6311\u6218\u6210\u529f", "\u95ef\u5173\u6210\u529f")
            if level_active and not won and any(word in text for word in victory_words):
                completed += 1
                won = True
                event("completed", level=last_level, completed=completed)
                cv2.imwrite(str(out / f"level-{last_level}-win.png"), image)
                if options.target is not None and last_level is not None and last_level >= options.target:
                    stop(f"Target reached (completed level {last_level} >= {options.target})")
                    break
                if options.target is None and options.levels and completed >= options.levels:
                    stop("Requested number of wins reached")
                    break
            failure_offer = options.revive_ads and "\u7ee7\u7eed\u6e38\u620f" in text and "\u6062\u590d" in text
            action = None if failure_offer else popup_action(
                image, lines, allow_restart=restarts < options.max_restarts)
            advance = ("\u4e0b\u4e00\u5173", "\u4e0b\u4e00\u5173\u5361", "\u7ee7\u7eed\u6311\u6218")
            if "\u83b7\u5f97\u798f\u5229" in text:
                next_level_ready_at = None
                if action and action[2] in advance:
                    action = None
            elif action and action[2] in advance:
                now = clock.monotonic()
                if next_level_ready_at is None or now < next_level_ready_at:
                    if next_level_ready_at is None:
                        next_level_ready_at = now + 1.5
                        event("wait-next", seconds=1.5)
                    clock.sleep(max(0., next_level_ready_at - clock.monotonic()))
                    continue
            if action:
                x, y, reason = action
                event("popup", action=reason, x=x, y=y)
                device.tap(x, y)
                if reason == "restart":
                    restarts += 1
                    event("restart", used=restarts, limit=options.max_restarts)
                    recent_ops.clear()
                    level_active = False
                    won = False
                    last_count = None
                    fast_round_count = None
                    fast_no_progress = 0
                    last_hearts = None
                    pending = None
                    predicted_board = None
                    held_stroke = None
                if won and reason in ("\u4e0b\u4e00\u5173", "\u4e0b\u4e00\u5173\u5361", "\u7ee7\u7eed\u6311\u6218"):
                    level_active = False
                    won = False
                    last_count = None
                    fast_round_count = None
                    fast_no_progress = 0
                    last_hearts = None
                    pending = None
                    predicted_board = None
                    held_stroke = None
                    next_level_ready_at = None
                    recent_ops.clear()
                last_action = clock.monotonic()
                clock.sleep(1.)
                continue
            idle_seconds = clock.monotonic() - last_action
            if idle_seconds >= options.idle_timeout:
                reason = f"Idle timeout: no safe action for {idle_seconds:.1f}s; {board.reason}"
                stop(reason, recognition_reason=board.reason,
                     idle_seconds=round(idle_seconds, 1), timeout_seconds=options.idle_timeout,
                     visible_text=text)
                raise RuntimeError(reason)
            event("wait", reason=board.reason, visible_text=text)
            clock.sleep(1.)
        else:
            stop("Time limit reached")
    finally:
        if ad_scroller is not None:
            ad_scroller.stop()
        if events is not None:
            events.close()
