from __future__ import annotations

import csv
import io
from collections import Counter
from pathlib import Path
from typing import Any

from .state import RunLedger, write_atomic

CSV_COLUMNS = [
    "instance",
    "algo",
    "run",
    "seed",
    "NV",
    "TD",
    "cost",
    "feasible",
    "violation_note",
    "elapsed_seconds",
]
TRUNCATED_MARKER = "[WATCHDOG_TRUNCATED]"
FAILED_TASK_MARKER = "[TASK_FAILED]"


def _slot_log_candidates(slot_slug: str, version_number: int | None, logs_dir: Path | None, harvest_root: Path | None) -> list[Path]:
    cands: list[Path] = []
    if logs_dir and Path(logs_dir).is_dir():
        if version_number is not None:
            cands.append(Path(logs_dir) / f"{slot_slug}_v{version_number}.log")
        cands.append(Path(logs_dir) / f"{slot_slug}.log")
    if harvest_root and Path(harvest_root).is_dir():
        cands.append(Path(harvest_root) / slot_slug / f"{slot_slug}.log")
    return cands


def _slot_log_has_marker(
    slot_slug: str,
    version_number: int | None,
    marker: str,
    logs_dir: Path | None,
    harvest_root: Path | None,
) -> bool:
    for log_file in _slot_log_candidates(slot_slug, version_number, logs_dir, harvest_root):
        if log_file.is_file():
            try:
                if marker in log_file.read_text(encoding="utf-8", errors="replace"):
                    return True
            except OSError:
                continue
    return False


def detect_truncated_slots(
    logs_dir: Path | None,
    ledger: RunLedger,
    *,
    harvest_root: Path | None = None,
) -> list[str]:
    truncated: list[str] = []
    for slot in ledger.slots:
        if slot.truncated or _slot_log_has_marker(slot.slug, slot.version_number, TRUNCATED_MARKER, logs_dir, harvest_root):
            truncated.append(slot.slug)
    return truncated


def detect_failed_task_slots(
    logs_dir: Path | None,
    ledger: RunLedger,
    *,
    harvest_root: Path | None = None,
) -> list[str]:
    failed: list[str] = []
    for slot in ledger.slots:
        if _slot_log_has_marker(slot.slug, slot.version_number, FAILED_TASK_MARKER, logs_dir, harvest_root):
            failed.append(slot.slug)
    return failed


def aggregate_run_results(
    harvest_root: Path,
    output_csv: Path,
    instances: list[str],
    *,
    expected_repeats: int = 30,
    logs_dir: Path | None = None,
    ledger: RunLedger | None = None,
) -> dict[str, Any]:
    harvest_root = Path(harvest_root)
    output_csv = Path(output_csv)
    canonical_map = {s.lower(): s for s in instances}
    inst_order = {s: i for i, s in enumerate(instances)}

    seen_keys: set[tuple[str, int | str]] = set()
    rows: list[list[Any]] = []
    counts: Counter[str] = Counter()
    feas_counts: Counter[str] = Counter()
    malformed_rows = 0

    if harvest_root.is_dir():
        for csv_path in sorted(harvest_root.rglob("runs.csv")):
            rel_parts = csv_path.relative_to(harvest_root).parts
            if any(part.startswith((".tmp_", ".bak_")) for part in rel_parts):
                continue
            with open(csv_path, "r", encoding="utf-8", errors="replace", newline="") as fh:
                reader = csv.DictReader(fh)
                for row in reader:
                    if not row or all(v is None or str(v).strip() == "" for v in row.values()):
                        continue
                    try:
                        raw_inst = str(row.get("instance") or "").strip()
                        if not raw_inst:
                            raise ValueError("missing instance")
                        inst = canonical_map.get(raw_inst.lower(), raw_inst)
                        seed_raw = row.get("seed")
                        run_raw = row.get("run")
                        if seed_raw is None or str(seed_raw).strip() == "":
                            raise ValueError("missing seed")
                        seed = int(seed_raw)
                        run_no = int(run_raw) if (run_raw is not None and str(run_raw).strip() != "") else 0
                        if run_no <= 0 and seed >= 42:
                            run_no = seed - 42 + 1
                        key: tuple[str, int | str] = (inst, run_no) if run_no > 0 else (inst, f"seed:{seed}")
                        nv = int(row["NV"])
                        td = float(row["TD"])
                        cost = float(row["cost"])
                        feas = str(row.get("feasible") or "False").strip().lower() in {"true", "1"}
                        note = str(row.get("violation_note") or "")
                        elapsed = float(row.get("elapsed_seconds") or 0.0)
                        algo = str(row.get("algo") or "PH-SHOWOA-Canonical").strip() or "PH-SHOWOA-Canonical"
                    except (KeyError, TypeError, ValueError):
                        malformed_rows += 1
                        continue
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)

                    rows.append(
                        [
                            inst,
                            algo,
                            run_no,
                            seed,
                            nv,
                            f"{td:.2f}",
                            f"{cost:.2f}",
                            str(feas),
                            note,
                            f"{elapsed:.2f}",
                        ]
                    )
                    counts[inst] += 1
                    if feas:
                        feas_counts[inst] += 1

    rows.sort(key=lambda r: (inst_order.get(str(r[0]), 999), int(r[2]), int(r[3])))
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    writer.writerows(rows)
    write_atomic(output_csv, buf.getvalue())

    complete = [inst for inst in instances if counts[inst] >= expected_repeats]
    incomplete = {inst: counts[inst] for inst in instances if counts[inst] < expected_repeats}
    total_runs = len(rows)
    feasible_runs = sum(feas_counts.values())
    feasibility_rate = (feasible_runs / total_runs) if total_runs > 0 else 0.0
    truncated_slots = detect_truncated_slots(logs_dir, ledger, harvest_root=harvest_root) if ledger else []
    failed_task_slots = detect_failed_task_slots(logs_dir, ledger, harvest_root=harvest_root) if ledger else []

    return {
        "total_runs": total_runs,
        "feasible_runs": feasible_runs,
        "feasibility_rate": feasibility_rate,
        "complete_instances": complete,
        "incomplete_instances": incomplete,
        "malformed_rows": malformed_rows,
        "truncated_slots": truncated_slots,
        "failed_task_slots": failed_task_slots,
        "output_csv": str(output_csv),
    }
