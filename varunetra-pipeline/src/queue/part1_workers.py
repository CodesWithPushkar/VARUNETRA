"""Part 1 Queue Workers: Stage 1 (Download) -> Stage 2 (SNAP) -> Stage 3+4+Store -> Pub/Sub slicks.detected."""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, Dict, Optional

from dotenv import load_dotenv

PIPELINE_DIR = Path(__file__).resolve().parents[2]
if str(PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINE_DIR))

from src.queue.broker import BaseBroker, create_broker
from src.queue.contracts import (
    CHANNEL_EVENTS,
    EVENT_SLICKS_DETECTED,
    QUEUE_DETECT,
    QUEUE_DOWNLOAD,
    QUEUE_PREPROCESS,
    ArtifactStore,
    EventMessage,
    JobMessage,
)

log = logging.getLogger("varunetra.part1_workers")


def _scene_tag(scene_time: str, fallback: str = "scene") -> str:
    tag = re.sub(r"[^A-Za-z0-9]", "", scene_time or "")
    return tag[:15] or re.sub(r"[^A-Za-z0-9_-]", "_", fallback)


def _run_cmd(cmd: list[str], capture: bool = False) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(cmd, cwd=PIPELINE_DIR, check=False, text=True, capture_output=capture)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"Command failed (exit {res.returncode}): {' '.join(cmd[:3])} | {detail[:400]}")
    return res


def _snap_options() -> list[str]:
    memory = os.getenv("SNAP_MEMORY", "8G").strip()
    cache = os.getenv("SNAP_CACHE_SIZE", "5000M").strip()
    parallelism = os.getenv("SNAP_PARALLELISM", "8").strip()
    return [f"--memory=-J-Xmx{memory}", f"--cache-size={cache}", f"--parallelism={parallelism}"]


# ---------------------------------------------------------------------------
# Stage handlers (pluggable so unit tests can inject mocks)
# ---------------------------------------------------------------------------
class Part1Handlers:
    def __init__(self, artifacts: ArtifactStore) -> None:
        self.artifacts = artifacts

    def handle_download(self, job: JobMessage, broker: BaseBroker) -> JobMessage:
        p = job.payload
        res = _run_cmd(
            [
                sys.executable,
                str(PIPELINE_DIR / "src" / "stages" / "stage1_download" / "download_sar.py"),
                "--bbox",
                p["bbox"],
                "--start-date",
                p["start_date"],
                "--end-date",
                p["end_date"],
            ],
            capture=True,
        )
        downloaded = json.loads(res.stdout)
        zip_path = Path(downloaded["zip_path"]).resolve(strict=True)
        scene_time = downloaded["scene_time"]
        tag = _scene_tag(scene_time, p["location_name"])

        next_job = JobMessage(
            job_type="preprocess_snap",
            idempotency_key=f"preprocess:{tag}",
            payload={
                "location_name": p["location_name"],
                "scene_time": scene_time,
                "scene_tag": tag,
                "zip_claim": self.artifacts.make_claim(zip_path, "stage1_download"),
            },
        )
        broker.enqueue(QUEUE_PREPROCESS, next_job)
        log.info("[%s] Stage 1 done -> queued preprocess (%s)", p["location_name"], next_job.job_id)
        return next_job

    def handle_preprocess(self, job: JobMessage, broker: BaseBroker) -> JobMessage:
        p = job.payload
        zip_path = self.artifacts.resolve_path(p["zip_claim"])
        tag = p["scene_tag"]
        out_tif = PIPELINE_DIR / "data" / "interim" / "stage2" / tag / "scene.tif"
        out_tif.parent.mkdir(parents=True, exist_ok=True)

        _run_cmd(
            [
                sys.executable,
                str(PIPELINE_DIR / "src" / "stages" / "stage2_preprocess" / "preprocess_snap.py"),
                str(zip_path),
                str(out_tif),
                "--extract-zip",
                *_snap_options(),
                "--overwrite",
            ]
        )
        if not out_tif.is_file():
            raise FileNotFoundError(f"Expected preprocessed GeoTIFF missing: {out_tif}")

        next_job = JobMessage(
            job_type="detect_and_filter",
            idempotency_key=f"detect:{tag}",
            payload={
                "location_name": p["location_name"],
                "scene_time": p["scene_time"],
                "scene_tag": tag,
                "tif_claim": self.artifacts.make_claim(out_tif, "stage2_preprocess"),
            },
        )
        broker.enqueue(QUEUE_DETECT, next_job)
        log.info("[%s] Stage 2 SNAP done -> queued detect (%s)", p["location_name"], next_job.job_id)
        return next_job

    def handle_detect(self, job: JobMessage, broker: BaseBroker) -> EventMessage:
        p = job.payload
        tif_path = self.artifacts.resolve_path(p["tif_claim"])
        tag = p["scene_tag"]
        stage3_dir = PIPELINE_DIR / "data" / "interim" / "stage3" / tag
        stage4_dir = PIPELINE_DIR / "data" / "interim" / "stage4" / tag
        stage3_dir.mkdir(parents=True, exist_ok=True)
        stage4_dir.mkdir(parents=True, exist_ok=True)

        raw_geojson = stage3_dir / "detections_median_fill.geojson"
        final_geojson = stage4_dir / "final_slicks.geojson"
        final_csv = stage4_dir / "final_slicks.csv"
        audit_csv = stage4_dir / "filter_audit.csv"
        wind_cache = PIPELINE_DIR / "data" / "cache" / "wind_cache.json"
        wind_cache.parent.mkdir(parents=True, exist_ok=True)

        _run_cmd(
            [
                sys.executable,
                str(PIPELINE_DIR / "src" / "stages" / "stage3_detect" / "sweep_scene.py"),
                str(tif_path),
                "--scene-time",
                p["scene_time"],
                "--out-dir",
                str(stage3_dir),
            ]
        )
        _run_cmd(
            [
                sys.executable,
                str(PIPELINE_DIR / "src" / "stages" / "stage4_filter" / "filter_false_positives.py"),
                "--input",
                str(raw_geojson),
                "--out-geojson",
                str(final_geojson),
                "--out-csv",
                str(final_csv),
                "--audit-csv",
                str(audit_csv),
                "--cache",
                str(wind_cache),
            ]
        )
        _run_cmd(
            [
                sys.executable,
                str(PIPELINE_DIR / "src" / "orchestrator" / "store_slicks.py"),
                "--input",
                str(final_geojson),
            ]
        )

        fc = json.loads(final_geojson.read_text(encoding="utf-8"))
        slick_count = len([f for f in fc.get("features", []) if not (f.get("properties") or {}).get("is_false_positive")])

        event = EventMessage(
            event_type=EVENT_SLICKS_DETECTED,
            payload={
                "location_name": p["location_name"],
                "scene_time": p["scene_time"],
                "scene_tag": tag,
                "slick_count": slick_count,
                "slicks_claim": self.artifacts.make_claim(final_geojson, "stage4_filter"),
            },
        )
        n_subs = broker.publish(CHANNEL_EVENTS, event)
        log.info(
            "[%s] Stage 3+4+Store done (%d slicks) -> published %s to %d subscriber(s)",
            p["location_name"],
            slick_count,
            EVENT_SLICKS_DETECTED,
            n_subs,
        )
        return event


def process_one(
    broker: BaseBroker,
    queue_name: str,
    handler: Callable[[JobMessage, BaseBroker], object],
    timeout_s: int = 2,
) -> bool:
    """Dequeue and process one job with idempotency + retry/DLQ handling. Returns True if a job ran."""
    job = broker.dequeue(queue_name, timeout_s=timeout_s)
    if job is None:
        return False

    if job.idempotency_key and job.attempt == 0:
        if not broker.mark_if_new(job.idempotency_key):
            log.info("Skipping duplicate job %s (idempotency_key=%s)", job.job_id, job.idempotency_key)
            return True

    try:
        handler(job, broker)
    except Exception as exc:
        broker.handle_failure(queue_name, job, exc)
    return True


def run_worker_loop(
    broker: BaseBroker,
    stage: str,
    handlers: Part1Handlers,
    *,
    once: bool = False,
    timeout_s: int = 2,
) -> int:
    mapping: Dict[str, tuple[str, Callable[[JobMessage, BaseBroker], object]]] = {
        "download": (QUEUE_DOWNLOAD, handlers.handle_download),
        "preprocess": (QUEUE_PREPROCESS, handlers.handle_preprocess),
        "detect": (QUEUE_DETECT, handlers.handle_detect),
    }
    if stage == "all":
        targets = list(mapping.values())
    elif stage in mapping:
        targets = [mapping[stage]]
    else:
        raise ValueError(f"Unknown stage '{stage}'; expected download, preprocess, detect, or all")

    processed = 0
    while True:
        did_work = False
        for q_name, fn in targets:
            if process_one(broker, q_name, fn, timeout_s=timeout_s if not once else 0):
                processed += 1
                did_work = True
        if once and not did_work:
            break
    return processed


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run VARUNETRA Part 1 queue worker(s).")
    parser.add_argument("--stage", choices=("download", "preprocess", "detect", "all"), default="all")
    parser.add_argument("--once", action="store_true", help="Drain available jobs and exit")
    parser.add_argument("--redis-url", default=None)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [PART1-WORKER] %(levelname)s %(message)s")
    load_dotenv(PIPELINE_DIR / ".env")

    broker = create_broker(args.redis_url)
    handlers = Part1Handlers(ArtifactStore(PIPELINE_DIR))
    count = run_worker_loop(broker, args.stage, handlers, once=args.once)
    log.info("Worker stopped after processing %d job(s).", count)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
