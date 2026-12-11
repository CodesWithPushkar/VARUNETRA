# VARUNETRA

**Automated Marine Oil-Slick Detection, Drift Backtracking & Vessel Attribution Platform**

VARUNETRA is an end-to-end geospatial and machine-learning system that detects marine oil slicks from **Sentinel-1 Synthetic Aperture Radar (SAR)** imagery, filters lookalikes using meteorology and spatial clustering, estimates slick age via **Okubo/Fay** spreading physics, backtracks particle trajectories using **Parcels v3** with ocean currents and winds, ranks candidate culprit vessels from **AIS** telemetry, and visualizes everything in a 3D **MapLibre GL JS** command interface.

---

## Architecture Overview

```mermaid
flowchart LR
    CDSE["Copernicus CDSE\n(Sentinel-1 IW GRD)"] --> P1["Part 1 Pipeline\n(Stages 1-4: SNAP + U-Net + Wind/Cluster Filter)"]
    Model["model-train-code\n(PyTorch ResNet-34 U-Net / ONNX)"] --> P1
    P1 --> DB[("Neon PostgreSQL\n(varunetra-schema)")]
    DB --> P2["Part 2 Pipeline\n(Stages 5-9: Age + Parcels v3 Backtrack + AIS Rank)"]
    Forcing["CMEMS Currents + ERA5 Wind\n& AIS (Neon / CSV / DMA)"] --> P2
    P2 --> DB
    DB --> API["varunetra-backend\n(Express 5 + Prisma 6 + AISStream WS)"]
    API --> UI["varunetra-frontend\n(Next.js 16 + MapLibre GL 6.7.0 3D Globe)"]
```

---

## Repository Structure

| Directory | Purpose | Stack |
|---|---|---|
| [`model-train-code/`](model-train-code/) | SAR patch preprocessing, ResNet-34 U-Net training, leakage verification, and ONNX export | PyTorch, `segmentation-models-pytorch`, Albumentations, HDF5, ONNX |
| [`varunetra-pipeline/`](varunetra-pipeline/) | Decoupled 2-part, 9-stage SAR acquisition, inference, filtering, aging, backtracking, and AIS ranking pipeline | Python, ESA SNAP (`gpt`), Rasterio, GeoPandas, Parcels v3, xarray, `psycopg2` |
| [`varunetra-backend/`](varunetra-backend/) | REST API with 24h GeoJSON caching, LinearRing validation, and live AISStream.io WebSocket ingestion | Node.js, Express 5, Prisma 6, `ws`, PostgreSQL |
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

The pipeline is split into two independent parts coordinated through Neon PostgreSQL (see [`varunetra-pipeline/RUN_GUIDE.md`](varunetra-pipeline/RUN_GUIDE.md)):

### Part 1 — Detection & Ingestion ([`pipeline.py`](varunetra-pipeline/pipeline.py))
1. **Stage 1 — SAR Download ([`stage-1/download_sar.py`](varunetra-pipeline/stage-1/download_sar.py)):** Queries Copernicus Data Space Ecosystem (CDSE) OData API via OAuth2 and downloads the newest matching Sentinel-1 `IW_GRDH_1S` product for each target in `targets.csv`.
2. **Stage 2 — ESA SNAP Preprocessing ([`stage-2/preprocess_snap.py`](varunetra-pipeline/stage-2/preprocess_snap.py)):** Executes headless `gpt` XML graphs (`myGraph1.xml`, `myGraph2.xml`) for Precise Orbit application, GRD Border & Thermal Noise Removal, `Sigma0` (`VH`/`VV`) calibration, Refined Lee `7×7` speckle filtering, `EPSG:4326` Ellipsoid Correction, and dB conversion into a verified 2-band GeoTIFF.
3. **Stage 3 — Tiled Inference & Polygonization ([`stage-3/sweep_scene.py`](varunetra-pipeline/stage-3/sweep_scene.py)):** Streams large GeoTIFFs in `2048×2048` Rasterio windows, masks land via `global_land_mask` with binary dilation buffering (`LAND_BUFFER_ITERS = 10`), runs `512×512` U-Net inference, filters connected components (`min_pixels = 500`), and exports vectorized GeoJSON polygons.
4. **Stage 4 — False-Positive Filtering ([`stage-4/filter_false_positives.py`](varunetra-pipeline/stage-4/filter_false_positives.py)):**
   * Fetches/interpolates hourly 10m wind speeds from **Open-Meteo** (batched, disk-cached, exponential backoff) and rejects calm-water lookalikes (`wind < 1.0 m/s`).
   * Runs Union-Find single-linkage spatial clustering (`10 km` radius) to reject dispersed weather/wind-front swarms (`>= 15` blobs spanning `>= 5 km`).
   * Writes clean slicks + `filter_audit.csv`, then [`store_slicks.py`](varunetra-pipeline/store_slicks.py) inserts pending rows into Neon (`spills`).

### Part 2 — Aging, Backtracking & Vessel Ranking ([`part2_run.py`](varunetra-pipeline/part2_run.py), [`stage-6-9/run_stages.py`](varunetra-pipeline/stage-6-9/run_stages.py))
5. **Stage 5 — Physics-Based Slick Aging ([`stage-5/estimate_age.py`](varunetra-pipeline/stage-5/estimate_age.py)):** Estimates bounded age `[min_age_hr, est_age_hr, max_age_hr]` using a 72h ERA5 storm-mixing cutoff (`wind > 11 m/s`) and local equal-area (`local_laea`) morphology:
   * `L/W > 4` → **Vessel Wake** (Okubo cross-width diffusion).
   * `L/W <= 4` → **Drifting Patch** (Fay 1969 surface-tension/viscous spreading law).
6. **Stage 6 — Metocean Forcing ([`stage-6/fetch_forcing.py`](varunetra-pipeline/stage-6/fetch_forcing.py)):** Downloads, caches, and normalizes hourly **Copernicus Marine (CMEMS)** surface currents (`uo`, `vo`) and **CDS ERA5** 10m winds (`u10`, `v10`).
7. **Stage 7 — Backward Lagrangian Tracking ([`stage-7/backtrack.py`](varunetra-pipeline/stage-7/backtrack.py)):** Uses **Parcels v3** to seed `1,000` particles inside each slick polygon and advect them backward up to `72 h` (`dt = 10 min`) using `AdvectionRK4` currents, `3%` windage drift, and `10 m²/s` isotropic diffusion.
8. **Stage 8 — AIS Ingestion & Cleaning ([`stage-8/ais_source.py`](varunetra-pipeline/stage-8/ais_source.py)):** Loads AIS telemetry from Neon (`ais_positions`), MarineCadastre CSVs, or Danish Maritime Authority (DMA) daily `aisdk-YYYY-MM-DD.csv` archives, filtering invalid speeds (`> 50 kn`) and implied-speed trajectory glitches (`> 60 kn`).
9. **Stage 9 — Probabilistic Vessel Ranking ([`stage-9/rank_vessels.py`](varunetra-pipeline/stage-9/rank_vessels.py)):** Scores each vessel's interpolated AIS track against the backtracked particle cloud via a time-varying 2D Gaussian kernel incorporating spatial resolution (`sigma0`), advection uncertainty growth (`sigma_u * age`), and AIS gap uncertainty (`sigma_v`), outputting relative probabilities `P(v)`, `P(none)`, origin heatmaps, and Neon records.

---

## Backend API (`varunetra-backend/`)

* **Endpoints:**
  * `GET /api/v1/spills` & `GET /api/v1/slicks` — Returns a MapLibre-ready GeoJSON `FeatureCollection` from a 24h in-memory cache with per-feature `Polygon`/`MultiPolygon` LinearRing validation ([`spillController.js`](varunetra-backend/src/controllers/spillController.js)).
  * `GET /api/v1/spills/:spill_id/culprits` — Returns reported/attributed vessels for a spill.
  * `GET /api/v1/vessels?w=&s=&e=&n=` & `GET /api/v1/vessels/:mmsi` — Returns viewport-filtered live AIS vessel GeoJSON streamed from `AISStream.io` WebSockets with vessel-type classification and 30-minute stale purging ([`ais.js`](varunetra-backend/src/routes/ais.js)).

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
Requires **ESA SNAP** (`gpt` on `PATH`), the trained checkpoint at `model/best_model.pth`, and separate virtual environments for Part 1 / Stage 5 and Stages 6–9 (Parcels 3). See [`varunetra-pipeline/RUN_GUIDE.md`](varunetra-pipeline/RUN_GUIDE.md) for full setup, pre-flight checks (`check_setup.py`), and execution commands.

---

## Notes & Attribution
* **Attribution:** `varunetra-frontend/` extends the MIT-licensed [`simplifaisoul/varunetra`](varunetra-frontend/LICENSE) MapLibre/OSINT base with Sentinel-1 SAR, oil-slick inspection, ocean-current, and AIS tracking modules.
* **Caveat:** Stage 9 vessel rankings produce **relative likelihoods** dependent on AIS coverage and forcing resolution—they are investigative leads, not definitive proof of culpability.
