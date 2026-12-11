# VARUNETRA Automated SAR & Attribution Pipeline

## Folder Structure

```text
varunetra-pipeline/
├── config/                    # Target bounding boxes & date ranges (targets.csv)
├── src/
│   ├── paths.py               # Central path constants
│   ├── orchestrator/          # part1_detect.py, part2_attribute.py, store_slicks.py
│   ├── queue/                 # broker.py, contracts.py, producer.py, part1_workers.py, part2_workers.py
│   ├── stages/                # stage1_download .. stage9_rank + attribution/
│   ├── db/                    # create_schema.py
│   └── tools/                 # check_setup.py, export_currents.py, validate_currents.py
├── tests/                     # test_queue_pubsub.py (pytest suite)
├── samples/                   # Reference GeoJSON/CSV outputs from prior runs
├── data/                      # Gitignored runtime downloads, interim files, caches, outputs & logs
├── legacy/                    # Archived superseded scripts
├── docker-compose.queue.yml   # Local Redis 7 broker for Queue + Pub/Sub mode
├── requirements.txt           # Part 1 + Stage 5 Python dependencies
└── requirements-parcels.txt   # Stages 6-9 (Parcels 3) dependencies
```

## Setup

1. Install ESA SNAP and make its `gpt` executable available on `PATH`.
2. Ensure the trained model exists at `../model/best_model.pth` relative to this folder.
3. Configure `DATABASE_URL`, `COPERNICUS_USERNAME`, and `COPERNICUS_PASSWORD` in `.env` (use `.env.example` as a template).
4. Install Part 1 + Stage 5 dependencies:
   ```powershell
   python -m pip install -r requirements.txt
   ```
5. Install Stages 6–9 (Parcels 3) dependencies in a separate Python 3.10–3.13 environment and point `STAGE_6_9_PYTHON` to it:
   ```powershell
   py -3.10 -m venv .venv-69
   .\.venv-69\Scripts\Activate.ps1
   python -m pip install -r .\requirements-parcels.txt
   ```
6. Edit `config/targets.csv` with each location's bounding box and inclusive date range (`YYYY-MM-DD`).

## Run (Queue + Pub/Sub Mode — Recommended)

Start Redis using Docker:

```powershell
docker compose -f docker-compose.queue.yml up -d
```

Then run the producer and decoupled workers (each worker can scale horizontally in its own terminal/container):

```powershell
# 1. Enqueue target areas onto varunetra:queue:download
python src/queue/producer.py --targets-csv config/targets.csv

# 2. Part 1 workers (run in separate terminals for parallel stages)
python src/queue/part1_workers.py --stage download
python src/queue/part1_workers.py --stage preprocess
python src/queue/part1_workers.py --stage detect

# 3. Part 2 Pub/Sub listener + Stage 5 scatter + parallel Parcels 3 backtrack workers
python src/queue/part2_workers.py --role subscriber
python src/queue/part2_workers.py --role age
.\.venv-69\Scripts\python.exe src/queue/part2_workers.py --role backtrack
```

### How the Queue + Pub/Sub Architecture Works
* **Work Queues (`RPUSH`/`BLPOP`):** `varunetra:queue:download` → `preprocess` → `detect` → `age` → `backtrack` decouple I/O, SNAP CPU, GPU inference, and Parcels 3 workers so multiple scenes and slicks run in parallel.
* **Claim-Check (`ArtifactStore`):** Large `.SAFE.zip` and `~6.8 GB` GeoTIFF rasters remain in `data/interim/<scene_tag>/`; only lightweight JSON URI pointers pass through Redis.
* **Pub/Sub Fan-Out (`varunetra:events`):** Stage 4 publishes `slicks.detected` simultaneously to Part 2 (triggering aging + per-slick Scatter-Gather fan-out onto `varunetra:queue:backtrack`) and `varunetra-backend` (triggering immediate GeoJSON cache refresh + SSE push).
* **Resilience:** Idempotency keys (`varunetra:seen:*`) prevent duplicate runs, and failures retry up to `max_attempts=3` before routing to the Dead-Letter Queue (`varunetra:queue:dlq`) and publishing `pipeline.failed`.

## Tests

```powershell
python -m pytest tests/test_queue_pubsub.py -v
```

## Run (Sequential CLI Mode)

From `varunetra-pipeline/`:

```powershell
# Pre-flight check
python src/tools/check_setup.py

# Part 1: Download Sentinel-1 -> SNAP -> U-Net Detect -> Filter -> Store in Neon
python src/orchestrator/part1_detect.py --targets-csv config/targets.csv

# Part 2: Age estimation -> CMEMS/ERA5 forcing -> Parcels 3 backtrack -> AIS vessel ranking
python src/orchestrator/part2_attribute.py
```

Intermediate outputs and logs are written under `data/` (`data/downloads/`, `data/interim/`, `data/cache/`, `data/outputs/`, `data/logs/`).
