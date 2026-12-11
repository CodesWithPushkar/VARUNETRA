"""Queue producer: pushes Sentinel-1 target jobs onto varunetra:queue:download."""
from __future__ import annotations

import argparse
import csv
import logging
import sys
from pathlib import Path
from typing import Dict, List, Optional

from dotenv import load_dotenv

PIPELINE_DIR = Path(__file__).resolve().parents[2]
if str(PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINE_DIR))

from src.queue.broker import BaseBroker, create_broker
from src.queue.contracts import QUEUE_DOWNLOAD, JobMessage

log = logging.getLogger("varunetra.producer")
REQUIRED_COLUMNS = {"location_name", "min_lon", "min_lat", "max_lon", "max_lat", "start_date", "end_date"}


def enqueue_targets(targets: List[Dict[str, str]], broker: BaseBroker) -> List[JobMessage]:
    """Validate target rows and enqueue one download job per row."""
    jobs: List[JobMessage] = []
    for row_idx, target in enumerate(targets, start=1):
        cleaned = {k: (target.get(k) or "").strip() for k in REQUIRED_COLUMNS}
        missing = [k for k, v in cleaned.items() if not v]
        if missing:
            raise ValueError(f"Target row {row_idx} missing fields: {', '.join(sorted(missing))}")

        idem_key = f"download:{cleaned['location_name']}:{cleaned['start_date']}:{cleaned['end_date']}"
        job = JobMessage(
            job_type="download_sar",
            idempotency_key=idem_key,
            payload={
                "location_name": cleaned["location_name"],
                "bbox": f"{cleaned['min_lon']},{cleaned['min_lat']},{cleaned['max_lon']},{cleaned['max_lat']}",
                "start_date": cleaned["start_date"],
                "end_date": cleaned["end_date"],
            },
        )
        broker.enqueue(QUEUE_DOWNLOAD, job)
        jobs.append(job)
        log.info("Enqueued download job %s for %s -> %s", job.job_id, cleaned["location_name"], QUEUE_DOWNLOAD)
    return jobs


def read_targets_csv(csv_path: Path) -> List[Dict[str, str]]:
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        cols = set(reader.fieldnames or [])
        if not REQUIRED_COLUMNS.issubset(cols):
            raise ValueError(f"CSV missing columns: {', '.join(sorted(REQUIRED_COLUMNS - cols))}")
        rows = list(reader)
    if not rows:
        raise ValueError(f"Targets CSV has no rows: {csv_path}")
    return rows


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Enqueue VARUNETRA targets onto Redis download queue.")
    parser.add_argument("--targets-csv", type=Path, default=PIPELINE_DIR / "config" / "targets.csv")
    parser.add_argument("--redis-url", default=None, help="Override REDIS_URL (e.g. redis://localhost:6379/0)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [PRODUCER] %(levelname)s %(message)s")
    load_dotenv(PIPELINE_DIR / ".env")

    targets = read_targets_csv(args.targets_csv)
    broker = create_broker(args.redis_url)
    jobs = enqueue_targets(targets, broker)
    log.info("Queued %d target job(s).", len(jobs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
