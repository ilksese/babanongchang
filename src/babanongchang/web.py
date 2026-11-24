"""Localhost web desk for the same workflows as the Tk application."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import webbrowser

from flask import Flask, Response, abort, jsonify, request

from babanongchang.adb_devices import list_adb_devices
from babanongchang.app_core import (
    FEATURES,
    FEATURE_BY_KEY,
    TaskProcess,
    build_arguments,
    effective_parameters,
    load_log_enabled,
    nlgj_progress_from_values,
    progress_ratio,
    progress_text,
    save_log_enabled,
    save_ocr_config,
    validate_settings,
)
from babanongchang.config import CONFIG_FILE_NAME, load_project_config
from babanongchang.launch import cli_command
from babanongchang.logs import LOG_FILE_NAME

# The desktop stop dialog appears 10 seconds after a cooperative stop request.
STOP_GRACE_SECONDS = 10
HOST = "127.0.0.1"
PORT = 8765


class DeskError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class Desk:
    """One local operator session. Browsers on this machine share it."""

    def __init__(self, cwd: Path) -> None:
        from babanongchang.app_core import DeviceBoard

        self.cwd = cwd
        self.board = DeviceBoard()
        self.lock = threading.Lock()
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self.subscribers: list[queue.Queue[tuple[str, object]]] = []
        self.runners: dict[str, TaskProcess] = {}
        self.stop_timers: dict[str, threading.Timer] = {}
        self.forced: set[str] = set()
        self.pending_force: set[str] = set()
        self.force_nonce: dict[str, int] = {}
        self.failure_notes: dict[str, str] = {}
        self.run_logging: dict[str, bool] = {}
        self.log_seq = 0
        self.discovering = False
        self.closed = False
        self.status_override: tuple[str, str] | None = None
        self.wake = threading.Event()
        self.log_enabled = load_log_enabled(cwd / CONFIG_FILE_NAME)

    def start(self) -> None:
        threading.Thread(target=self._poll, name="web-adb-discovery", daemon=True).start()
        threading.Thread(target=self._drain, name="web-events", daemon=True).start()

    def shutdown(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
            runners = list(self.runners.items())
            timers = list(self.stop_timers.values())
            self.stop_timers.clear()
        self.wake.set()
        for timer in timers:
            timer.cancel()
        running = [(serial, runner) for serial, runner in runners if runner.running]
        if not running:
            return
        print("正在停止网页启动的任务…", flush=True)
        for _serial, runner in running:
            runner.request_stop()
        deadline = time.monotonic() + 8
        for _serial, runner in running:
            process = runner.process
            if process is None:
                continue
            remaining = deadline - time.monotonic()
            if remaining > 0:
                try:
                    process.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    pass
            if runner.running:
                runner.force_stop()
                print(f"{_serial} 未能在时限内退出，已强制终止；最后一次设备操作结果可能未确认", flush=True)

    def subscribe(self) -> tuple[queue.Queue[tuple[str, object]], dict[str, object]]:
        inbox: queue.Queue[tuple[str, object]] = queue.Queue()
        with self.lock:
            self.subscribers.append(inbox)
            hello = self._hello_locked()
        return inbox, hello

    def unsubscribe(self, inbox: queue.Queue[tuple[str, object]]) -> None:
        with self.lock:
            if inbox in self.subscribers:
                self.subscribers.remove(inbox)

    def request_refresh(self) -> None:
        with self.lock:
            if self.discovering or self.closed:
                return
        self.wake.set()

    def select(self, serial: str | None) -> dict[str, object]:
        with self.lock:
            self.board.select(serial)
            payload = self._state_locked()
            payload["log"] = self.board.logs.get(serial or "", "")
            payload["log_seq"] = self.log_seq
            self._publish_locked("state", self._state_locked())
            return payload

    def set_log_enabled(self, enabled: bool) -> None:
        path = self.cwd / CONFIG_FILE_NAME
        save_log_enabled(path, enabled)
        with self.lock:
            self.log_enabled = enabled
            self._publish_locked("state", self._state_locked())

    def ocr_config(self) -> dict[str, object]:
        path = self.cwd / CONFIG_FILE_NAME
        config = load_project_config(path)
        return {
            "path": str(path.resolve()),
            "screenshot_interval_ms": config.screenshot_interval_ms,
            "recognition_timeout_ms": config.recognition_timeout_ms,
        }

    def save_ocr(self, interval: object, timeout: object) -> None:
        if type(interval) is not int or type(timeout) is not int:
            raise DeskError("OCR 配置必须是大于 0 的整数")
        try:
            save_ocr_config(self.cwd / CONFIG_FILE_NAME, interval, timeout)
        except (ValueError, OSError) as exc:
            raise DeskError(str(exc)) from exc

    def preview(self, feature_key: str, values: dict[str, str | bool], serial: str) -> dict[str, object]:
        with self.lock:
            self._checked_values(feature_key, values, serial)
            feature = FEATURE_BY_KEY[feature_key]
            output = str(values.get("output", "")) if feature_key == "nlgj" else ""
            output_has_files = False
            if feature_key == "nlgj" and output:
                path = Path(output)
                try:
                    output_has_files = path.exists() and any(path.iterdir())
                except OSError as exc:
                    raise DeskError(str(exc)) from exc
            return {
                "title": feature.title,
                "serial": serial,
                "effective": effective_parameters(feature_key, values),
                "log_enabled": self.log_enabled,
                "output_has_files": output_has_files,
            }

    def start_job(
        self,
        feature_key: str,
        values: dict[str, str | bool],
        serial: str,
        *,
        accept_existing_output: bool,
    ) -> None:
        with self.lock:
            if self.closed:
                raise DeskError("网页正在关闭", 409)
            arguments = self._checked_values(feature_key, values, serial)
            output = str(values.get("output", "")) if feature_key == "nlgj" else None
            if feature_key == "nlgj" and output and not accept_existing_output:
                path = Path(output)
                try:
                    nonempty = path.exists() and any(path.iterdir())
                except OSError as exc:
                    raise DeskError(str(exc)) from exc
                if nonempty:
                    raise DeskError(
                        "现有文件可能被覆盖或与本次结果混合。继续运行？",
                        409,
                        "output_not_empty",
                    )
            source: queue.Queue[tuple[str, object]] = queue.Queue()
            runner = TaskProcess(source)
            try:
                runner.start(arguments, self.cwd)
            except OSError as exc:
                raise DeskError(str(exc), 500) from exc
            feature = FEATURE_BY_KEY[feature_key]
            logging_on = "--debug" in arguments
            self.runners[serial] = runner
            self.forced.discard(serial)
            self.pending_force.discard(serial)
            self.run_logging[serial] = logging_on
            progress = nlgj_progress_from_values(values) if feature_key == "nlgj" and logging_on else None
            self.board.begin(serial, feature_key, feature.title, output, progress)
            if logging_on:
                command = " ".join(cli_command(arguments, sys.executable))
                self.board.append_log(serial, f"$ {command}\n")
                self.log_seq += 1
                self._publish_locked("log", {"serial": serial, "text": f"$ {command}\n", "seq": self.log_seq})
            self._publish_locked("state", self._state_locked())
        threading.Thread(target=self._bridge, args=(serial, source), name=f"web-cli-{serial}", daemon=True).start()

    def request_stop(self, serial: str) -> None:
        with self.lock:
            runner = self.runners.get(serial)
            if runner is None or not runner.running or not self.board.can_stop(serial):
                return
            runner.request_stop()
            self.board.request_stop(serial)
            self._arm_stop_timer_locked(serial)
            self._publish_locked("state", self._state_locked())

    def answer_force(self, serial: str, force: bool) -> None:
        with self.lock:
            self.pending_force.discard(serial)
            runner = self.runners.get(serial)
            if runner is None or not runner.running:
                self._publish_locked("state", self._state_locked())
                return
            if not force:
                self._arm_stop_timer_locked(serial)
                self._publish_locked("state", self._state_locked())
                return
            self.forced.add(serial)
            runner.force_stop()
            if serial in self.board.runs:
                self.board.runs[serial].status_title = "被强制终止"
                self.board.runs[serial].status_detail = "最后一次设备操作结果可能未确认"
            self._publish_locked("state", self._state_locked())

    def _checked_values(
        self,
        feature_key: str,
        values: dict[str, str | bool],
        serial: str,
    ) -> list[str]:
        if feature_key not in FEATURE_BY_KEY:
            raise DeskError("未知功能")
        if not self.board.can_start(serial):
            raise DeskError("请选择一台已授权且空闲的设备。")
        errors = validate_settings(feature_key, values)
        if errors:
            raise DeskError("\n".join(dict.fromkeys(errors.values())))
        output = str(values.get("output", "")) if feature_key == "nlgj" else None
        conflict = self.board.output_conflict(feature_key, output)
        if conflict:
            raise DeskError(conflict)
        try:
            return build_arguments(feature_key, values, serial, log=self.log_enabled)
        except ValueError as exc:
            raise DeskError(str(exc)) from exc

    def _arm_stop_timer_locked(self, serial: str) -> None:
        previous = self.stop_timers.pop(serial, None)
        if previous is not None:
            previous.cancel()
        timer = threading.Timer(STOP_GRACE_SECONDS, self._stop_timed_out, args=(serial,))
        timer.daemon = True
        self.stop_timers[serial] = timer
        timer.start()

    def _stop_timed_out(self, serial: str) -> None:
        with self.lock:
            self.stop_timers.pop(serial, None)
            runner = self.runners.get(serial)
            if runner is None or not runner.running:
                return
            self.pending_force.add(serial)
            self.force_nonce[serial] = self.force_nonce.get(serial, 0) + 1
            self._publish_locked("state", self._state_locked())

    def _poll(self) -> None:
        while not self.closed:
            self._discover()
            self.wake.wait(3)
            self.wake.clear()

    def _discover(self) -> None:
        with self.lock:
            if self.closed or self.discovering:
                return
            self.discovering = True
            self._publish_locked("state", self._state_locked())
        try:
            devices = list_adb_devices()
        except (FileNotFoundError, OSError, subprocess.SubprocessError):
            devices = None
        with self.lock:
            self.discovering = False
            if self.closed:
                return
            if devices is None:
                if self.board.selected is None and not self.board.runs:
                    self.status_override = ("就绪", "未找到 ADB 或设备查询失败；修复后可重新刷新")
            else:
                self.status_override = None
                self.board.apply_devices(devices)
            self._publish_locked("state", self._state_locked())

    def _bridge(self, serial: str, source: queue.Queue[tuple[str, object]]) -> None:
        while True:
            kind, payload = source.get()
            if kind == "exit":
                code, stopped = payload
                self.events.put(("exit", (serial, code, stopped)))
                return
            self.events.put(("log", (serial, payload)))

    def _drain(self) -> None:
        while True:
            kind, payload = self.events.get()
            with self.lock:
                if kind == "log":
                    serial, text = payload
                    self._take_log_locked(str(serial), str(text))
                elif kind == "exit":
                    serial, code, stopped = payload
                    self._finish_locked(str(serial), int(code), bool(stopped))

    def _take_log_locked(self, serial: str, text: str) -> None:
        if not self.run_logging.get(serial, False):
            stripped = text.strip()
            if stripped:
                self.failure_notes[serial] = stripped.splitlines()[-1]
            return
        changed = self.board.append_log(serial, text)
        self.log_seq += 1
        self._publish_locked("log", {"serial": serial, "text": text, "seq": self.log_seq})
        if changed:
            self._publish_locked("state", self._state_locked())

    def _finish_locked(self, serial: str, code: int, stopped: bool) -> None:
        timer = self.stop_timers.pop(serial, None)
        if timer is not None:
            timer.cancel()
        self.pending_force.discard(serial)
        forced = serial in self.forced
        self.forced.discard(serial)
        self.runners.pop(serial, None)
        logged = self.run_logging.pop(serial, False)
        note = self.failure_notes.pop(serial, "")
        self.board.finish(serial, code=code, stopped=stopped, forced=forced, logged=logged, note=note)
        self._publish_locked("state", self._state_locked())
        self.wake.set()

    def _hello_locked(self) -> dict[str, object]:
        payload = self._state_locked()
        payload["logs"] = dict(self.board.logs)
        payload["log_seq"] = self.log_seq
        return payload

    def _state_locked(self) -> dict[str, object]:
        serial = self.board.selected
        title, detail = self.board.header()
        if self.status_override and serial is None and not self.board.runs:
            title, detail = self.status_override
        progress_payload = None
        progress = self.board.progress.get(serial) if serial else None
        if progress is not None:
            ratio = progress_ratio(progress)
            progress_payload = {
                "text": progress_text(progress),
                "stopped": progress.stopped,
                "current": None if ratio is None else ratio[0],
                "goal": None if ratio is None else ratio[1],
            }
        return {
            "devices": [
                {
                    "serial": item,
                    "text": self.board.row_text(item),
                    "can_start": self.board.can_start(item),
                    "can_stop": self.board.can_stop(item),
                }
                for item in self.board.order
            ],
            "header": {"title": title, "detail": detail},
            "selected": serial,
            "discovering": self.discovering,
            "log_enabled": self.log_enabled,
            "progress": progress_payload,
            "pending_force": [
                {"serial": item, "nonce": self.force_nonce.get(item, 0)}
                for item in self.pending_force
            ],
            "log_title": f"本次运行日志 · {serial}" if serial else "本次运行日志",
        }

    def _publish_locked(self, event: str, data: object) -> None:
        for inbox in self.subscribers:
            inbox.put((event, data))


def create_app(desk: Desk) -> Flask:
    app = Flask(__name__)
    app.json.ensure_ascii = False
    page = files("babanongchang").joinpath("web_page.html").read_text(encoding="utf-8")

    @app.before_request
    def local_only() -> None:
        # This page can start real device actions, so a non-loopback Host is refused.
        host = (request.host or "").split(":")[0]
        if host not in {"127.0.0.1", "localhost"}:
            abort(403)

    @app.get("/")
    def home():
        return Response(page, mimetype="text/html; charset=utf-8")

    @app.get("/api/schema")
    def schema():
        return jsonify({
            "features": [
                {
                    "key": feature.key,
                    "title": feature.title,
                    "description": feature.description,
                    "fields": [
                        {
                            "key": field.key,
                            "label": field.label,
                            "default": field.default,
                            "kind": field.kind,
                            "minimum": field.minimum,
                            "maximum": field.maximum,
                            "options": list(field.options),
                            "advanced": field.advanced,
                        }
                        for field in feature.fields
                    ],
                }
                for feature in FEATURES
            ],
            "log_file": LOG_FILE_NAME,
        })

    @app.get("/api/state")
    def state():
        with desk.lock:
            return jsonify(desk._state_locked())

    @app.get("/api/events")
    def events():
        inbox, hello = desk.subscribe()

        def stream():
            try:
                yield _sse("hello", hello)
                while True:
                    event, data = inbox.get()
                    yield _sse(event, data)
            finally:
                desk.unsubscribe(inbox)

        return Response(
            stream(),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/devices/refresh")
    def refresh():
        desk.request_refresh()
        return jsonify({"ok": True})

    @app.post("/api/selection")
    def selection():
        body = _body()
        serial = body.get("serial")
        if serial is not None and not isinstance(serial, str):
            raise DeskError("设备序列号不正确")
        return jsonify(desk.select(serial))

    @app.get("/api/log")
    def read_log():
        with desk.lock:
            return jsonify({"enabled": desk.log_enabled})

    @app.post("/api/log")
    def write_log():
        body = _body()
        if not isinstance(body.get("enabled"), bool):
            raise DeskError("日志开关不正确")
        try:
            desk.set_log_enabled(body["enabled"])
        except (OSError, ValueError) as exc:
            raise DeskError(str(exc)) from exc
        return jsonify({"enabled": body["enabled"]})

    @app.get("/api/ocr")
    def read_ocr():
        try:
            return jsonify(desk.ocr_config())
        except (OSError, ValueError) as exc:
            raise DeskError(str(exc)) from exc

    @app.post("/api/ocr")
    def write_ocr():
        body = _body()
        desk.save_ocr(body.get("screenshot_interval_ms"), body.get("recognition_timeout_ms"))
        return jsonify(desk.ocr_config())

    @app.post("/api/preview")
    def preview():
        feature_key, values, serial = _job_request()
        return jsonify(desk.preview(feature_key, values, serial))

    @app.post("/api/start")
    def start():
        body = _body()
        feature_key, values, serial = _job_request(body)
        desk.start_job(
            feature_key,
            values,
            serial,
            accept_existing_output=body.get("accept_existing_output") is True,
        )
        return jsonify({"ok": True})

    @app.post("/api/stop")
    def stop():
        body = _body()
        serial = body.get("serial")
        if not isinstance(serial, str) or not serial:
            raise DeskError("请选择要停止的设备")
        desk.request_stop(serial)
        return jsonify({"ok": True})

    @app.post("/api/force")
    def force():
        body = _body()
        serial = body.get("serial")
        if not isinstance(serial, str) or not isinstance(body.get("force"), bool):
            raise DeskError("强制终止参数不正确")
        desk.answer_force(serial, body["force"])
        return jsonify({"ok": True})

    @app.errorhandler(DeskError)
    def desk_error(exc: DeskError):
        payload = {"error": str(exc)}
        if exc.code:
            payload["code"] = exc.code
        return jsonify(payload), exc.status

    return app


def run_web() -> None:
    desk = Desk(Path.cwd())
    desk.start()
    app = create_app(desk)
    url = f"http://{HOST}:{PORT}/"
    print(f"芭芭农场作业台：{url}", flush=True)
    print("只监听本机。关闭此命令时，会先请求它启动的任务安全停止。", flush=True)
    threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        app.run(host=HOST, port=PORT, threaded=True, use_reloader=False)
    except OSError as exc:
        if exc.errno in {48, 98, 10048}:
            raise SystemExit(f"无法启动本机网页：{url} 已被占用") from exc
        raise
    finally:
        desk.shutdown()


def _body() -> dict[str, object]:
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise DeskError("请求格式不正确")
    return payload


def _job_request(body: dict[str, object] | None = None) -> tuple[str, dict[str, str | bool], str]:
    payload = _body() if body is None else body
    feature_key = payload.get("feature")
    serial = payload.get("serial")
    raw = payload.get("values")
    if not isinstance(feature_key, str) or feature_key not in FEATURE_BY_KEY:
        raise DeskError("未知功能")
    if not isinstance(serial, str) or not serial:
        raise DeskError("请选择一台已授权且空闲的设备。")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise DeskError("参数格式不正确")
    values = {field.key: field.default for field in FEATURE_BY_KEY[feature_key].fields}
    for field in FEATURE_BY_KEY[feature_key].fields:
        if field.key not in raw:
            continue
        value = raw[field.key]
        if field.kind == "bool":
            if not isinstance(value, bool):
                raise DeskError(f"{field.label}必须是是或否")
            values[field.key] = value
        else:
            values[field.key] = "" if value is None else str(value)
    return feature_key, values, serial


def _sse(event: str, data: object) -> str:
    import json

    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
