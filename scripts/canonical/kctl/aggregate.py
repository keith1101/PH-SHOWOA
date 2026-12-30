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


def detect_truncated_slots(logs_dir: Path, ledger: RunLedger) -> list[str]:
    logs_dir = Path(logs_dir)
    if not logs_dir.is_dir():
        return []
    truncated: list[str] = []
    for slot in ledger.slots:
        log_file = logs_dir / f"{slot.slug}.log"
        if slot.truncated:
            truncated.append(slot.slug)
            continue
        if log_file.is_file():
            try:
                if TRUNCATED_MARKER in log_file.read_text(encoding="utf-8", errors="replace"):
                    truncated.append(slot.slug)
            except OSError:
                continue
    return truncated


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

    seen_keys: set[tuple[str, int]] = set()
    rows: list[list[Any]] = []
    counts: Counter[str] = Counter()
    feas_counts: Counter[str] = Counter()

    if harvest_root.is_dir():
        for csv_path in sorted(harvest_root.rglob("runs.csv")):
            if any(part.startswith(".tmp_") for part in csv_path.parts):
                continue
            with open(csv_path, "r", encoding="utf-8") as fh:
                reader = csv.DictReader(fh)
                for row in reader:
                    raw_inst = (row.get("instance") or "").strip()
                    inst = canonical_map.get(raw_inst.lower(), raw_inst)
                    seed = int(row.get("seed", 0))
                    run_no = int(row.get("run", 0))
                    if run_no <= 0 and seed >= 42:
                        run_no = seed - 42 + 1
                    key = (inst, run_no)
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)

                    nv = int(row.get("NV", 0))
                    td = float(row.get("TD", 0.0))
                    cost = float(row.get("cost", 0.0))
                    feas = (row.get("feasible") or "False").strip().lower() in {"true", "1"}
                    note = row.get("violation_note") or ""
                    elapsed = float(row.get("elapsed_seconds", 0.0))
                    algo = (row.get("algo") or "PH-SHOWOA-Canonical").strip() or "PH-SHOWOA-Canonical"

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

    rows.sort(key=lambda r: (inst_order.get(str(r[0]), 999), int(r[2])))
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
    truncated_slots = detect_truncated_slots(logs_dir, ledger) if (logs_dir and ledger) else []

    return {
        "total_runs": total_runs,
        "feasible_runs": feasible_runs,
        "feasibility_rate": feasibility_rate,
        "complete_instances": complete,
        "incomplete_instances": incomplete,
        "truncated_slots": truncated_slots,
        "output_csv": str(output_csv),
    }
