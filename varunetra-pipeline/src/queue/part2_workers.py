"""Part 2 Pub/Sub Subscriber, Stage 5 Age + Scatter Fan-Out, and Parallel Backtrack Worker."""
from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from dotenv import load_dotenv

PIPELINE_DIR = Path(__file__).resolve().parents[2]
if str(PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINE_DIR))

from src.queue.broker import BaseBroker, create_broker
from src.queue.contracts import (
    CHANNEL_EVENTS,
    EVENT_SLICK_ATTRIBUTED,
    EVENT_SLICKS_AGED,
    EVENT_SLICKS_DETECTED,
    QUEUE_AGE,
    QUEUE_BACKTRACK,
    ArtifactStore,
    EventMessage,
    JobMessage,
)
from src.queue.part1_workers import process_one

log = logging.getLogger("varunetra.part2_workers")


def _select_top_features(features: List[Dict[str, Any]], max_slicks: int) -> List[Dict[str, Any]]:
    valid = [
        f
        for f in features
        if not (f.get("properties") or {}).get("is_false_positive") and (f.get("properties") or {}).get("spill_id")
    ]
    valid.sort(key=lambda f: float((f.get("properties") or {}).get("mean_prob") or 0.0), reverse=True)
    return valid[:max_slicks]


def _parse_utc(iso_str: str) -> datetime:
    return datetime.fromisoformat(iso_str.replace("Z", "+00:00")).astimezone(timezone.utc)


def _update_age_in_db(aged_features: List[Dict[str, Any]]) -> None:
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        return
    import psycopg2

    with psycopg2.connect(url, connect_timeout=15) as conn:
        with conn.cursor() as cur:
            for feat in aged_features:
                props = feat.get("properties") or {}
                if "spill_id" in props and "est_age_hr" in props:
                    cur.execute(
                        "UPDATE spills SET age_hours = %s WHERE spill_id = %s",
                        (float(props["est_age_hr"]), props["spill_id"]),
                    )
        conn.commit()


class Part2Handlers:
    def __init__(self, artifacts: ArtifactStore) -> None:
        self.artifacts = artifacts

    def on_event(self, event: EventMessage, broker: BaseBroker) -> Optional[JobMessage]:
        """Pub/Sub subscriber callback: translates slicks.detected into an age queue job."""
        if event.event_type != EVENT_SLICKS_DETECTED:
            return None
        p = event.payload
        tag = p["scene_tag"]
        age_job = JobMessage(
            job_type="estimate_age_and_scatter",
            idempotency_key=f"age:{tag}",
            payload={
                "location_name": p.get("location_name", ""),
                "scene_time": p["scene_time"],
                "scene_tag": tag,
                "slicks_claim": p["slicks_claim"],
            },
        )
        broker.enqueue(QUEUE_AGE, age_job)
        log.info("Pub/Sub received %s (%s) -> queued %s", EVENT_SLICKS_DETECTED, tag, QUEUE_AGE)
        return age_job

    def handle_age_and_scatter(self, job: JobMessage, broker: BaseBroker) -> List[JobMessage]:
        """Stage 5: estimate slick ages, then fan out 1 parallel backtrack job per top slick."""
        p = job.payload
        tag = p["scene_tag"]
        scene_time = p["scene_time"]
        in_geojson = self.artifacts.resolve_path(p["slicks_claim"])
        out_dir = PIPELINE_DIR / "data" / "interim" / "stage5" / tag
        out_dir.mkdir(parents=True, exist_ok=True)
        aged_geojson = out_dir / "aged_slicks.geojson"

        res = subprocess.run(
            [
                sys.executable,
                str(PIPELINE_DIR / "src" / "stages" / "stage5_age" / "estimate_age.py"),
                "--input",
                str(in_geojson),
                "--output",
                str(aged_geojson),
                "--t0",
                scene_time,
            ],
            cwd=PIPELINE_DIR,
            check=False,
            text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"stage5 estimate_age.py failed with exit {res.returncode}")

        aged_features = json.loads(aged_geojson.read_text(encoding="utf-8")).get("features", [])
        _update_age_in_db(aged_features)

        broker.publish(
            CHANNEL_EVENTS,
            EventMessage(
                event_type=EVENT_SLICKS_AGED,
                payload={
                    "scene_tag": tag,
                    "scene_time": scene_time,
                    "aged_count": len(aged_features),
                },
            ),
        )

        max_slicks = int(os.getenv("MAX_SLICKS_PER_SCENE", "5"))
        selected = _select_top_features(aged_features, max_slicks)
        scattered: List[JobMessage] = []
        for feat in selected:
            spill_id = feat["properties"]["spill_id"]
            bt_job = JobMessage(
                job_type="backtrack_and_rank_slick",
                idempotency_key=f"backtrack:{spill_id}",
                payload={
                    "location_name": p.get("location_name", ""),
                    "scene_time": scene_time,
                    "scene_tag": tag,
                    "spill_id": spill_id,
                    "feature": feat,
                },
            )
            broker.enqueue(QUEUE_BACKTRACK, bt_job)
            scattered.append(bt_job)

        log.info(
            "Stage 5 done (%d aged) -> scattered %d parallel backtrack job(s) to %s",
            len(aged_features),
            len(scattered),
            QUEUE_BACKTRACK,
        )
        return scattered

    def handle_backtrack_slick(self, job: JobMessage, broker: BaseBroker) -> EventMessage:
        """Stages 6-9 (runs inside Parcels 3 env): process a single slick and broadcast completion."""
        for sub in ("stage6_forcing", "stage7_backtrack", "stage8_ais", "stage9_rank", "attribution"):
            p_sub = str(PIPELINE_DIR / "src" / "stages" / sub)
            if p_sub not in sys.path:
                sys.path.insert(0, p_sub)

        import config as attr_config  # type: ignore
        import fetch_forcing  # type: ignore
        import run_stages  # type: ignore

        p = job.payload
        spill_id = p["spill_id"]
        feat = p["feature"]
        t_acq = _parse_utc(p["scene_time"])
        settings = attr_config.load_settings(PIPELINE_DIR / ".env")

        # Bounding box around this slick padded by FORCING_PAD_DEG
        from shapely.geometry import shape

        minx, miny, maxx, maxy = shape(feat["geometry"]).bounds
        pad = settings.pad_deg
        box = (minx - pad, miny - pad, maxx + pad, maxy + pad)

        currents, wind = fetch_forcing.ensure_forcing(
            box,
            t_acq,
            settings.runtime_hours,
            settings.cache_dir,
            dataset_id=settings.cmems_dataset_id,
            cmems_user=settings.cmems_username,
            cmems_pass=settings.cmems_password,
            wind_source=settings.wind_source,
            cds_url=settings.cds_url,
            cds_key=settings.cds_key,
        )
        run_stages.process_slick(feat, t_acq, settings, currents, wind)

        event = EventMessage(
            event_type=EVENT_SLICK_ATTRIBUTED,
            payload={
                "spill_id": spill_id,
                "scene_tag": p.get("scene_tag", ""),
                "scene_time": p["scene_time"],
            },
        )
        broker.publish(CHANNEL_EVENTS, event)
        log.info("Slick %s attributed -> published %s", spill_id, EVENT_SLICK_ATTRIBUTED)
        return event


def run_subscriber(
    broker: BaseBroker,
    handlers: Part2Handlers,
    *,
    max_events: Optional[int] = None,
) -> int:
    """Listen on varunetra:events and dispatch slicks.detected -> varunetra:queue:age."""
    handled = 0
    for event in broker.subscribe(CHANNEL_EVENTS):
        if handlers.on_event(event, broker) is not None:
            handled += 1
        if max_events is not None and handled >= max_events:
            break
    return handled


def run_part2_worker(
    broker: BaseBroker,
    role: str,
    handlers: Part2Handlers,
    *,
    once: bool = False,
    timeout_s: int = 2,
) -> int:
    mapping: Dict[str, tuple[str, Callable[[JobMessage, BaseBroker], Any]]] = {
        "age": (QUEUE_AGE, handlers.handle_age_and_scatter),
        "backtrack": (QUEUE_BACKTRACK, handlers.handle_backtrack_slick),
    }
    if role == "all":
        targets = list(mapping.values())
    elif role in mapping:
        targets = [mapping[role]]
    else:
        raise ValueError(f"Unknown role '{role}'")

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


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run VARUNETRA Part 2 Pub/Sub subscriber or workers.")
    parser.add_argument("--role", choices=("subscriber", "age", "backtrack", "all"), required=True)
    parser.add_argument("--once", action="store_true", help="Drain available queue jobs and exit (age/backtrack/all)")
    parser.add_argument("--redis-url", default=None)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [PART2-WORKER] %(levelname)s %(message)s")
    load_dotenv(PIPELINE_DIR / ".env")

    broker = create_broker(args.redis_url)
    handlers = Part2Handlers(ArtifactStore(PIPELINE_DIR))

    if args.role == "subscriber":
        run_subscriber(broker, handlers)
    else:
        count = run_part2_worker(broker, args.role, handlers, once=args.once)
        log.info("Worker (%s) stopped after %d job(s).", args.role, count)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
