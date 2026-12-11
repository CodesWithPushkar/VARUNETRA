"""Queue names, Pub/Sub channels, Claim-Check helpers, and job/event contracts."""
from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

# ---------------------------------------------------------------------------
# Work Queues (Competing Consumers: 1 job -> 1 worker)
# ---------------------------------------------------------------------------
QUEUE_DOWNLOAD = "varunetra:queue:download"
QUEUE_PREPROCESS = "varunetra:queue:preprocess"
QUEUE_DETECT = "varunetra:queue:detect"
QUEUE_AGE = "varunetra:queue:age"
QUEUE_BACKTRACK = "varunetra:queue:backtrack"
QUEUE_DLQ = "varunetra:queue:dlq"

ALL_QUEUES = (
    QUEUE_DOWNLOAD,
    QUEUE_PREPROCESS,
    QUEUE_DETECT,
    QUEUE_AGE,
    QUEUE_BACKTRACK,
    QUEUE_DLQ,
)

# ---------------------------------------------------------------------------
# Pub/Sub Channels (Fan-Out: 1 event -> all active subscribers)
# ---------------------------------------------------------------------------
CHANNEL_EVENTS = "varunetra:events"

EVENT_SLICKS_DETECTED = "slicks.detected"
EVENT_SLICKS_AGED = "slicks.aged"
EVENT_SLICK_ATTRIBUTED = "slick.attributed"
EVENT_PIPELINE_FAILED = "pipeline.failed"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class JobMessage:
    """Unit of work pushed onto a stage work queue."""

    job_type: str
    payload: Dict[str, Any]
    job_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    idempotency_key: Optional[str] = None
    attempt: int = 0
    max_attempts: int = 3
    created_utc: str = field(default_factory=utc_now_iso)
    error: Optional[str] = None
    source_queue: Optional[str] = None

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> "JobMessage":
        data = json.loads(raw)
        return cls(**data)


@dataclass
class EventMessage:
    """Broadcast event published to a Pub/Sub channel."""

    event_type: str
    payload: Dict[str, Any]
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    published_utc: str = field(default_factory=utc_now_iso)

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> "EventMessage":
        data = json.loads(raw)
        return cls(**data)


class ArtifactStore:
    """
    Claim-Check helper: large rasters (.SAFE.zip, 6+ GB .tif, .nc) stay on disk/object
    storage, while only lightweight URI pointers travel through Redis queues.
    """

    def __init__(self, pipeline_dir: Path) -> None:
        self.pipeline_dir = pipeline_dir.resolve()

    def make_claim(self, path: Path, stage: str) -> Dict[str, Any]:
        resolved = path.resolve()
        try:
            rel = str(resolved.relative_to(self.pipeline_dir)).replace("\\", "/")
            uri = f"file://{rel}"
        except ValueError:
            rel = str(resolved)
            uri = resolved.as_uri()
        size = resolved.stat().st_size if resolved.is_file() else 0
        return {
            "uri": uri,
            "path": str(resolved),
            "rel_path": rel,
            "stage": stage,
            "size_bytes": size,
        }

    def resolve_path(self, claim: Dict[str, Any]) -> Path:
        raw_path = claim.get("path")
        if raw_path and Path(raw_path).exists():
            return Path(raw_path)
        uri = str(claim.get("uri", ""))
        if uri.startswith("file://") and not uri.startswith("file:///"):
            rel = uri[len("file://") :]
            return (self.pipeline_dir / rel).resolve()
        if raw_path:
            return Path(raw_path)
        raise ValueError(f"Cannot resolve artifact claim: {claim}")
