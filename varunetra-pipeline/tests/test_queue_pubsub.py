"""End-to-end tests for VARUNETRA Queue, Claim-Check, Retry/DLQ, Scatter-Gather, and Pub/Sub."""
from __future__ import annotations

import sys
import threading
from pathlib import Path

PIPELINE_DIR = Path(__file__).resolve().parents[1]
if str(PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINE_DIR))

from src.queue.broker import InMemoryBroker
from src.queue.contracts import (
    CHANNEL_EVENTS,
    EVENT_PIPELINE_FAILED,
    EVENT_SLICK_ATTRIBUTED,
    EVENT_SLICKS_DETECTED,
    QUEUE_AGE,
    QUEUE_BACKTRACK,
    QUEUE_DETECT,
    QUEUE_DLQ,
    QUEUE_DOWNLOAD,
    QUEUE_PREPROCESS,
    ArtifactStore,
    EventMessage,
    JobMessage,
)
from src.queue.part1_workers import process_one
from src.queue.part2_workers import Part2Handlers, run_part2_worker, run_subscriber
from src.queue.producer import enqueue_targets


def test_claim_check_roundtrip(tmp_path: Path) -> None:
    fake_tif = tmp_path / "data" / "interim" / "stage2" / "scene.tif"
    fake_tif.parent.mkdir(parents=True, exist_ok=True)
    fake_tif.write_bytes(b"FAKE_GEOTIFF_HEADER")

    store = ArtifactStore(tmp_path)
    claim = store.make_claim(fake_tif, "stage2_preprocess")
    assert claim["uri"] == "file://data/interim/stage2/scene.tif"
    assert claim["size_bytes"] == len(b"FAKE_GEOTIFF_HEADER")
    assert store.resolve_path(claim) == fake_tif.resolve()


def test_idempotency_skips_duplicate_job() -> None:
    broker = InMemoryBroker()
    seen_calls = 0

    def handler(job: JobMessage, b: InMemoryBroker) -> None:
        nonlocal seen_calls
        seen_calls += 1

    job1 = JobMessage(job_type="download_sar", idempotency_key="same-scene", payload={"x": 1})
    job2 = JobMessage(job_type="download_sar", idempotency_key="same-scene", payload={"x": 1})
    broker.enqueue(QUEUE_DOWNLOAD, job1)
    broker.enqueue(QUEUE_DOWNLOAD, job2)

    assert process_one(broker, QUEUE_DOWNLOAD, handler, timeout_s=0) is True
    assert process_one(broker, QUEUE_DOWNLOAD, handler, timeout_s=0) is True
    assert seen_calls == 1


def test_retries_then_moves_to_dlq_and_publishes_failure_event() -> None:
    broker = InMemoryBroker()
    events: list[EventMessage] = []

    def sub_thread() -> None:
        for ev in broker.subscribe(CHANNEL_EVENTS):
            events.append(ev)

    t = threading.Thread(target=sub_thread, daemon=True)
    t.start()

    # Wait briefly so subscription is registered
    while not broker._subscribers.get(CHANNEL_EVENTS):
        pass

    def always_fail(job: JobMessage, b: InMemoryBroker) -> None:
        raise RuntimeError("SNAP gpt out of memory")

    job = JobMessage(job_type="preprocess_snap", max_attempts=3, payload={"scene": "S1A_TEST"})
    broker.enqueue(QUEUE_PREPROCESS, job)

    for _ in range(3):
        assert process_one(broker, QUEUE_PREPROCESS, always_fail, timeout_s=0) is True

    assert broker.queue_length(QUEUE_PREPROCESS) == 0
    assert broker.queue_length(QUEUE_DLQ) == 1
    dlq_job = broker.dequeue(QUEUE_DLQ, timeout_s=0)
    assert dlq_job is not None
    assert dlq_job.attempt == 3
    assert "SNAP gpt out of memory" in (dlq_job.error or "")

    broker.close_subscribers(CHANNEL_EVENTS)
    t.join(timeout=1.0)
    assert len(events) == 1
    assert events[0].event_type == EVENT_PIPELINE_FAILED


def test_end_to_end_queue_pubsub_and_scatter_gather(tmp_path: Path) -> None:
    broker = InMemoryBroker()
    store = ArtifactStore(tmp_path)
    part2 = Part2Handlers(store)

    # Backend-style subscriber observing Pub/Sub events in parallel with Part 2 subscriber
    backend_events: list[str] = []
    part2_sub_ready = threading.Event()
    backend_sub_ready = threading.Event()

    def backend_listener() -> None:
        backend_sub_ready.set()
        for ev in broker.subscribe(CHANNEL_EVENTS):
            backend_events.append(ev.event_type)

    def part2_listener() -> None:
        part2_sub_ready.set()
        run_subscriber(broker, part2, max_events=1)

    t_backend = threading.Thread(target=backend_listener, daemon=True)
    t_part2 = threading.Thread(target=part2_listener, daemon=True)
    t_backend.start()
    t_part2.start()
    backend_sub_ready.wait(timeout=1.0)
    part2_sub_ready.wait(timeout=1.0)
    while len(broker._subscribers.get(CHANNEL_EVENTS, [])) < 2:
        pass

    # 1. Producer enqueues target
    enqueue_targets(
        [
            {
                "location_name": "strait_of_denmark",
                "min_lon": "11.0",
                "min_lat": "56.0",
                "max_lon": "13.0",
                "max_lat": "58.0",
                "start_date": "2025-10-18",
                "end_date": "2025-10-18",
            }
        ],
        broker,
    )
    assert broker.queue_length(QUEUE_DOWNLOAD) == 1

    # 2. Simulated Part 1 stages (Claim-Check handoffs -> Pub/Sub slicks.detected)
    def mock_download(job: JobMessage, b: InMemoryBroker) -> None:
        z = tmp_path / "data" / "downloads" / "S1A_TEST.SAFE.zip"
        z.parent.mkdir(parents=True, exist_ok=True)
        z.write_bytes(b"ZIP")
        b.enqueue(
            QUEUE_PREPROCESS,
            JobMessage(
                job_type="preprocess_snap",
                payload={
                    "location_name": job.payload["location_name"],
                    "scene_time": "2025-10-18T16:44:50Z",
                    "scene_tag": "20251018T164450",
                    "zip_claim": store.make_claim(z, "stage1_download"),
                },
            ),
        )

    def mock_preprocess(job: JobMessage, b: InMemoryBroker) -> None:
        assert store.resolve_path(job.payload["zip_claim"]).is_file()
        tif = tmp_path / "data" / "interim" / "stage2" / "20251018T164450" / "scene.tif"
        tif.parent.mkdir(parents=True, exist_ok=True)
        tif.write_bytes(b"TIF")
        b.enqueue(
            QUEUE_DETECT,
            JobMessage(
                job_type="detect_and_filter",
                payload={
                    "location_name": job.payload["location_name"],
                    "scene_time": job.payload["scene_time"],
                    "scene_tag": job.payload["scene_tag"],
                    "tif_claim": store.make_claim(tif, "stage2_preprocess"),
                },
            ),
        )

    def mock_detect(job: JobMessage, b: InMemoryBroker) -> None:
        assert store.resolve_path(job.payload["tif_claim"]).is_file()
        gj = tmp_path / "data" / "interim" / "stage4" / "20251018T164450" / "final_slicks.geojson"
        gj.parent.mkdir(parents=True, exist_ok=True)
        gj.write_text('{"type":"FeatureCollection","features":[]}', encoding="utf-8")
        b.publish(
            CHANNEL_EVENTS,
            EventMessage(
                event_type=EVENT_SLICKS_DETECTED,
                payload={
                    "location_name": job.payload["location_name"],
                    "scene_time": job.payload["scene_time"],
                    "scene_tag": job.payload["scene_tag"],
                    "slick_count": 3,
                    "slicks_claim": store.make_claim(gj, "stage4_filter"),
                },
            ),
        )

    assert process_one(broker, QUEUE_DOWNLOAD, mock_download, timeout_s=0)
    assert process_one(broker, QUEUE_PREPROCESS, mock_preprocess, timeout_s=0)
    assert process_one(broker, QUEUE_DETECT, mock_detect, timeout_s=0)

    # Wait for Part 2 Pub/Sub subscriber to receive slicks.detected and enqueue QUEUE_AGE
    t_part2.join(timeout=2.0)
    assert broker.queue_length(QUEUE_AGE) == 1

    # 3. Simulated Stage 5 scatter-gather (fans out 3 slicks onto QUEUE_BACKTRACK)
    def mock_age_scatter(job: JobMessage, b: InMemoryBroker) -> None:
        for i in range(1, 4):
            b.enqueue(
                QUEUE_BACKTRACK,
                JobMessage(
                    job_type="backtrack_and_rank_slick",
                    payload={"spill_id": f"varunetra_20251018T164450_S0000{i}"},
                ),
            )

    def mock_backtrack(job: JobMessage, b: InMemoryBroker) -> None:
        b.publish(
            CHANNEL_EVENTS,
            EventMessage(
                event_type=EVENT_SLICK_ATTRIBUTED,
                payload={"spill_id": job.payload["spill_id"]},
            ),
        )

    assert process_one(broker, QUEUE_AGE, mock_age_scatter, timeout_s=0)
    assert broker.queue_length(QUEUE_BACKTRACK) == 3

    # Drain all 3 scattered backtrack jobs
    part2.handle_backtrack_slick = mock_backtrack  # type: ignore[method-assign]
    count = run_part2_worker(broker, "backtrack", part2, once=True, timeout_s=0)
    assert count == 3
    assert broker.queue_length(QUEUE_BACKTRACK) == 0

    broker.close_subscribers(CHANNEL_EVENTS)
    t_backend.join(timeout=1.0)
    assert backend_events[0] == EVENT_SLICKS_DETECTED
    assert backend_events.count(EVENT_SLICK_ATTRIBUTED) == 3
