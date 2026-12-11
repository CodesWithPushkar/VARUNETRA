# VARUNETRA

**Automated Marine Oil-Slick Detection, Drift Backtracking & Vessel Attribution Platform**

VARUNETRA is an end-to-end geospatial and machine-learning system that detects marine oil slicks from **Sentinel-1 Synthetic Aperture Radar (SAR)** imagery, filters lookalikes using meteorology and spatial clustering, estimates slick age via **Okubo/Fay** spreading physics, backtracks particle trajectories using **Parcels v3** with ocean currents and winds, ranks candidate culprit vessels from **AIS** telemetry, and visualizes everything in a 3D **MapLibre GL JS** command interface.

---

## Architecture Overview

```mermaid
flowchart LR
    CDSE["Copernicus CDSE\n(Sentinel-1 IW GRD)"] --> Q1["Work Queues (Redis)\ndownload -> preprocess -> detect"]
    Model["model-train-code\n(PyTorch ResNet-34 U-Net / ONNX)"] --> Q1
    Q1 -->|Claim-Check in data/| DB[("Neon PostgreSQL\n(varunetra-schema)")]
    Q1 -->|Pub/Sub: slicks.detected| PS(("varunetra:events"))
    PS --> Q2["Part 2 Scatter-Gather\nage -> parallel backtrack queues"]
    Forcing["CMEMS Currents + ERA5 Wind\n& AIS (Neon / CSV / DMA)"] --> Q2
    Q2 --> DB
    Q2 -->|Pub/Sub: slick.attributed| PS
    PS -->|Instant Cache Refresh| API["varunetra-backend\n(Express 5 + Prisma 6 + AISStream WS + SSE)"]
    DB --> API
    API --> UI["varunetra-frontend\n(Next.js 16 + MapLibre GL 6.7.0 3D Globe)"]
```

---

## Repository Structure

| Directory | Purpose | Stack |
|---|---|---|
| [`model-train-code/`](model-train-code/) | SAR patch preprocessing, ResNet-34 U-Net training, leakage verification, and ONNX export | PyTorch, `segmentation-models-pytorch`, Albumentations, HDF5, ONNX |
| [`varunetra-pipeline/`](varunetra-pipeline/) | Reorganized, event-driven 2-part, 9-stage SAR pipeline with Redis Work Queues, Pub/Sub fan-out, Claim-Check storage, and parallel Scatter-Gather backtracking | Python, Redis 7, ESA SNAP (`gpt`), Rasterio, GeoPandas, Parcels v3, xarray, `psycopg2` |
| [`varunetra-backend/`](varunetra-backend/) | REST API with 24h + Pub/Sub-triggered GeoJSON caching, SSE event stream, LinearRing validation, and live AISStream.io WebSocket ingestion | Node.js, Express 5, Prisma 6, `ws`, Redis RESP2 Pub/Sub, PostgreSQL |
| [`varunetra-schema/`](varunetra-schema/) | Relational PostgreSQL table definitions (`spills`, `vessels`, `ais_positions`, `snapshots`, `spill_ais`, `vessel_rankings`, `reported_culprits`, `collector_events`) | PostgreSQL SQL |
| [`varunetra-frontend/`](varunetra-frontend/) | 3D globe command interface with SAR, clustered slicks, AIS ships, WebGL wind/current overlays, and tabbed `OilSlickInspector` | Next.js 16, React 19, TypeScript, Tailwind CSS v4, MapLibre GL JS 6.7.0, Docker |

---

## Deep Learning Segmentation (`model-train-code/`)

* **Architecture:** U-Net with an ImageNet-pretrained `resnet34` encoder (`2` input channels: `VV`, `VH`; `1` binary segmentation output; `512×512` patches).
* **Preprocessing ([`preprocess_local.py`](model-train-code/preprocess_local.py)):**
  * Handles `oil`, `lookalike`, and `no_oil` classes (referencing dataset DOI [`10.1016/j.marpolbul.2024.116549`](https://doi.org/10.1016/j.marpolbul.2024.116549)).
  * Applies **per-image, per-channel 1st–99th percentile normalization** clipped to `[0, 1]` over valid pixels.
  * Tiles scenes into `512×512` patches (`MIN_VALID_FRACTION = 0.60`, `15%` image-level validation split) stored as gzip-compressed `float16` HDF5 (`train.h5` / `val.h5`), paired with `(class, source_image)` leakage verification ([`recheck_leakage.py`](model-train-code/recheck_leakage.py)).
* **Training & Export ([`train_local.py`](model-train-code/train_local.py)):**
  * Combined `0.5 * BCEWithLogitsLoss(pos_weight=3.0) + 0.5 * DiceLoss`, `AdamW`, `ReduceLROnPlateau`, mixed-precision AMP, Albumentations flips/rotations, and early stopping.
  * Exports checkpoints to **ONNX** (opset 17, dynamic batch axis) + `inference_metadata.json` with PyTorch-vs-ONNX parity verification.

---

## 9-Stage Automated Pipeline (`varunetra-pipeline/`)

The pipeline is organized under `varunetra-pipeline/src/` and runs either in **Event-Driven Queue + Pub/Sub Mode** (`src/queue/`, [`docker-compose.queue.yml`](varunetra-pipeline/docker-compose.queue.yml)) or **Sequential CLI Mode** (`src/orchestrator/`, see [`varunetra-pipeline/README.md`](varunetra-pipeline/README.md) and [`varunetra-pipeline/RUN_GUIDE.md`](varunetra-pipeline/RUN_GUIDE.md)):

### Event-Driven Queue & Pub/Sub Architecture (`src/queue/`)
* **Work Queues (Competing Consumers):** [`producer.py`](varunetra-pipeline/src/queue/producer.py), [`part1_workers.py`](varunetra-pipeline/src/queue/part1_workers.py), and [`part2_workers.py`](varunetra-pipeline/src/queue/part2_workers.py) decouple `download`, `preprocess`, `detect`, `age`, and `backtrack` onto dedicated Redis queues (`varunetra:queue:*`) so heavy stages scale independently across CPU, GPU, and isolated Parcels 3 environments.
* **Claim-Check Pattern (`ArtifactStore`):** Multi-GB `.SAFE.zip` and `~6.8 GB` `.tif` rasters stay on disk under per-scene `data/interim/<scene_tag>/` folders while lightweight JSON URI pointers travel through Redis.
* **Pub/Sub Fan-Out (`varunetra:events`):** When Stage 4 finishes, `slicks.detected` is broadcast simultaneously to Part 2 (triggering aging + **Scatter-Gather** fan-out of 1 job per slick onto `varunetra:queue:backtrack`) and `varunetra-backend` (triggering immediate GeoJSON cache refresh and live SSE updates).
* **Fault Tolerance:** Idempotency keys (`varunetra:seen:*`) prevent duplicate runs, and failed jobs retry up to `max_attempts=3` before moving to the Dead-Letter Queue (`varunetra:queue:dlq`) and emitting `pipeline.failed`.

### Part 1 — Detection & Ingestion ([`part1_detect.py`](varunetra-pipeline/src/orchestrator/part1_detect.py))
1. **Stage 1 — SAR Download ([`download_sar.py`](varunetra-pipeline/src/stages/stage1_download/download_sar.py)):** Queries Copernicus Data Space Ecosystem (CDSE) OData API via OAuth2 and downloads the newest matching Sentinel-1 `IW_GRDH_1S` product for each target in [`config/targets.csv`](varunetra-pipeline/config/targets.csv).
2. **Stage 2 — ESA SNAP Preprocessing ([`preprocess_snap.py`](varunetra-pipeline/src/stages/stage2_preprocess/preprocess_snap.py)):** Executes headless `gpt` XML graphs (`myGraph1.xml`, `myGraph2.xml`) for Precise Orbit application, GRD Border & Thermal Noise Removal, `Sigma0` (`VH`/`VV`) calibration, Refined Lee `7×7` speckle filtering, `EPSG:4326` Ellipsoid Correction, and dB conversion into a verified 2-band GeoTIFF.
3. **Stage 3 — Tiled Inference & Polygonization ([`sweep_scene.py`](varunetra-pipeline/src/stages/stage3_detect/sweep_scene.py)):** Streams large GeoTIFFs in `2048×2048` Rasterio windows, masks land via `global_land_mask` with binary dilation buffering (`LAND_BUFFER_ITERS = 10`), runs `512×512` U-Net inference, filters connected components (`min_pixels = 500`), and exports vectorized GeoJSON polygons.
4. **Stage 4 — False-Positive Filtering ([`filter_false_positives.py`](varunetra-pipeline/src/stages/stage4_filter/filter_false_positives.py)):**
   * Fetches/interpolates hourly 10m wind speeds from **Open-Meteo** (batched, disk-cached, exponential backoff) and rejects calm-water lookalikes (`wind < 1.0 m/s`).
   * Runs Union-Find single-linkage spatial clustering (`10 km` radius) to reject dispersed weather/wind-front swarms (`>= 15` blobs spanning `>= 5 km`).
   * Writes clean slicks + `filter_audit.csv`, then [`store_slicks.py`](varunetra-pipeline/src/orchestrator/store_slicks.py) inserts pending rows into Neon (`spills`).

### Part 2 — Aging, Backtracking & Vessel Ranking ([`part2_attribute.py`](varunetra-pipeline/src/orchestrator/part2_attribute.py), [`run_stages.py`](varunetra-pipeline/src/stages/attribution/run_stages.py))
5. **Stage 5 — Physics-Based Slick Aging ([`estimate_age.py`](varunetra-pipeline/src/stages/stage5_age/estimate_age.py)):** Estimates bounded age `[min_age_hr, est_age_hr, max_age_hr]` using a 72h ERA5 storm-mixing cutoff (`wind > 11 m/s`) and local equal-area (`local_laea`) morphology:
   * `L/W > 4` → **Vessel Wake** (Okubo cross-width diffusion).
   * `L/W <= 4` → **Drifting Patch** (Fay 1969 surface-tension/viscous spreading law).
6. **Stage 6 — Metocean Forcing ([`fetch_forcing.py`](varunetra-pipeline/src/stages/stage6_forcing/fetch_forcing.py)):** Downloads, caches, and normalizes hourly **Copernicus Marine (CMEMS)** surface currents (`uo`, `vo`) and **CDS ERA5** 10m winds (`u10`, `v10`).
7. **Stage 7 — Backward Lagrangian Tracking ([`backtrack.py`](varunetra-pipeline/src/stages/stage7_backtrack/backtrack.py)):** Uses **Parcels v3** to seed `1,000` particles inside each slick polygon and advect them backward up to `72 h` (`dt = 10 min`) using `AdvectionRK4` currents, `3%` windage drift, and `10 m²/s` isotropic diffusion.
8. **Stage 8 — AIS Ingestion & Cleaning ([`ais_source.py`](varunetra-pipeline/src/stages/stage8_ais/ais_source.py)):** Loads AIS telemetry from Neon (`ais_positions`), MarineCadastre CSVs, or Danish Maritime Authority (DMA) daily `aisdk-YYYY-MM-DD.csv` archives, filtering invalid speeds (`> 50 kn`) and implied-speed trajectory glitches (`> 60 kn`).
9. **Stage 9 — Probabilistic Vessel Ranking ([`rank_vessels.py`](varunetra-pipeline/src/stages/stage9_rank/rank_vessels.py)):** Scores each vessel's interpolated AIS track against the backtracked particle cloud via a time-varying 2D Gaussian kernel incorporating spatial resolution (`sigma0`), advection uncertainty growth (`sigma_u * age`), and AIS gap uncertainty (`sigma_v`), outputting relative probabilities `P(v)`, `P(none)`, origin heatmaps, and Neon records.

---

## Backend API (`varunetra-backend/`)

* **Endpoints:**
  * `GET /api/v1/spills` & `GET /api/v1/slicks` — Returns a MapLibre-ready GeoJSON `FeatureCollection` from a 24h in-memory cache (also refreshed immediately via Redis Pub/Sub) with per-feature `Polygon`/`MultiPolygon` LinearRing validation ([`spillController.js`](varunetra-backend/src/controllers/spillController.js)).
  * `GET /api/v1/spills/:spill_id/culprits` — Returns reported/attributed vessels for a spill.
  * `GET /api/v1/vessels?w=&s=&e=&n=` & `GET /api/v1/vessels/:mmsi` — Returns viewport-filtered live AIS vessel GeoJSON streamed from `AISStream.io` WebSockets with vessel-type classification and 30-minute stale purging ([`ais.js`](varunetra-backend/src/routes/ais.js)).
  * `GET /api/v1/events/stream` — Server-Sent Events (SSE) stream broadcasting live Redis `varunetra:events` pipeline updates (`slicks.detected`, `slicks.aged`, `slick.attributed`, `pipeline.failed`) via [`redisPubSub.js`](varunetra-backend/src/services/redisPubSub.js).

---

## 3D Frontend (`varunetra-frontend/`)

* Built with **Next.js 16.4.3**, **React 19.2.4**, **TypeScript 5**, **Tailwind CSS v4**, and **MapLibre GL JS 6.7.0** (3D globe projection + Terrarium DEM terrain).
* Includes clustered low-zoom slick indicators, high-resolution polygon rendering, the slide-over **`OilSlickInspector`** (`Info`, `Age`, `Path`, `Ships` tabs + JSON export), animated WebGL NOAA GFS wind streamlines, ocean current overlays, Sentinel-1 XYZ tile proxy, and SSRF-guarded server routes.
* See [`varunetra-frontend/README.md`](varunetra-frontend/README.md) and [`varunetra-frontend/DOCKER.md`](varunetra-frontend/DOCKER.md) for deployment details.

---

## Quickstart

### 1. Backend (`varunetra-backend/`)
```powershell
cd varunetra-backend
Copy-Item .env.example .env   # Fill in DATABASE_URL and AISSTREAM_KEY
npm install
npm run prisma:generate
npm run dev
```

### 2. Frontend (`varunetra-frontend/`)
```powershell
cd varunetra-frontend
Copy-Item .env.example .env.local   # Set NEXT_PUBLIC_VARUNETRA_API_URL
npm install
npm run dev
```

### 3. Pipeline (`varunetra-pipeline/`)
Requires **ESA SNAP** (`gpt` on `PATH`), the trained checkpoint at `model/best_model.pth`, Redis 7 (`docker compose -f docker-compose.queue.yml up -d`) for Queue + Pub/Sub mode, and separate virtual environments for Part 1 / Stage 5 and Stages 6–9 (Parcels 3). See [`varunetra-pipeline/README.md`](varunetra-pipeline/README.md) and [`varunetra-pipeline/RUN_GUIDE.md`](varunetra-pipeline/RUN_GUIDE.md) for queue worker commands, pre-flight checks (`src/tools/check_setup.py`), and tests (`python -m pytest tests/test_queue_pubsub.py -v`).

---

## Notes & Attribution
* **Attribution:** `varunetra-frontend/` extends the MIT-licensed [`simplifaisoul/varunetra`](varunetra-frontend/LICENSE) MapLibre/OSINT base with Sentinel-1 SAR, oil-slick inspection, ocean-current, and AIS tracking modules.
* **Caveat:** Stage 9 vessel rankings produce **relative likelihoods** dependent on AIS coverage and forcing resolution—they are investigative leads, not definitive proof of culpability.
