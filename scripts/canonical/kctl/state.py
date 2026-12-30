from __future__ import annotations

import contextlib
import csv
import json
import os
import re
import threading
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[1] / "kaggle_accounts.json"
_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,15}$")
_PROC_LOCK = threading.RLock()
_THREAD_LOCKS = threading.local()


@dataclass(frozen=True)
class AccountSpec:
    account: str
    owner: str
    config_dir: str
    max_concurrent: int = 5


@dataclass
class SlotTask:
    instance: str
    seed_start: int
    repeats: int
    est_sec: float


@dataclass
class SlotEntry:
    slot_id: int
    account: str
    owner: str
    slug: str
    tasks: list[SlotTask]
    est_sec: float
    version_number: int | None = None
    downloaded_version: int | None = None
    status: str = "planned"
    failure_message: str = ""
    retries: int = 0
    pushed_at: float | None = None
    truncated: bool = False


@dataclass
class RunLedger:
    run_id: str
    created_at: float
    slug_prefix: str
    pop_size: int
    max_iter: int
    workers: int
    slots: list[SlotEntry] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RunLedger":
        slots: list[SlotEntry] = []
        for s in raw.get("slots", []):
            tasks = [
                SlotTask(
                    instance=str(t["instance"]),
                    seed_start=int(t["seed_start"]),
                    repeats=int(t["repeats"]),
                    est_sec=float(t.get("est_sec", 0.0)),
                )
                for t in s.get("tasks", [])
            ]
            slots.append(
                SlotEntry(
                    slot_id=int(s["slot_id"]),
                    account=str(s["account"]),
                    owner=str(s["owner"]),
                    slug=str(s["slug"]),
                    tasks=tasks,
                    est_sec=float(s.get("est_sec", 0.0)),
                    version_number=(None if s.get("version_number") is None else int(s["version_number"])),
                    downloaded_version=(
                        None if s.get("downloaded_version") is None else int(s["downloaded_version"])
                    ),
                    status=str(s.get("status", "planned")),
                    failure_message=str(s.get("failure_message", "")),
                    retries=int(s.get("retries", 0)),
                    pushed_at=(None if s.get("pushed_at") is None else float(s["pushed_at"])),
                    truncated=bool(s.get("truncated", False)),
                )
            )
        return cls(
            run_id=str(raw["run_id"]),
            created_at=float(raw["created_at"]),
            slug_prefix=str(raw["slug_prefix"]),
            pop_size=int(raw.get("pop_size", 30)),
            max_iter=int(raw.get("max_iter", 1000)),
            workers=int(raw.get("workers", 1)),
            slots=slots,
        )


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    return json.loads(path.read_text(encoding="utf-8"))


def account_map(config: dict[str, Any]) -> dict[str, AccountSpec]:
    out: dict[str, AccountSpec] = {}
    for item in config.get("accounts", []):
        spec = AccountSpec(
            account=str(item["account"]),
            owner=str(item["owner"]),
            config_dir=str(item["config_dir"]),
            max_concurrent=int(item.get("max_concurrent", 5)),
        )
        out[spec.account] = spec
    return out


def write_atomic(dest_path: Path, text: str) -> None:
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(f".{dest_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    data = text.encode("utf-8")
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        attempts = 8 if os.name == "nt" else 1
        for i in range(attempts):
            try:
                os.replace(tmp_path, dest_path)
                break
            except PermissionError:
                if i + 1 >= attempts:
                    raise
                time.sleep(0.025 * (i + 1))
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def locked_file(lock_path: Path, timeout_sec: float = 10.0) -> Iterator[None]:
    lock_path = Path(lock_path).resolve()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    held: set[str] = getattr(_THREAD_LOCKS, "paths", None) or set()
    _THREAD_LOCKS.paths = held
    key = str(lock_path).lower()
    if key in held:
        raise RuntimeError(f"Re-entrant locked_file call on {lock_path}")
    with _PROC_LOCK:
        with open(lock_path, "a+b") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\x00")
                fh.flush()
            deadline = time.monotonic() + timeout_sec
            if os.name == "nt":
                import msvcrt

                while True:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out acquiring lock: {lock_path}") from None
                        time.sleep(0.02)
            else:
                import fcntl

                while True:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out acquiring lock: {lock_path}") from None
                        time.sleep(0.02)
            held.add(key)
            try:
                yield
            finally:
                held.discard(key)
                with contextlib.suppress(OSError):
                    if os.name == "nt":
                        import msvcrt

                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _ledger_lock_path(ledger_path: Path) -> Path:
    return Path(ledger_path).with_suffix(".lock")


def load_ledger(ledger_path: Path) -> RunLedger:
    path = Path(ledger_path)
    with locked_file(_ledger_lock_path(path)):
        raw = json.loads(path.read_text(encoding="utf-8"))
    return RunLedger.from_dict(raw)


def save_ledger(ledger_path: Path, ledger: RunLedger) -> None:
    path = Path(ledger_path)
    payload = json.dumps(ledger.to_dict(), indent=2, ensure_ascii=False)
    with locked_file(_ledger_lock_path(path)):
        write_atomic(path, payload)


def update_ledger(ledger_path: Path, mutate: Callable[[RunLedger], Any]) -> RunLedger:
    path = Path(ledger_path)
    with locked_file(_ledger_lock_path(path)):
        ledger = RunLedger.from_dict(json.loads(path.read_text(encoding="utf-8")))
        mutate(ledger)
        write_atomic(path, json.dumps(ledger.to_dict(), indent=2, ensure_ascii=False))
        return ledger


def _load_empirical_runtimes(baseline_root: Path | None) -> dict[str, float]:
    times: dict[str, list[float]] = defaultdict(list)
    if baseline_root and Path(baseline_root).is_dir():
        for csv_path in Path(baseline_root).rglob("runs.csv"):
            with contextlib.suppress(OSError, ValueError, KeyError):
                with open(csv_path, "r", encoding="utf-8") as fh:
                    reader = csv.DictReader(fh)
                    for row in reader:
                        inst = (row.get("instance") or "").strip()
                        if not inst:
                            continue
                        times[inst].append(float(row.get("elapsed_seconds", 0.0)))
    return {inst: sum(vals) / len(vals) for inst, vals in times.items() if vals}


def _chunks_for_runtime(avg_sec: float) -> list[tuple[int, int]]:
    if avg_sec > 600:
        return [(42, 6), (48, 6), (54, 6), (60, 6), (66, 6)]
    if avg_sec > 380:
        return [(42, 10), (52, 10), (62, 10)]
    if avg_sec > 100:
        return [(42, 15), (57, 15)]
    return [(42, 30)]


def build_run_ledger(
    config: dict[str, Any],
    run_id: str,
    *,
    pop_size: int = 30,
    max_iter: int = 1000,
    workers: int = 1,
    instances: list[str] | None = None,
    baseline_root: Path | None = None,
    max_slots_per_account: int = 5,
) -> RunLedger:
    clean_run_id = (run_id or "").strip().lower()
    if not _RUN_ID_RE.match(clean_run_id):
        raise ValueError(
            f"Invalid run_id {run_id!r}: use 1-16 lowercase alphanumeric or hyphen chars starting with alnum."
        )

    raw_accounts = list(config.get("accounts", []))
    if not raw_accounts:
        raise ValueError("Config contains no active accounts.")

    slot_owners: list[tuple[str, str]] = []
    for acc in raw_accounts:
        cap = max(1, min(int(acc.get("max_concurrent", 5)), int(max_slots_per_account)))
        for _ in range(cap):
            slot_owners.append((str(acc["account"]), str(acc["owner"])))

    target_instances = list(instances) if instances is not None else list(config.get("instances", []))
    if not target_instances:
        raise ValueError("No benchmark instances provided.")

    base = baseline_root
    if base is None and config.get("baseline_results_root"):
        base = Path(str(config["baseline_results_root"]))
    time_per_run = _load_empirical_runtimes(base)

    tasks: list[SlotTask] = []
    for inst in target_instances:
        avg_s = time_per_run.get(inst, 100.0)
        for s_start, reps in _chunks_for_runtime(avg_s):
            tasks.append(SlotTask(instance=inst, seed_start=s_start, repeats=reps, est_sec=avg_s * reps))

    tasks.sort(key=lambda t: t.est_sec, reverse=True)
    num_bins = min(len(slot_owners), len(tasks))
    bins: list[dict[str, Any]] = [{"id": i, "time": 0.0, "tasks": []} for i in range(num_bins)]
    for t in tasks:
        best_bin = min(bins, key=lambda b: b["time"])
        best_bin["tasks"].append(t)
        best_bin["time"] += t.est_sec

    slug_prefix = f"ph-canon-{clean_run_id}"
    slots: list[SlotEntry] = []
    for bin_idx, b in enumerate(bins):
        acc_name, owner = slot_owners[bin_idx]
        slots.append(
            SlotEntry(
                slot_id=bin_idx,
                account=acc_name,
                owner=owner,
                slug=f"{slug_prefix}-slot{bin_idx:02d}",
                tasks=b["tasks"],
                est_sec=round(b["time"], 2),
            )
        )

    total_runs = sum(t.repeats for s in slots for t in s.tasks)
    if total_runs != 30 * len(target_instances):
        raise RuntimeError(f"Expected {30 * len(target_instances)} runs, got {total_runs}.")

    return RunLedger(
        run_id=clean_run_id,
        created_at=time.time(),
        slug_prefix=slug_prefix,
        pop_size=int(pop_size),
        max_iter=int(max_iter),
        workers=int(workers),
        slots=slots,
    )
