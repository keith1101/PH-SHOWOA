from __future__ import annotations

import contextlib
import json
import queue
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[@-~]")
_TERMINAL_STATUSES = {"COMPLETE", "ERROR", "CANCEL_ACKNOWLEDGED", "CANCELLED"}
_NON_STREAM_STATUSES = {"NOT_CREATED_YET", "QUEUED", "AUTH_ERROR", "UNKNOWN_ERROR"}
_MAX_LIST_PAGES = 50


def strip_kernel_version(kernel_ref: str) -> str:
    parts = [p for p in str(kernel_ref or "").strip().split("/") if p]
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return str(kernel_ref or "").strip()


@contextlib.contextmanager
def protect_stdout():
    with contextlib.redirect_stdout(sys.stderr):
        yield


def get_authenticated_api() -> Any:
    with protect_stdout():
        from kaggle.api.kaggle_api_extended import KaggleApi

        api = KaggleApi()
        api.authenticate()
        return api


def validate_push_response(push_resp: Any) -> int | None:
    push_err = getattr(push_resp, "error", None)
    if push_err:
        raise RuntimeError(f"Kaggle kernels_push failed: {push_err}")

    bad_sources: list[str] = []
    for attr in (
        "invalid_competition_sources",
        "invalid_dataset_sources",
        "invalid_model_sources",
        "invalid_kernel_sources",
        "invalid_tags",
    ):
        vals = getattr(push_resp, attr, None) or []
        if vals:
            bad_sources.append(f"{attr}={vals}")
    if bad_sources:
        raise RuntimeError("Kaggle kernels_push rejected sources: " + "; ".join(bad_sources))

    ver = getattr(push_resp, "version_number", None)
    if ver is None:
        return None
    try:
        return int(ver)
    except (TypeError, ValueError):
        return None


def normalize_status(api: Any, kernel_ref: str) -> dict[str, str]:
    target = strip_kernel_version(kernel_ref)
    try:
        with protect_stdout():
            resp = api.kernels_status(target)
        raw_status = getattr(resp, "status", resp)
        name = getattr(raw_status, "name", str(raw_status)).split(".")[-1].upper()
        failure = getattr(resp, "failure_message", "") or ""
        return {"status": name, "failure_message": str(failure)}
    except Exception as exc:
        msg = str(exc)
        low = msg.lower()
        if any(tok in low for tok in ("401", "403", "forbidden", "unauthorized", "permission", "cannot access kernel")):
            return {"status": "AUTH_ERROR", "failure_message": msg[:400]}
        if any(tok in low for tok in ("404", "not found", "not_found")):
            return {"status": "NOT_CREATED_YET", "failure_message": ""}
        return {"status": "UNKNOWN_ERROR", "failure_message": msg[:400]}


def clean_log_text(text: str) -> str:
    text = text.replace("\r\n", "\n")
    out: list[str] = []
    for raw in text.split("\n"):
        if "\r" in raw:
            segs = [s for s in raw.split("\r") if s != ""]
            raw = segs[-1] if segs else ""
        out.append(_ANSI_RE.sub("", raw))
    return "\n".join(out)


def _extract_event_text(ev: Any) -> str:
    if ev is None:
        return ""
    if isinstance(ev, str):
        raw = ev
    elif isinstance(ev, dict):
        data = ev.get("data")
        raw = "" if data is None else str(data)
    else:
        raw = str(ev)

    stripped = raw.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict) and "data" in parsed:
                return "" if parsed["data"] is None else str(parsed["data"])
        except Exception:
            pass
    return raw


def _close_stream_resources(stream_iter: Any, reader_alive: bool) -> None:
    frame = getattr(stream_iter, "gi_frame", None)
    if frame is not None:
        for name, obj in list(frame.f_locals.items()):
            if obj is stream_iter:
                continue
            if name in {"response", "resp"} or hasattr(obj, "raw"):
                close_resp = getattr(obj, "close", None)
                if callable(close_resp):
                    with contextlib.suppress(Exception):
                        close_resp()
    is_running_gen = bool(getattr(stream_iter, "gi_running", False))
    if not is_running_gen or not reader_alive:
        close_fn = getattr(stream_iter, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                close_fn()


def collect_stream_window(
    stream_iter: Any,
    wait_sec: float = 5.0,
    idle_break_sec: float = 1.2,
) -> tuple[str, bool]:
    q: queue.Queue[tuple[str, Any]] = queue.Queue()
    stop_flag = threading.Event()

    def _reader() -> None:
        try:
            for item in stream_iter:
                if stop_flag.is_set():
                    break
                q.put(("item", item))
            q.put(("eof", None))
        except Exception as exc:
            q.put(("err", exc))

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()

    chunks: list[str] = []
    reached_eof = False
    deadline = time.monotonic() + max(0.5, float(wait_sec))
    try:
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            timeout = min(rem, idle_break_sec if chunks else rem)
            try:
                kind, payload = q.get(timeout=max(0.05, timeout))
            except queue.Empty:
                if chunks:
                    break
                continue
            if kind == "eof":
                reached_eof = True
                break
            if kind == "err":
                if not chunks:
                    raise payload
                break
            chunks.append(_extract_event_text(payload))
    finally:
        stop_flag.set()
        _close_stream_resources(stream_iter, reader_alive=thread.is_alive())
        thread.join(timeout=0.05)
        if not thread.is_alive():
            _close_stream_resources(stream_iter, reader_alive=False)

    return "".join(chunks), reached_eof


def merge_sse_log_snapshot(existing: str, incoming: str) -> str:
    if not incoming:
        return existing
    if not existing or incoming.startswith(existing):
        return incoming
    if existing.endswith(incoming):
        return existing

    max_overlap = min(len(existing), len(incoming), 262144)
    tail = existing[-max_overlap:]
    seed = incoming[: min(8, len(incoming))]
    pos = tail.find(seed)
    while pos != -1:
        overlap = len(tail) - pos
        if incoming.startswith(tail[pos:]):
            return existing + incoming[overlap:]
        pos = tail.find(seed, pos + 1)
    for overlap in range(min(len(seed) - 1, len(tail)), 0, -1):
        if tail.endswith(incoming[:overlap]):
            return existing + incoming[overlap:]
    return existing + incoming


def download_outputs_paginated(
    api: Any,
    kernel_ref: str,
    dest_dir: Path,
    *,
    force: bool = True,
    page_size: int = 50,
) -> list[str]:
    target = str(kernel_ref or "").strip()
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    collected: list[str] = []
    seen_tokens: set[str] = set()
    page_token: str | None = None

    while True:
        with protect_stdout():
            resp = api.kernels_output(
                target,
                str(dest_dir),
                force=force,
                quiet=True,
                page_token=page_token,
                page_size=page_size,
            )
        if isinstance(resp, tuple) and len(resp) == 2:
            files, next_token = resp
        else:
            files, next_token = list(resp or []), ""
        for item in files or []:
            collected.append(str(item))
        tok = str(next_token or "").strip()
        if not tok or tok in seen_tokens:
            break
        seen_tokens.add(tok)
        page_token = tok
    return collected


def _list_mine_kernels(api: Any) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for page in range(1, _MAX_LIST_PAGES + 1):
        with protect_stdout():
            rows = api.kernels_list(mine=True, page=page, page_size=100) or []
        if not rows:
            break
        for row in rows:
            if row is None:
                continue
            ref = str(getattr(row, "ref", "") or "").strip()
            if not ref or ref in seen:
                continue
            seen.add(ref)
            title = str(getattr(row, "title", "") or "")
            raw_status = getattr(row, "status", "")
            status = (
                getattr(raw_status, "name", str(raw_status)).split(".")[-1].upper()
                if raw_status
                else ""
            )
            out.append({"ref": ref, "title": title, "status": status})
    return out


def run_worker_action(
    action: str,
    payload: dict[str, Any],
    api_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    api = (api_factory or get_authenticated_api)()
    if action == "push":
        folder = str(payload["folder"])
        with protect_stdout():
            push_resp = api.kernels_push(folder)
        return {"version_number": validate_push_response(push_resp)}

    if action == "status":
        return normalize_status(api, str(payload["kernel_ref"]))

    if action == "logs":
        kernel_ref = str(payload["kernel_ref"])
        wait_sec = float(payload.get("wait_sec", 5.0))
        status_info = normalize_status(api, kernel_ref)
        raw_log = ""
        eof = False
        if status_info["status"] not in _NON_STREAM_STATUSES:
            with protect_stdout():
                gen = api.kernels_logs_stream(kernel_ref)
                raw_log, eof = collect_stream_window(gen, wait_sec=wait_sec)
            if not raw_log and status_info["status"] in _TERMINAL_STATUSES:
                with protect_stdout():
                    raw_log = api.kernels_logs(kernel_ref) or ""
                    eof = True
        return {
            "status": status_info["status"],
            "failure_message": status_info["failure_message"],
            "raw_log": raw_log,
            "eof": eof,
        }

    if action == "output":
        files = download_outputs_paginated(
            api,
            str(payload["kernel_ref"]),
            Path(str(payload["dest_dir"])),
            force=bool(payload.get("force", True)),
            page_size=int(payload.get("page_size", 50)),
        )
        return {"files": files}

    if action == "delete":
        target = strip_kernel_version(str(payload["kernel_ref"]))
        with protect_stdout():
            api.kernels_delete(target, no_confirm=True)
        return {"deleted": target}

    if action == "list_mine":
        return {"kernels": _list_mine_kernels(api)}

    raise ValueError(f"Unsupported sdk_worker action: {action!r}")


def main() -> int:
    real_stdout = sys.stdout
    try:
        req = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as exc:
        real_stdout.write(json.dumps({"ok": False, "error": f"Invalid JSON request: {exc}"}) + "\n")
        return 1
    if not isinstance(req, dict):
        real_stdout.write(json.dumps({"ok": False, "error": "Request JSON must be an object"}) + "\n")
        return 1

    try:
        api = get_authenticated_api()
    except (Exception, SystemExit) as exc:
        err = {"ok": False, "error": f"Kaggle auth failed: {exc}"}
        if "batch" in req:
            real_stdout.write(json.dumps({"ok": False, "error": err["error"], "results": []}) + "\n")
        else:
            real_stdout.write(json.dumps(err) + "\n")
        return 1

    if "batch" in req:
        results: list[dict[str, Any]] = []
        for item in req["batch"]:
            try:
                res = run_worker_action(str(item["action"]), dict(item.get("payload", {})), api_factory=lambda a=api: a)
                results.append({"ok": True, "result": res})
            except Exception as exc:
                results.append({"ok": False, "error": str(exc)})
        real_stdout.write(json.dumps({"ok": True, "results": results}) + "\n")
        return 0

    try:
        res = run_worker_action(str(req["action"]), dict(req.get("payload", {})), api_factory=lambda a=api: a)
        real_stdout.write(json.dumps({"ok": True, "result": res}) + "\n")
        return 0
    except Exception as exc:
        real_stdout.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
