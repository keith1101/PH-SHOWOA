from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import random
import shutil
import subprocess
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

from . import aggregate, bundle, sdk_worker, state

PROJECT_ROOT = Path(__file__).resolve().parents[3]
_TERMINAL_STATUSES = {"COMPLETE", "ERROR", "CANCEL_ACKNOWLEDGED", "CANCELLED"}
_UNRECOVERABLE_ERROR_STATUSES = {"PUSH_ERROR", "AUTH_ERROR"}
_MAX_QUEUE_RETRIES = 3


def clamp_queue_retries(retries: int, *, max_cap: int = _MAX_QUEUE_RETRIES) -> int:
    return max(0, min(max(0, int(max_cap)), int(retries)))


def build_worker_env(config_dir: str, base_env: dict[str, str] | None = None) -> dict[str, str]:
    src = os.environ if base_env is None else base_env
    env = {k: v for k, v in src.items() if not k.upper().startswith("KAGGLE_")}
    env["KAGGLE_CONFIG_DIR"] = config_dir
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _staged_dir_has_artifacts(staged: Path) -> bool:
    staged = Path(staged)
    if not staged.is_dir():
        return False
    return any(p.is_file() and p.stat().st_size > 0 for p in staged.rglob("*"))


def _replace_with_retry(src: Path, dst: Path, attempts: int = 8) -> None:
    tries = attempts if os.name == "nt" else 1
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i + 1 >= tries:
                raise
            time.sleep(0.025 * (i + 1))


def should_download_slot(slot: state.SlotEntry) -> bool:
    if slot.status.upper() != "COMPLETE" or slot.version_number is None:
        return False
    return slot.downloaded_version is None or slot.downloaded_version < slot.version_number


def _promote_staged_dir(staged: Path, dest: Path) -> None:
    staged = Path(staged)
    dest = Path(dest)
    backup: Path | None = None
    if dest.exists():
        backup = dest.with_name(f".bak_{os.getpid()}_{time.time_ns()}_{dest.name}")
        _replace_with_retry(dest, backup)
    try:
        _replace_with_retry(staged, dest)
    except Exception:
        if backup is not None and backup.exists() and not dest.exists():
            _replace_with_retry(backup, dest)
        raise
    else:
        if backup is not None and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)


def compute_gc_candidates(
    listed_kernels: list[dict[str, Any]],
    active_refs: set[str],
    managed_prefixes: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    active_low = {str(r).strip().lower() for r in active_refs if str(r).strip()}
    prefixes_low = tuple(p.strip().lower() for p in managed_prefixes if p.strip())
    deletable: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for item in listed_kernels:
        ref = sdk_worker.strip_kernel_version(str(item.get("ref", "")))
        slug = ref.split("/")[-1].lower() if "/" in ref else ref.lower()
        status = str(item.get("status", "")).upper()
        is_managed = bool(prefixes_low) and slug.startswith(prefixes_low)
        if not is_managed or ref.lower() in active_low or status not in _TERMINAL_STATUSES:
            skipped.append(item)
            continue
        deletable.append(item)
    return deletable, skipped


def invoke_account_batch(
    python_exe: str,
    account_spec: state.AccountSpec,
    calls: list[dict[str, Any]],
    *,
    timeout_sec: float = 180.0,
) -> list[dict[str, Any]]:
    env = build_worker_env(account_spec.config_dir)
    proc = subprocess.run(
        [python_exe, "-m", "scripts.canonical.kctl.sdk_worker"],
        input=json.dumps({"batch": calls}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(PROJECT_ROOT),
        env=env,
        timeout=timeout_sec,
        check=False,
    )
    stdout = (proc.stdout or "").strip()
    stderr_snip = (proc.stderr or "").strip()[:400]
    if not stdout:
        err = stderr_snip or f"worker exited with code {proc.returncode}"
        return [{"ok": False, "error": err} for _ in calls]
    last_line = stdout.splitlines()[-1]
    try:
        data = json.loads(last_line)
    except json.JSONDecodeError as exc:
        err = f"invalid worker JSON ({exc}); stderr={stderr_snip}"
        return [{"ok": False, "error": err} for _ in calls]
    if not data.get("ok") and not data.get("results"):
        err = str(data.get("error") or stderr_snip or "worker failed")
        return [{"ok": False, "error": err} for _ in calls]
    results = list(data.get("results", []))
    if len(results) < len(calls):
        results.extend({"ok": False, "error": "missing worker response item"} for _ in range(len(calls) - len(results)))
    return results[: len(calls)]


def fanout_by_account(
    config: dict[str, Any],
    grouped_calls: dict[str, list[dict[str, Any]]],
    *,
    max_workers: int = 13,
    timeout_sec: float = 180.0,
    runner: Callable[..., list[dict[str, Any]]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    acc_lookup = state.account_map(config)
    py_exe = str(config.get("python_exe", "python"))
    exec_fn = runner or invoke_account_batch
    active = {acc: calls for acc, calls in grouped_calls.items() if calls}
    if not active:
        return {}

    results: dict[str, list[dict[str, Any]]] = {}
    pool_size = max(1, min(len(active), int(max_workers)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=pool_size) as pool:
        future_map = {}
        for acc_name, calls in active.items():
            if acc_name not in acc_lookup:
                results[acc_name] = [{"ok": False, "error": f"Unknown account: {acc_name}"} for _ in calls]
                continue
            fut = pool.submit(exec_fn, py_exe, acc_lookup[acc_name], calls, timeout_sec=timeout_sec)
            future_map[fut] = (acc_name, len(calls))
        for fut, (acc_name, count) in future_map.items():
            try:
                results[acc_name] = fut.result()
            except Exception as exc:
                results[acc_name] = [{"ok": False, "error": str(exc)} for _ in range(count)]
    return results


def _parse_slot_filter(raw: str | None) -> set[int] | None:
    if not raw:
        return None
    out: set[int] = set()
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            continue
        if "-" in tok:
            lo_s, hi_s = tok.split("-", 1)
            for idx in range(int(lo_s), int(hi_s) + 1):
                out.add(idx)
        else:
            out.add(int(tok))
    return out


def _select_slots(
    ledger: state.RunLedger,
    slot_filter: set[int] | None = None,
    accounts_filter: set[str] | None = None,
) -> list[state.SlotEntry]:
    out: list[state.SlotEntry] = []
    for slot in ledger.slots:
        if slot_filter is not None and slot.slot_id not in slot_filter:
            continue
        if accounts_filter is not None and slot.account not in accounts_filter:
            continue
        out.append(slot)
    return out


def _run_dir_for_ledger(ledger_path: Path) -> Path:
    return Path(ledger_path).resolve().parent


def _resolve_instances_arg(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    items = [x.strip() for x in raw.split(",") if x.strip()]
    return items or None


def _cmd_plan(args: argparse.Namespace) -> int:
    cfg = state.load_config(Path(args.config) if args.config else None)
    ledger = state.build_run_ledger(
        cfg,
        run_id=args.run_id,
        pop_size=args.pop_size,
        max_iter=args.max_iter,
        workers=args.workers,
        instances=_resolve_instances_arg(args.instances),
        max_slots_per_account=args.max_slots_per_account,
    )
    run_dir = Path(str(cfg["runs_root"])) / ledger.run_id
    ledger_path = Path(args.ledger) if args.ledger else (run_dir / "ledger.json")
    if ledger_path.exists() and not args.overwrite:
        raise SystemExit(f"Ledger already exists: {ledger_path} (pass --overwrite to replace)")
    state.save_ledger(ledger_path, ledger)
    est_mins = [s.est_sec / 60.0 for s in ledger.slots]
    print(
        f"Planned run_id={ledger.run_id}: {len(ledger.slots)} slots, "
        f"est [{min(est_mins):.1f}m .. {max(est_mins):.1f}m] -> {ledger_path}"
    )
    return 0


def _push_selected_slots(
    cfg: dict[str, Any],
    ledger_path: Path,
    selected: list[state.SlotEntry],
    *,
    dry_run: bool = False,
    is_retry: bool = False,
) -> int:
    ledger = state.load_ledger(ledger_path)
    run_dir = _run_dir_for_ledger(ledger_path)
    staging_root = run_dir / "staging"
    watchdog = cfg.get("watchdog", {})
    drain_at = int(watchdog.get("drain_at_sec", 41700))
    max_life = int(watchdog.get("max_lifetime_sec", 42000))
    data_root = Path(str(cfg["data_root"]))
    runner_script = PROJECT_ROOT / str(cfg["runner_script"])

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    grouped_slots: dict[str, list[state.SlotEntry]] = defaultdict(list)
    built_dirs: list[Path] = []
    errors = 0

    try:
        for slot in selected:
            job_dir = staging_root / f"{slot.slug}.{os.getpid()}.{time.time_ns()}"
            stats = bundle.build_kernel_bundle(
                job_dir,
                slot,
                ledger,
                PROJECT_ROOT,
                data_root,
                runner_script,
                drain_at_sec=drain_at,
                max_lifetime_sec=max_life,
            )
            built_dirs.append(job_dir)
            print(
                f"[bundle] slot {slot.slot_id:02d} {slot.owner}/{slot.slug}: "
                f"zip={stats['zip_bytes']:,}B b64={stats['b64_bytes']:,}B "
                f"entries={stats['entry_count']} skipped_dups={stats['skipped_duplicates']}"
            )
            grouped[slot.account].append({"action": "push", "payload": {"folder": str(job_dir)}})
            grouped_slots[slot.account].append(slot)

        if dry_run:
            print(f"[dry-run] Prepared {len(selected)} script bundle(s); nothing pushed to Kaggle.")
            return 0

        res_map = fanout_by_account(cfg, grouped, timeout_sec=240.0)
        now = time.time()
        updates: dict[int, dict[str, Any]] = {}
        for acc_name, slot_list in grouped_slots.items():
            for slot, item in zip(slot_list, res_map.get(acc_name, [])):
                if item.get("ok"):
                    ver = item["result"].get("version_number")
                    updates[slot.slot_id] = {
                        "version_number": ver,
                        "status": "QUEUED",
                        "failure_message": "",
                        "pushed_at": now,
                        "truncated": False,
                    }
                    print(f"[push OK] slot {slot.slot_id:02d} {slot.owner}/{slot.slug} -> v{ver}")
                else:
                    errors += 1
                    msg = str(item.get("error", "push failed"))
                    updates[slot.slot_id] = {"status": "PUSH_ERROR", "failure_message": msg}
                    print(f"[push ERR] slot {slot.slot_id:02d} {slot.owner}/{slot.slug}: {msg}")

        def apply_updates(ldg: state.RunLedger) -> None:
            for s in ldg.slots:
                upd = updates.get(s.slot_id)
                if not upd:
                    continue
                for k, v in upd.items():
                    setattr(s, k, v)
                if is_retry:
                    s.retries += 1

        state.update_ledger(ledger_path, apply_updates)
    finally:
        for d in built_dirs:
            shutil.rmtree(d, ignore_errors=True)
        if staging_root.is_dir() and not any(staging_root.iterdir()):
            shutil.rmtree(staging_root, ignore_errors=True)

    return 1 if errors else 0


def _cmd_push(args: argparse.Namespace) -> int:
    cfg = state.load_config(Path(args.config) if args.config else None)
    ledger_path = Path(args.ledger)
    ledger = state.load_ledger(ledger_path)
    selected = _select_slots(ledger, _parse_slot_filter(args.slots), _parse_set_arg(args.accounts))
    if not selected:
        print("No matching slots.")
        return 0
    return _push_selected_slots(cfg, ledger_path, selected, dry_run=bool(args.dry_run))


def _parse_set_arg(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    items = {x.strip() for x in raw.split(",") if x.strip()}
    return items or None


def _refresh_statuses(
    cfg: dict[str, Any],
    ledger_path: Path,
    selected: list[state.SlotEntry],
) -> dict[int, dict[str, str]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    grouped_slots: dict[str, list[state.SlotEntry]] = defaultdict(list)
    for slot in selected:
        grouped[slot.account].append({"action": "status", "payload": {"kernel_ref": f"{slot.owner}/{slot.slug}"}})
        grouped_slots[slot.account].append(slot)

    res_map = fanout_by_account(cfg, grouped)
    statuses: dict[int, dict[str, str]] = {}
    for acc_name, slot_list in grouped_slots.items():
        for slot, item in zip(slot_list, res_map.get(acc_name, [])):
            if item.get("ok"):
                statuses[slot.slot_id] = dict(item["result"])
            else:
                statuses[slot.slot_id] = {"status": "UNKNOWN_ERROR", "failure_message": str(item.get("error", ""))}

    def apply_statuses(ldg: state.RunLedger) -> None:
        for s in ldg.slots:
            if s.slot_id in statuses:
                s.status = statuses[s.slot_id]["status"]
                s.failure_message = statuses[s.slot_id].get("failure_message", "")

    state.update_ledger(ledger_path, apply_statuses)
    return statuses


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = state.load_config(Path(args.config) if args.config else None)
    ledger_path = Path(args.ledger)
    ledger = state.load_ledger(ledger_path)
    selected = _select_slots(ledger, _parse_slot_filter(args.slots), _parse_set_arg(args.accounts))
    statuses = _refresh_statuses(cfg, ledger_path, selected)
    counts: dict[str, int] = defaultdict(int)
    for slot in selected:
        info = statuses[slot.slot_id]
        counts[info["status"]] += 1
        extra = f" | {info['failure_message']}" if info.get("failure_message") else ""
        trunc = " [TRUNCATED]" if slot.truncated else ""
        print(f"Slot {slot.slot_id:02d} | {slot.owner}/{slot.slug} -> {info['status']}{trunc}{extra}")
    print("Summary:", dict(sorted(counts.items())))
    return 0


def _fetch_logs(
    cfg: dict[str, Any],
    ledger_path: Path,
    selected: list[state.SlotEntry],
    *,
    wait_sec: float = 5.0,
    tail: int = 30,
    grep_pat: str = "",
    print_output: bool = True,
) -> list[str]:
    logs_dir = _run_dir_for_ledger(ledger_path) / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    grouped_slots: dict[str, list[state.SlotEntry]] = defaultdict(list)
    for slot in selected:
        ref = f"{slot.owner}/{slot.slug}"
        if slot.version_number:
            ref = f"{ref}/{slot.version_number}"
        grouped[slot.account].append({"action": "logs", "payload": {"kernel_ref": ref, "wait_sec": wait_sec}})
        grouped_slots[slot.account].append(slot)

    res_map = fanout_by_account(cfg, grouped, timeout_sec=max(120.0, wait_sec * 10 + 60.0))
    truncated_slugs: list[str] = []
    import re

    pat = None
    if grep_pat:
        try:
            pat = re.compile(grep_pat, re.IGNORECASE)
        except re.error:
            pat = re.compile(re.escape(grep_pat), re.IGNORECASE)

    for acc_name, slot_list in grouped_slots.items():
        for slot, item in zip(slot_list, res_map.get(acc_name, [])):
            if not item.get("ok"):
                if print_output:
                    print(f"[logs ERR] slot {slot.slot_id:02d} {slot.slug}: {item.get('error')}")
                continue
            res = item["result"]
            raw_log = str(res.get("raw_log", ""))
            eof = bool(res.get("eof", False))
            cache_file = (
                logs_dir / f"{slot.slug}_v{slot.version_number}.log"
                if slot.version_number is not None
                else logs_dir / f"{slot.slug}.log"
            )
            if eof:
                state.write_atomic(cache_file, raw_log)
            elif raw_log:
                prev = cache_file.read_text(encoding="utf-8", errors="replace") if cache_file.is_file() else ""
                merged = sdk_worker.merge_sse_log_snapshot(prev, raw_log)
                if merged != prev:
                    state.write_atomic(cache_file, merged)
            full_txt = cache_file.read_text(encoding="utf-8", errors="replace") if cache_file.is_file() else raw_log
            if aggregate.TRUNCATED_MARKER in full_txt:
                truncated_slugs.append(slot.slug)
            if print_output:
                cleaned = sdk_worker.clean_log_text(full_txt)
                lines = cleaned.splitlines()
                if pat is not None:
                    lines = [ln for ln in lines if pat.search(ln)]
                print(f"=== Slot {slot.slot_id:02d} ({slot.slug}, status={res.get('status')}) ===")
                for ln in lines[-max(1, int(tail)) :]:
                    print("  " + ln)

    if truncated_slugs:
        tset = set(truncated_slugs)

        def mark_trunc(ldg: state.RunLedger) -> None:
            for s in ldg.slots:
                if s.slug in tset:
                    s.truncated = True

        state.update_ledger(ledger_path, mark_trunc)
    return truncated_slugs


def _cmd_logs(args: argparse.Namespace) -> int:
    cfg = state.load_config(Path(args.config) if args.config else None)
    ledger_path = Path(args.ledger)
    ledger = state.load_ledger(ledger_path)
    selected = _select_slots(ledger, _parse_slot_filter(args.slots), _parse_set_arg(args.accounts))
    _fetch_logs(cfg, ledger_path, selected, wait_sec=args.wait_sec, tail=args.tail, grep_pat=args.grep)
    return 0


def _harvest_once(
    cfg: dict[str, Any],
    ledger_path: Path,
    selected: list[state.SlotEntry],
    *,
    output_csv: Path | None = None,
    download_only: bool = False,
    aggregate_only: bool = False,
    refresh: bool = True,
) -> dict[str, Any]:
    run_dir = _run_dir_for_ledger(ledger_path)
    harvest_root = run_dir / "harvest"
    logs_dir = run_dir / "logs"
    target_csv = output_csv or (run_dir / "results.csv")

    if not aggregate_only:
        if refresh:
            _refresh_statuses(cfg, ledger_path, selected)
        ledger = state.load_ledger(ledger_path)
        selected_ids = {s.slot_id for s in selected}
        to_download = [s for s in ledger.slots if s.slot_id in selected_ids and should_download_slot(s)]
        if to_download:
            grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
            grouped_slots: dict[str, list[state.SlotEntry]] = defaultdict(list)
            staged_map: dict[int, tuple[Path, Path]] = {}
            for slot in to_download:
                staged = harvest_root / f".tmp_{slot.slug}_v{slot.version_number}_{os.getpid()}"
                dest = harvest_root / slot.slug
                shutil.rmtree(staged, ignore_errors=True)
                staged.mkdir(parents=True, exist_ok=True)
                staged_map[slot.slot_id] = (staged, dest)
                grouped[slot.account].append(
                    {
                        "action": "output",
                        "payload": {
                            "kernel_ref": f"{slot.owner}/{slot.slug}/{slot.version_number}",
                            "dest_dir": str(staged),
                            "force": True,
                        },
                    }
                )
                grouped_slots[slot.account].append(slot)

            res_map = fanout_by_account(cfg, grouped, timeout_sec=300.0)
            done_versions: dict[int, int] = {}
            for acc_name, slot_list in grouped_slots.items():
                for slot, item in zip(slot_list, res_map.get(acc_name, [])):
                    staged, dest = staged_map[slot.slot_id]
                    if item.get("ok") and _staged_dir_has_artifacts(staged):
                        if slot.version_number is None:
                            shutil.rmtree(staged, ignore_errors=True)
                            continue
                        _promote_staged_dir(staged, dest)
                        done_versions[slot.slot_id] = slot.version_number
                        print(f"[harvest OK] slot {slot.slot_id:02d} {slot.slug} v{slot.version_number}")
                    else:
                        shutil.rmtree(staged, ignore_errors=True)
                        err_msg = item.get("error") if not item.get("ok") else "empty output directory"
                        print(f"[harvest ERR] slot {slot.slot_id:02d} {slot.slug}: {err_msg}")

            if done_versions:

                def mark_dl(ldg: state.RunLedger) -> None:
                    for s in ldg.slots:
                        if s.slot_id in done_versions:
                            s.downloaded_version = done_versions[s.slot_id]

                state.update_ledger(ledger_path, mark_dl)

    ledger = state.load_ledger(ledger_path)
    if download_only:
        return {"downloaded_slots": sum(1 for s in ledger.slots if s.downloaded_version is not None)}
    instances = list(dict.fromkeys(t.instance for s in ledger.slots for t in s.tasks))
    summary = aggregate.aggregate_run_results(
        harvest_root,
        target_csv,
        instances,
        expected_repeats=30,
        logs_dir=logs_dir,
        ledger=ledger,
    )
    print(
        f"[aggregate] runs={summary['total_runs']} feasible={summary['feasible_runs']} "
        f"({summary['feasibility_rate'] * 100:.2f}%) complete={len(summary['complete_instances'])}/{len(instances)} "
        f"malformed={summary['malformed_rows']} truncated={summary['truncated_slots']} "
        f"failed_tasks={summary['failed_task_slots']} -> {summary['output_csv']}"
    )
    return summary


def _cmd_harvest(args: argparse.Namespace) -> int:
    cfg = state.load_config(Path(args.config) if args.config else None)
    ledger_path = Path(args.ledger)
    ledger = state.load_ledger(ledger_path)
    selected = _select_slots(ledger, _parse_slot_filter(args.slots), _parse_set_arg(args.accounts))
    out_csv = Path(args.output_csv) if args.output_csv else None
    _harvest_once(
        cfg,
        ledger_path,
        selected,
        output_csv=out_csv,
        download_only=bool(args.download_only),
        aggregate_only=bool(args.aggregate_only),
    )
    return 0


def _delete_slots(
    cfg: dict[str, Any],
    slots: list[state.SlotEntry],
    *,
    apply: bool,
) -> set[int]:
    if not apply:
        for slot in slots:
            print(f"[dry-run] Would delete {slot.owner}/{slot.slug} (status={slot.status})")
        return set()
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    grouped_slots: dict[str, list[state.SlotEntry]] = defaultdict(list)
    for slot in slots:
        grouped[slot.account].append({"action": "delete", "payload": {"kernel_ref": f"{slot.owner}/{slot.slug}"}})
        grouped_slots[slot.account].append(slot)
    res_map = fanout_by_account(cfg, grouped)
    deleted_ids: set[int] = set()
    for acc_name, slot_list in grouped_slots.items():
        for slot, item in zip(slot_list, res_map.get(acc_name, [])):
            if item.get("ok"):
                deleted_ids.add(slot.slot_id)
                print(f"[deleted] {slot.owner}/{slot.slug}")
            else:
                print(f"[delete ERR] {slot.owner}/{slot.slug}: {item.get('error')}")
    return deleted_ids


def _retry_stalled_queued_slots(
    cfg: dict[str, Any],
    ledger_path: Path,
    *,
    queue_timeout: float,
    max_retries: int,
) -> int:
    if queue_timeout <= 0 or max_retries <= 0:
        return 0
    ledger = state.load_ledger(ledger_path)
    now = time.time()
    candidates = [
        s
        for s in ledger.slots
        if s.status == "QUEUED"
        and s.pushed_at is not None
        and (now - s.pushed_at) >= queue_timeout
        and s.retries < max_retries
    ]
    if not candidates:
        return 0
    # Re-check status immediately before deleting so newly RUNNING slots are never killed
    latest = _refresh_statuses(cfg, ledger_path, candidates)
    still_queued = [s for s in candidates if latest.get(s.slot_id, {}).get("status") == "QUEUED"]
    if not still_queued:
        return 0
    print(f"[queue-retry] Deleting {len(still_queued)} stalled QUEUED slot(s)...")
    deleted_ids = _delete_slots(cfg, still_queued, apply=True)
    repush = [s for s in still_queued if s.slot_id in deleted_ids]
    if not repush:
        return 0
    time.sleep(2.0 + random.uniform(0.0, 2.0))
    _push_selected_slots(cfg, ledger_path, repush, dry_run=False, is_retry=True)
    return len(repush)


def _cmd_stop(args: argparse.Namespace) -> int:
    cfg = state.load_config(Path(args.config) if args.config else None)
    ledger_path = Path(args.ledger)
    ledger = state.load_ledger(ledger_path)
    selected = _select_slots(ledger, _parse_slot_filter(args.slots), _parse_set_arg(args.accounts))
    if not args.include_complete:
        kept: list[state.SlotEntry] = []
        for s in selected:
            if s.status == "COMPLETE" and (s.downloaded_version is None or (s.version_number is not None and s.downloaded_version < s.version_number)):
                print(f"[stop skip] slot {s.slot_id:02d} {s.slug} is COMPLETE and un-harvested (pass --include-complete to delete)")
                continue
            kept.append(s)
        selected = kept
    deleted_ids = _delete_slots(cfg, selected, apply=bool(args.apply))
    if args.apply and deleted_ids:

        def mark_cancelled(ldg: state.RunLedger) -> None:
            for s in ldg.slots:
                if s.slot_id in deleted_ids:
                    s.status = "CANCELLED"

        state.update_ledger(ledger_path, mark_cancelled)
    if args.apply and len(deleted_ids) < len(selected):
        return 1
    return 0


def _cmd_watch(args: argparse.Namespace) -> int:
    cfg = state.load_config(Path(args.config) if args.config else None)
    q_cfg = cfg.get("queue", {})
    q_timeout = args.queue_timeout if args.queue_timeout is not None else int(q_cfg.get("default_timeout_sec", 0))
    q_retries_raw = args.queue_retries if args.queue_retries is not None else int(q_cfg.get("default_retries", 0))
    max_retries = clamp_queue_retries(q_retries_raw, max_cap=int(q_cfg.get("max_retries", _MAX_QUEUE_RETRIES)))

    ledger_path = Path(args.ledger)
    out_csv = Path(args.output_csv) if args.output_csv else None
    poll = 0
    stuck_error_polls = 0
    while True:
        poll += 1
        ledger = state.load_ledger(ledger_path)
        statuses = _refresh_statuses(cfg, ledger_path, ledger.slots)
        ledger = state.load_ledger(ledger_path)

        running = [s for s in ledger.slots if statuses.get(s.slot_id, {}).get("status") == "RUNNING"]
        if running:
            _fetch_logs(cfg, ledger_path, running, wait_sec=args.wait_sec, tail=2, print_output=False)

        if q_timeout > 0 and max_retries > 0:
            _retry_stalled_queued_slots(cfg, ledger_path, queue_timeout=q_timeout, max_retries=max_retries)

        _harvest_once(cfg, ledger_path, ledger.slots, output_csv=out_csv, refresh=False)
        ledger = state.load_ledger(ledger_path)
        non_terminal = [s for s in ledger.slots if s.status not in _TERMINAL_STATUSES]
        if not non_terminal:
            print("All slots reached terminal state.")
            return 0
        if all(s.status in _UNRECOVERABLE_ERROR_STATUSES for s in non_terminal):
            stuck_error_polls += 1
            if stuck_error_polls >= 3:
                print(f"Stopping watch: {len(non_terminal)} slot(s) stuck in unrecoverable error state.")
                return 1
        else:
            stuck_error_polls = 0
        if args.max_polls is not None and poll >= args.max_polls:
            print(f"Reached max_polls={args.max_polls}.")
            return 0
        time.sleep(max(1.0, args.interval_min * 60.0))


def _cmd_gc(args: argparse.Namespace) -> int:
    if args.apply and not args.ledger and not args.all_runs:
        raise SystemExit("Refusing `gc --apply` without --ledger <path> (repeatable) or explicit --all-runs.")

    cfg = state.load_config(Path(args.config) if args.config else None)
    accounts_filter = _parse_set_arg(args.accounts)
    acc_lookup = state.account_map(cfg)
    target_accounts = [a for a in acc_lookup if accounts_filter is None or a in accounts_filter]
    managed_prefixes = list(cfg.get("managed_slug_prefixes", ["ph-canon-"]))

    active_refs: set[str] = set()
    for lp in args.ledger or []:
        ldg = state.load_ledger(Path(lp))
        for s in ldg.slots:
            active_refs.add(f"{s.owner}/{s.slug}")

    list_calls = {acc: [{"action": "list_mine", "payload": {}}] for acc in target_accounts}
    list_res = fanout_by_account(cfg, list_calls)
    errors = 0

    raw_matched: dict[str, list[dict[str, str]]] = defaultdict(list)
    for acc in target_accounts:
        for item in list_res.get(acc, []):
            if not item.get("ok"):
                errors += 1
                print(f"[gc ERR] {acc}: {item.get('error')}")
                continue
            for k in item["result"].get("kernels", []):
                ref = sdk_worker.strip_kernel_version(str(k.get("ref", "")))
                slug = ref.split("/")[-1].lower() if "/" in ref else ref.lower()
                if any(slug.startswith(p.lower()) for p in managed_prefixes):
                    raw_matched[acc].append({"ref": ref, "title": str(k.get("title", "")), "status": str(k.get("status", ""))})

    status_calls = {
        acc: [{"action": "status", "payload": {"kernel_ref": k["ref"]}} for k in kernels]
        for acc, kernels in raw_matched.items()
        if kernels
    }
    status_res = fanout_by_account(cfg, status_calls) if status_calls else {}

    total_deletable = 0
    delete_calls: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for acc, kernels in raw_matched.items():
        enriched: list[dict[str, Any]] = []
        for k, s_item in zip(kernels, status_res.get(acc, [])):
            if not s_item.get("ok"):
                errors += 1
            st = s_item["result"]["status"] if s_item.get("ok") else "UNKNOWN_ERROR"
            enriched.append({**k, "status": st})
        deletable, skipped = compute_gc_candidates(enriched, active_refs, managed_prefixes)
        for k in skipped:
            print(f"[gc keep] {acc} | {k['ref']} (status={k['status']})")
        for k in deletable:
            total_deletable += 1
            if args.apply:
                delete_calls[acc].append({"action": "delete", "payload": {"kernel_ref": k["ref"]}})
                print(f"[gc delete] {acc} | {k['ref']} (status={k['status']})")
            else:
                print(f"[gc dry-run] {acc} | would delete {k['ref']} (status={k['status']})")

    if args.apply and delete_calls:
        del_res = fanout_by_account(cfg, delete_calls)
        for acc, items in del_res.items():
            for item in items:
                if not item.get("ok"):
                    errors += 1
                    print(f"[gc ERR] {acc}: {item.get('error')}")
    print(f"GC summary: candidates={total_deletable} applied={bool(args.apply)} errors={errors}")
    return 1 if errors else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Multi-account Kaggle canonical batch orchestrator")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="Compute LPT allocation and freeze ledger.json")
    p_plan.add_argument("--run-id", required=True)
    p_plan.add_argument("--instances", default=None)
    p_plan.add_argument("--pop-size", type=int, default=30)
    p_plan.add_argument("--max-iter", type=int, default=1000)
    p_plan.add_argument("--workers", type=int, default=1)
    p_plan.add_argument("--max-slots-per-account", type=int, default=5)
    p_plan.add_argument("--ledger", default=None)
    p_plan.add_argument("--overwrite", action="store_true")
    p_plan.add_argument("--config", default=None)
    p_plan.set_defaults(func=_cmd_plan)

    p_push = sub.add_parser("push", help="Build deduplicated /tmp script bundles and push")
    p_push.add_argument("--ledger", required=True)
    p_push.add_argument("--slots", default=None)
    p_push.add_argument("--accounts", default=None)
    p_push.add_argument("--dry-run", action="store_true")
    p_push.add_argument("--config", default=None)
    p_push.set_defaults(func=_cmd_push)

    p_status = sub.add_parser("status", help="Poll Kaggle kernel statuses across accounts")
    p_status.add_argument("--ledger", required=True)
    p_status.add_argument("--slots", default=None)
    p_status.add_argument("--accounts", default=None)
    p_status.add_argument("--config", default=None)
    p_status.set_defaults(func=_cmd_status)

    p_logs = sub.add_parser("logs", help="Read bounded Host SSE live logs")
    p_logs.add_argument("--ledger", required=True)
    p_logs.add_argument("--slots", default=None)
    p_logs.add_argument("--accounts", default=None)
    p_logs.add_argument("--wait-sec", type=float, default=5.0)
    p_logs.add_argument("--tail", type=int, default=40)
    p_logs.add_argument("--grep", default="")
    p_logs.add_argument("--config", default=None)
    p_logs.set_defaults(func=_cmd_logs)

    p_harvest = sub.add_parser("harvest", help="Download completed versions and aggregate runs.csv")
    p_harvest.add_argument("--ledger", required=True)
    p_harvest.add_argument("--slots", default=None)
    p_harvest.add_argument("--accounts", default=None)
    p_harvest.add_argument("--output-csv", default=None)
    p_harvest_grp = p_harvest.add_mutually_exclusive_group()
    p_harvest_grp.add_argument("--download-only", action="store_true")
    p_harvest_grp.add_argument("--aggregate-only", action="store_true")
    p_harvest.add_argument("--config", default=None)
    p_harvest.set_defaults(func=_cmd_harvest)

    p_watch = sub.add_parser("watch", help="Poll status, live logs, retry stalled queue, and harvest")
    p_watch.add_argument("--ledger", required=True)
    p_watch.add_argument("--interval-min", type=float, default=15.0)
    p_watch.add_argument("--max-polls", type=int, default=None)
    p_watch.add_argument("--wait-sec", type=float, default=4.0)
    p_watch.add_argument("--queue-timeout", type=int, default=None)
    p_watch.add_argument("--queue-retries", type=int, default=None)
    p_watch.add_argument("--output-csv", default=None)
    p_watch.add_argument("--config", default=None)
    p_watch.set_defaults(func=_cmd_watch)

    p_stop = sub.add_parser("stop", help="Delete run-scoped kernels (dry-run by default)")
    p_stop.add_argument("--ledger", required=True)
    p_stop.add_argument("--slots", default=None)
    p_stop.add_argument("--accounts", default=None)
    p_stop.add_argument("--include-complete", action="store_true")
    p_stop.add_argument("--apply", action="store_true")
    p_stop.add_argument("--config", default=None)
    p_stop.set_defaults(func=_cmd_stop)

    p_gc = sub.add_parser("gc", help="Clean stale managed kernels (dry-run by default)")
    p_gc.add_argument("--ledger", action="append", default=None)
    p_gc.add_argument("--all-runs", action="store_true")
    p_gc.add_argument("--accounts", default=None)
    p_gc.add_argument("--apply", action="store_true")
    p_gc.add_argument("--config", default=None)
    p_gc.set_defaults(func=_cmd_gc)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
