# London Bus Delay & Disruption Prediction System (IACD PL1 / PL2)

> **READ THIS FIRST**: Read this document thoroughly before proposing code changes,
> writing pipelines, or training models. It provides the definitive ground truth,
> architectural consensus, and critical pitfalls to avoid.

---

## 1. Operating Guidelines & Critical Pitfalls

Adhere to the following rules.

### ⚠️ Pitfall 1: Legacy Code in `exploratory_phase_code/` is NOT for London
- The folder `exploratory_phase_code/` contains an early exploratory prototype (`API.ipynb`, `Modelo.ipynb`, `avl_recolha_20261023.csv`, `paragens_kinch.csv`).
- **CRITICAL**: This early prototype queried BODS Dataset 464, which belongs to **Kinchbus in Loughborough (East Midlands)**, not London.
- Furthermore, `API.ipynb` used heuristic index-matching (`passo = len(eastings) // num_paragens`) and British National Grid projection (`EPSG:27700`).
- **Rule**: Do **NOT** reuse or extend the coordinate mapping in `exploratory_phase_code/` for London routes. Use the production-ready test suite and patterns established in `tests_api/`.

### ⚠️ Pitfall 2: BODS SIRI-VM Does NOT Provide Pre-Calculated Delays
- Queries to BODS (`operatorRef=TFLO`) return over 7,400 active London buses, but the `<siri:Delay>` tag is **unpopulated (null)** for TfL vehicles.
- **Rule**: Delay cannot be read directly from the feed. Your pipeline must compute delay by comparing observed vehicle arrival timestamps against scheduled arrival times or baseline headway intervals.

### ⚠️ Pitfall 3: Static Timetables Come from TfL, NOT BODS
- Querying BODS for static schedules under `noc=TFLO` returns 0 datasets because Transport for London publishes its master route sequences and timetables via its own open data service.
- **Rule**: Use the **TfL Unified API** (`api.tfl.gov.uk`) for ordered stop sequences, stop names, ATCO codes (`4900*`), and native WGS84 GPS coordinates (`lat`, `lon`).

### ⚠️ Pitfall 4: Coordinate Reference Systems (CRS)
- Do **NOT** convert British National Grid Easting/Northing coordinates.
- **Rule**: Both BODS SIRI-VM (`<siri:VehicleLocation>`) and TfL Unified API (`lat`, `lon`) provide standard **WGS84 (EPSG:4326)** decimal degrees.

### ⚠️ Pitfall 5: BODS `lineRef` Query Parameter Mismatch
- Querying BODS SIRI-VM with `?lineRef=38` filters on TfL's internal numeric route identifier, **NOT** the public passenger line number. For instance, `lineRef=38` actually returns buses for route W6 in Enfield (6–10 km north of route 38).
- **Rule**: Do **NOT** filter by `lineRef` in the BODS query URL. Instead, fetch the entire London fleet (`operatorRef=TFLO`) and filter client-side using `PublishedLineName == "38"`.

<!-- CHANGED: new Pitfall 6 -->
### ⚠️ Pitfall 6: `direction_ref` Vocabulary Mismatch

`vehicle_observations.direction_ref` stores BODS' raw `DirectionRef` value, which is
`"1"` or `"2"`. `route_stops.direction` stores TfL's vocabulary, which is
`"outbound"` or `"inbound"`. **These do not join.**

The mapping is now formalised (verified 2026-12-06 on lines 38/73/158, 1,137
observations): `"1"` = `outbound`, `"2"` = `inbound`. It lives in one place,
`Demo/contract.py` (`DIRECTION_REF_TO_TFL`, `tfl_direction()`), and the collector
translates it **at ingestion** into the `vehicle_observations.direction` column.
Older databases get the column and its values the next time `collector.py` opens them.

**Rule**: join and group on `vehicle_observations.direction`, never on
`direction_ref`. A query like `WHERE v.direction_ref = r.direction` silently
returns **zero rows**. Do not scatter `CASE WHEN direction_ref = '1' ...` through
PL2 code; import `tfl_direction` instead.
<!-- /CHANGED -->

<!-- CHANGED: new Pitfall 7 -->
### ⚠️ Pitfall 7: `nearest_stop` is a Landmark, Not a Match

`matcher.py` outputs a `nearest_stop` field per vehicle. **Do not use it to
identify "the stop the bus is approaching."** Use `seg_to` (the end of the matched
segment) for delay and ETA calculations.

- `nearest_stop` is the closest stop **on the matched branch** (see §7.2). A bus
  that has just passed a stop is still nearest to it, and on loop routes it may be
  a stop elsewhere on the loop rather than the one physically ahead.
- `seg_to` is the end of the segment the bus is **currently travelling on** — that
  is the correct "next stop" for arrival-time and delay computation. The matched
  branch is the bus's own direction (from `direction_ref`), so `seg_to` is the stop
  ahead even where both directions share a road.

On the pilot routes `nearest_stop` is almost always `seg_from` or `seg_to`, whichever
is closer, so it is the stop ahead only about half the time (321 of 722 distinct
reports on 2026-12-06; 400 were `seg_from`). Use `seg_to` uniformly to eliminate the
whole class of bug.

**Consequence for PL2**: read `seg_to_atco`, `seg_t` and `route_arc_m` from the
`vehicle_matches` table (§7.3), or `nearest_segment.to_atco` / `nearest_segment.t` /
`route_arc_m` from `matches_*.json` — **not** `nearest_stop.atco_code`. To find when a
bus passed a stop, compare `route_arc_m` with the stop's position from
`PreparedBranch.stop_positions_m` (same scale: metres from the branch's first stop).
<!-- /CHANGED -->

---

## 🎯 2. Project Vision & System Goals

Derived from the official project canvas (`IACD_PL1_Project_Vision_Canvas (5).docx`):

- **Problem**: London bus passengers and TfL traffic controllers face unpredictable bus delays and lack early visibility into network disruptions, leading to excessive waiting times and reactive control actions.
- **Target Users**: Transport for London (London Buses, Network Management / Traffic Control), contracted bus operators, and daily passengers.
- **AI / ML Capability**:
  1. **ETA Regression / Travel Time Forecasting**: Predict segment travel times and arrival times (ETA in minutes) for active buses.
  2. **Anomaly / Disruption Detection**: Identify bottlenecks and high-risk delay propagation **15–30 minutes before severe disruption occurs**, producing disruption alerts with explanatory indicators.
- **Evaluation Baseline**: TfL Countdown arrival predictions (`/Line/{id}/Arrivals`) serve as the official benchmark baseline for MAE and RMSE backtesting.

---

## 🏗️ 3. System Architecture (Hybrid Design)

The project uses a **hybrid architecture** that combines the nationwide GPS vehicle tracking of BODS with the high-fidelity route topology and arrival baselines of TfL:

```mermaid
flowchart TD
    subgraph External_APIs [External Data Sources]
        BODS["BODS SIRI-VM Feed<br/>(Live GPS, polled every 25 s)"]
        TFL_TOPO["TfL Unified API: Route Sequence<br/>(Static Ordered Stops & WGS84 Coords)"]
        TFL_ARR["TfL Unified API: Line Arrivals<br/>(Countdown Prediction Baseline)"]
        TFL_DIS["TfL Unified API: Bus Disruptions<br/>(Active Incidents & Roadworks)"]
    end

    subgraph Data_Pipeline [Ingestion & Processing Layer]
        WORKER["Continuous Collector Worker<br/>(Polls BODS every 25 s, BODS_POLL_INTERVAL_S)"]
        MATCHER["Spatial Route Matcher<br/>(Snaps GPS to Nearest Segment)"]
        FEATURES["Feature Engineering<br/>(Speed, Segment Delay vs Medians, Buses Ahead, Headway, Time of Day)"]
        STORAGE[("Storage<br/>PostgreSQL runtime / SQLite training snapshots")]
    end

    subgraph ML_Layer [Machine Learning & Serving Layer]
        MODEL["ML Inference Engine<br/>(Travel Time Regression & Anomaly Classifier)"]
        BENCHMARK["Baseline Evaluator<br/>(Model vs TfL Countdown MAE/RMSE)"]
        ALERTS["Early Warning Alert Engine<br/>(15-30 min Disruption Warnings)"]
        INFER["Live Inference Worker<br/>(worker.py, every 10 s, T17)"]
        API_SVC["Prediction API & Dashboard<br/>(FastAPI, one alert per bus, T16)"]
    end

    BODS --> WORKER
    TFL_TOPO --> MATCHER
    TFL_ARR --> BENCHMARK
    TFL_DIS -->|"context only, not a feature"| STORAGE

    WORKER --> STORAGE
    STORAGE --> MATCHER --> FEATURES --> MODEL
    MODEL --> BENCHMARK
    STORAGE --> INFER
    MODEL --> INFER --> API_SVC --> ALERTS
```

---

## 📁 4. Repository Structure

```
IACD/
├── README.md                                  # This file: Primary developer guide
├── IACD_PL1_Project_Vision_Canvas (5).docx    # Official PL1 Project Vision Canvas document
├── docker-compose.yml                         # Collector, Countdown, worker, API and PostgreSQL (T05, T15, T17, §8)
├── .env.example                               # Settings (copy to .env; BODS_API_KEY, POSTGRES_PASSWORD)
├── infra/
│   └── postgres/
│       ├── schema.sql                          # Operational database schema (T05)
│       └── migrate_sqlite_to_postgres.py       # Initial copy migration (T05)
├── .dockerignore                              # Allow-list of files sent to Docker builds
├── requirements.txt                           # Pinned dependencies of Demo/
│
├── docs/
│   ├── data_contract.md                       # Team data contract (T02, Portuguese): keys, time rules, delay definitions
│   ├── dicionario_dados.md                    # ETA dataset dictionary (T11, Portuguese): samples, split, columns
│   ├── modelos.md                             # Models (Portuguese): ETA (T12), delay risk (T13), backtest (T18)
│   ├── relatorio_ml.md                        # ML and data report (T22, Portuguese): data, labels, results by line, drift, defence
│   ├── servico_inferencia.md                  # Inference worker and alert lifecycle (T17, T16, Portuguese)
│   ├── cobertura_dados.md                     # Data coverage report and frozen snapshot (T09, Portuguese)
│   ├── persistencia.md                        # PostgreSQL migration, retention and recovery (T05, Portuguese)
│   ├── demo.md                                # Demo and defence script for 18 Dec: live flow, failure demo, backup, Q&A (T23, Portuguese)
│   └── validacao.md                           # End-to-end validation, latency, resilience, quotas, secrets (T20, Portuguese)
│
├── Api_service/                               # Inference API and dashboard (FastAPI; T08, T14, T16; code in Portuguese)
│   ├── Dockerfile                             # API image (iacd/api)
│   ├── requirements.txt                       # Pinned dependencies (requirements-dev.txt adds the test tools)
│   ├── app/
│   │   ├── main.py                            # Endpoints: /health, /predictions, /alerts, /lines, /vehicles, dashboard
│   │   ├── repository.py                      # Predictions (fetched_at / predicted_at), alerts, retention: PostgreSQL in Compose, SQLite predictions.db locally
│   │   ├── alerts.py                          # Alert lifecycle: one per bus, hysteresis, expiry (T16)
│   │   ├── vehicles.py                        # Live buses, read-only from the collector's tables (PostgreSQL in Compose, bus_data.db locally)
│   │   ├── weather.py                         # Optional weather context (/weather, alert reasons; no dashboard card since 16 Dec) with OPENWEATHER_API_KEY; out of scope since 7 Dec, not a model input
│   │   ├── seed.py                            # Mock predictions for the T08 demo (marked is_mock and shown as such)
│   │   ├── config.py, schemas.py, status.py   # Settings from the environment, request/response models, worker status
│   │   └── static/dashboard.html              # Dashboard, with the TfL / OS / OGL attribution footer
│   └── tests/                                 # API tests (run in Docker, §8)
│
├── Demo/                                      # Functional ingestion and spatial matching demo pipeline
│   ├── contract.py                            # Shared data rules: direction mapping, staleness, storage location
│   ├── storage.py                             # PostgreSQL adapter for the Compose services (IACD_DB_BACKEND=postgres); SQLite stays the default (T05)
│   ├── tests/                                 # Unit tests (python -m unittest discover -s Demo/tests)
│   │   ├── test_collector.py                  # Contract rules, BODS parsing, migration, raw archive
│   │   ├── test_matcher.py                    # Direction choice, staleness, repeated reports, stop positions
│   │   ├── test_countdown.py                  # Countdown storage, cached-response skipping, disruptions
│   │   ├── test_arrivals.py                   # Track cleaning, passage interpolation, departures
│   │   ├── test_features.py                   # Median fallbacks, leave-one-day-out, no leakage, split, end to end
│   │   ├── test_eta_model.py                  # Targets, clipping, save/load, categories, inner split, metrics, CLI
│   │   ├── test_risk_model.py                 # Calibration, selection, save/load, alert metrics, API rule, CLI
│   │   ├── test_worker.py                     # Live cycle, payload, freshness, model pairing and swap, API failures
│   │   ├── test_backtest.py                   # Alert replay, episode matching, bootstrap, first fetches, CLI
│   │   ├── test_drift.py                      # PSI, service days and splits, per-day errors, warnings, CLI
│   │   ├── test_coverage.py                   # Coverage report, gaps, snapshot and its hash
│   │   ├── test_validation.py                 # Latency, episodes, freshness probe, quotas, secrets scan, redaction
│   │   ├── test_resilience.py                 # Fault-test safety, recovery times, scenario checks, report
│   │   ├── test_storage.py                    # Database layer: row contract, backend opt-in, SQLite rollback, PostgreSQL parameters
│   │   └── test_healthcheck.py                # Docker health checks
│   ├── Dockerfile                             # Image for collector.py, countdown.py and worker.py (T15, T17)
│   ├── healthcheck.py                         # Freshness checks used by the Compose health checks
│   ├── collector.py                           # Hybrid ingestion worker (BODS SIRI-VM + TfL Route Sequences & Polylines)
│   ├── countdown.py                           # TfL Countdown predictions & line disruptions logger (T04)
│   ├── arrivals.py                            # Observed stop passages from matched GPS reports (T07)
│   ├── features.py                            # Features and ETA dataset with chronological split (T11)
│   ├── eta_model.py                           # ETA model: baselines, gradient boosting, evaluation, artifact (T12)
│   ├── risk_model.py                          # Delay-risk model: calibrated classifier, alert thresholds (T13)
│   ├── worker.py                              # Live inference: new GPS reports → ETA + delay risk → API (T17)
│   ├── backtest.py                            # Backtest of the saved models vs Countdown, with an alert replay (T18)
│   ├── drift.py                               # Drift report: errors and labels per service day, training vs test PSI (T22)
│   ├── coverage.py                            # Data coverage report and frozen snapshot with SHA-256 (T09)
│   ├── validation.py                          # Read-only end-to-end check of the running stack: latency, freshness, quotas, secrets (T20)
│   ├── resilience.py                          # Scripted faults on a throwaway stack: recovery, persistence, settings (T20)
│   ├── report_md.py                           # Shared Markdown/JSON report helpers (numbers in Portuguese format)
│   ├── matcher.py                             # Geodesic spatial snapping to road polylines/links & progress calculator
│   ├── backfill_geometry.py                   # Offline extractor populating route_geometry from cached TfL JSON
│   ├── inspect_db.py                          # SQLite database schema, row counts, & proximity diagnostic tool
│   └── data/                                  # Pipeline storage directory
│       ├── bus_data.db                        # SQLite database (raw_payloads, route_stops, route_geometry, vehicle_observations)
│       ├── raw/                               # Raw BODS XML and TfL JSON response payloads
│       ├── datasets/                          # Exported ETA datasets and medians (features.py; not in Git)
│       └── models/                            # ETA and risk model artifacts (under IACD_DATA_DIR, not in Git)
│
├── tests_api/                                 # Validated API capability testing suite
│   ├── __init__.py
│   ├── config.py                              # Central configuration (URLs, pilot lines; BODS key from BODS_API_KEY)
│   ├── test_01_bods_avl.py                    # BODS SIRI-VM feed latency, schema, & coverage
│   ├── test_02_tfl_topology.py                # TfL route sequences, stop points, & coordinates
│   ├── test_03_rate_limits.py                 # Rate limit burst testing & polling safety
│   ├── test_04_ground_truth.py                # TfL Countdown arrivals ground-truth verification
│   ├── test_05_disruptions.py                 # TfL live disruption notices & incident mapping
│   └── run_all_tests.py                       # Master test runner (outputs report & JSON)
│
├── reports/                                   # Evaluation results and documentation
│   ├── api_capability_report.md               # Scorecard and answers to Canvas Section H questions
│   ├── api_capability_results.json            # Machine-readable test metrics and latencies
│   ├── coverage_20261214T002631Z.md/.json     # Coverage at the freeze, with the snapshot's SHA-256 (T09)
│   ├── coverage_20261214T220441Z.md/.json     # Final coverage report on the frozen snapshot (T09)
│   ├── backtest_20261214T220555Z.md/.json     # Final backtest of the evaluation models (T18)
│   ├── drift_20261214T221315Z.md/.json        # Final drift report (T22)
│   └── t19/                                   # Kubernetes deployment evidence (T19)
│
└── exploratory_phase_code/                    # LEGACY exploratory prototype (DO NOT use for London)
    ├── API.ipynb                              # Legacy Kinchbus BODS notebook
    ├── API_Test.ipynb                         # Legacy XML extraction experiments
    ├── Modelo.ipynb                           # Legacy Kinchbus binary delay classification
    ├── avl_recolha_20261023.csv               # Legacy raw data for Kinchbus (Loughborough)
    ├── paragens_kinch.csv                     # Legacy Kinchbus stops
    ├── paragens_com_coordenadas.csv           # Legacy heuristically mapped stops
    ├── passagens_detetadas_avl.csv            # Legacy detected passings
    └── modelo_autocarros.pkl                  # Legacy pickled model
```

---

## 🚍 5. Pilot Routes Specification

For the initial prototype and pilot evaluation (V0/V1), 3 representative London bus routes were selected across distinct corridors:

| Route | Operating Corridor | Outbound Stops | Inbound Stops | Active Buses (Typical) | Key Characteristics |
| :---: | :--- | :---: | :---: | :---: | :--- |
| **38** | Clapton Pond $\leftrightarrow$ High Holborn / Museum Street (was Victoria until Nov 2026) | 30 | 33 | ~15–35 | High-frequency trunk route through Central London; severe congestion risk. |
| **73** | Stoke Newington $\leftrightarrow$ Oxford Circus | 32 | 34 | ~20–25 | Heavy radial corridor through Islington and King's Cross. |
| **158** | Chingford Mount $\leftrightarrow$ Stratford Bus Station | 44 | 44 | ~20–30 | East London orbital route connecting major residential and transit hubs. |

Stop counts are from TfL Route Sequence on 2026-12-06. TfL changes routes (route 38
lost 14 outbound stops between October and December), so the collector refreshes the
topology at every start and deletes stops that are no longer in the sequence.

---

## 🌐 6. API Reference & Authentication

### 6.1 Bus Open Data Service (BODS)
- **Base URL**: `https://data.bus-data.dft.gov.uk/api/v1/`
- **Authentication**: Header `Authorization: Token <API_KEY>`. The key comes from the `BODS_API_KEY` environment variable (`.env` for Docker Compose); it is never stored in the code. `Demo/collector.py` refuses to poll without it, and `tests_api/config.py` warns.
- **Key Endpoints**:
  - `GET /datafeed/?operatorRef=TFLO`: Ingests all active London vehicles (~7,400+ buses, ~6.5 MB XML).
  - `GET /datafeed/?operatorRef=TFLO&lineRef={line}`: Ingests active vehicles for a specific line.
  - `GET /datafeed/?boundingBox={minLon},{minLat},{maxLon},{maxLat}`: Queries within a geographic box.
- **Recommended Polling Interval**: `20 seconds` (prevents unnecessary bandwidth usage while maintaining position freshness).

### 6.2 Transport for London (TfL) Unified API
- **Base URL**: `https://api.tfl.gov.uk/`
- **Authentication**: Free public open access (allows 50 requests/min without a key; optional `app_key` parameter for higher quotas).
- **Key Endpoints**:
  - `GET /Line/{id}/Route/Sequence/{direction}`: Returns ordered stop sequences, stop ATCO IDs, and WGS84 coordinates (`direction` is `inbound` or `outbound`).
  - `GET /Line/{id}/Arrivals`: Live Countdown arrival predictions (`timeToStation`, `expectedArrival`, `vehicleId`, `stationName`) up to 30 minutes ahead.
  - `GET /Line/Mode/bus/Disruption`: Live bus incident reports, roadworks, and route diversions.
- **Recommended Polling Interval**:
  - Route Sequence: Query once on startup / cache daily (static topology).
  - Arrivals: Poll every `30 seconds` for real-time model evaluation against Countdown baselines.

---

## 🚀 7. Demo Ingestion & Spatial Matching Pipeline (`Demo/`)

The `Demo/` directory contains the functional prototype for the data ingestion and spatial route snapping layers specified in the system architecture (README §3). It operationalizes the first two foundational requirements of the PL2 roadmap.

### 7.1 Architecture Role & Data Flow

The diagram below describes the historical training pipeline over SQLite. In the operational Compose stack, the collector, Countdown logger, worker and API share PostgreSQL (T05); training still uses the frozen SQLite dataset.

```
BODS SIRI-VM (XML) ──────┐
                         ├──► Demo/collector.py ──► Demo/data/bus_data.db (SQLite)
TfL Unified API (JSON) ──┘                               │      ▲
                                                         │      └── Demo/countdown.py ◄── TfL Arrivals & Disruption
                                                         ▼
                                                 Demo/matcher.py ──► vehicle_matches ──► Demo/arrivals.py ──► observed_arrivals
                                                                                    └──► Demo/features.py ──► datasets/eta_*.csv.gz
                                                                                                                ▼
                                                                                      models/eta_*.joblib ◄── Demo/eta_model.py
                                                         ▲
                                                 Demo/inspect_db.py (Sanity & Quality Audits)
                                                 Demo/coverage.py   (Coverage Report & Frozen Snapshot, T09)
```

### 7.2 Scripts in `Demo/`

#### 1. `collector.py` (Continuous Ingestion Worker)
- **Purpose**: Ingests TfL topology and BODS GPS telemetry into PostgreSQL in Compose or SQLite for historical host collection, with an optional raw archive.
- **Core Operations**:
  - **Static Topology & Road Geometry Bootstrap**: Fetches ordered stop sequences, stop names, ATCO codes, and native WGS84 coordinates for pilot routes (38, 73, 158) in both `inbound` and `outbound` directions via TfL `/Line/{id}/Route/Sequence/{direction}`, upserting stops into `route_stops` and parsing true road polylines from `lineStrings` into `route_geometry`.
  - **BODS SIRI-VM Polling**: Periodically fetches the active London fleet (`operatorRef=TFLO`, ~7,400+ vehicles) every 25 seconds.
  - **Client-Side Route Filtering**: Bypasses the BODS `?lineRef=` query parameter bug (which queries internal numeric route IDs) by filtering client-side on `PublishedLineName in ["38", "73", "158"]`.
  - **Raw Payload Archiving**: Stores complete unparsed responses in `data/raw/` (`bods_tflo_<ts>.xml`, or `.xml.gz` with `--raw gzip`, and `tfl_sequence_<line>_<dir>_<ts>.json`) and indexes them in the `raw_payloads` table.
  - **Normalized Storage**: Populates `vehicle_observations` with GPS coordinates (`lat`, `lon`), bearing, recorded timestamp, vehicle reference, route identifiers, the TfL `direction`, and the trip fields `vehicle_journey_ref`, `origin_ref`, `destination_ref` and `origin_aimed_departure` (scheduled departure from the first stop).
  - **Shared contract**: direction mapping, staleness limit, storage location and other data rules come from `Demo/contract.py`; the team-facing description is `docs/data_contract.md` (Portuguese).
- **CLI Commands**:
  ```powershell
  python Demo/collector.py --once             # Single-cycle fetch (recommended for demos/testing)
  python Demo/collector.py                    # Continuous polling daemon (every 25s; Ctrl+C to exit)
  python Demo/collector.py --skip-topology    # Poll vehicles without re-fetching static topology
  python Demo/collector.py --raw gzip         # Archive raw BODS XML gzipped (~0.6 MB/cycle instead of ~6.8 MB)
  python Demo/collector.py --raw none         # Don't archive raw BODS XML at all
  python Demo/collector.py --backfill-raw     # Fill trip/direction fields of existing rows from the raw archive (no network)
  ```
  `--skip-topology` reuses cached topology in `route_stops`; useful after a first `--once` has already populated the table.
- **BODS key**: set `BODS_API_KEY` before polling (`$env:BODS_API_KEY = "<key>"`); see §6.1.
- **Long collection runs**: set `IACD_DATA_DIR` so the database and raw archive live outside the OneDrive-synced repository, and point the API at the same file:
  ```powershell
  $env:BODS_API_KEY  = "<key>"
  $env:IACD_DATA_DIR = "C:\IACD_data"
  python Demo/collector.py --raw gzip
  # API (Api_service): $env:BUS_DATA_DB = "C:\IACD_data\bus_data.db"
  ```

#### 2. `matcher.py` (Spatial Route Matcher, T06)
- **Purpose**: Places each GPS observation on the route of the bus's own direction: the stops before and after it, progress between them, distance along the route and distance from the road.
- **Core Operations**:
  - **Direction first**: the bus is matched only against branches of its reported direction (`direction`, or `direction_ref` mapped with `contract.tfl_direction`). If the direction is missing or unknown, the matcher uses a branch within 100 m whose road heading is within 90° of the bus `bearing`; if none qualifies, the nearest branch of either direction. Each result records the rule used (`direction_source`: `direction_ref` / `bearing` / `all`) and `heading_diff_deg`, the angle between the bus bearing and the road. BODS bearings come in 45° steps, so differences up to ~22° are rounding.
  - **Road shape with straight-line fallback**: positions come from the TfL road shape in `route_geometry`. Each branch is prepared once (`PreparedBranch`): arc lengths, segment headings and each stop's position on the shape, so matching costs ~0.3 ms per bus. If a branch has no shape (older databases), its stops do not project onto the shape in order, or `--no-geometry` is given, straight lines between consecutive stops are used instead (`arc_source` = `stops`).
  - **Outputs per observation**: `seg_from` / `seg_to` (`seg_to` is the next stop), `seg_t` ∈ [0, 1], `route_arc_m` (metres from the branch's first stop, on the same scale as `PreparedBranch.stop_positions_m`), distance from the route, `off_route` (> `OFF_ROUTE_THRESHOLD_M` = 100 m) and `nearest_stop` (closest stop on the matched branch, for display).
  - **Live mode** (default): only the latest collection cycle (`MAX(fetched_at)`), dropping positions older than `contract.LIVE_MAX_STALENESS_S` (300 s) or with no `recorded_at`. Prints a table per line and a summary: off-route count, direction sources, share of buses whose bearing agrees with the road, and ms per bus.
  - **Historical mode** (`--historical`): keeps the first row of each `(vehicle_ref, recorded_at)` (BODS repeats a bus's last report in later cycles), matches every distinct report and writes table `vehicle_matches` (§7.3). Reports already matched by the current `MATCHER_VERSION` are skipped, so it can be re-run while the collector keeps adding data; `--rematch` redoes them. Writes are committed every 500 rows and SQLite waits up to 30 s for the collector's lock.

  > [!NOTE]
  > `nearest_stop` is a **landmark** (for human-readable display), not a **match**.
  > For PL2 delay calculation, use `seg_to` — see §1 Pitfall 7.

- **Supported Modes & CLI Commands** (default database: `contract.DB_PATH`, i.e. `$IACD_DATA_DIR\bus_data.db` or `Demo/data/bus_data.db`):
  - **Live, from SQLite** (opened read-only):
    ```powershell
    python Demo/matcher.py                                   # All lines in route_stops (38, 73, 158)
    python Demo/matcher.py --line 38                         # One line (comma-separated list allowed)
    python Demo/matcher.py --line 38 --direction outbound    # Only vehicles reporting this direction
    python Demo/matcher.py --max-staleness 600               # Keep positions up to 10 min old
    python Demo/matcher.py --line 38 --out-json matches.json # Saves structured results to JSON
    python Demo/matcher.py --line 38 --no-geometry           # Straight lines between stops (baseline comparison)
    python Demo/matcher.py --db C:\IACD_data\bus_data.db     # Another database
    ```
  - **Historical, into `vehicle_matches`** (writes to the database):
    ```powershell
    python Demo/matcher.py --historical --db C:\IACD_data\bus_data.db
    python Demo/matcher.py --historical --since 2026-12-06T18:00 --until 2026-12-07   # recorded_at range, UTC
    python Demo/matcher.py --historical --rematch            # Re-match rows already done
    ```
  - **From Sample JSON Files**:
    ```powershell
    python Demo/matcher.py --stops-json samples/route_38_stops.json --vehicles-json samples/vehicles_38_latest.json
    ```
  - **Export Sample Data** (fresh vehicles of the latest cycle only):
    ```powershell
    python Demo/matcher.py --export-samples --line 38 --out-dir samples/
    ```
  > [!NOTE]
  > On Windows PowerShell terminals with non-UTF8 code pages, prefix execution with `$env:PYTHONIOENCODING="utf-8"` to allow unicode arrow formatting in stdout.

#### 3. `inspect_db.py` (Database Diagnostics & Proximity Auditor)
- **Purpose**: Diagnostic and sanity-checking tool for inspecting database health and route proximity.
- **Core Operations**:
  - **Schema & Table Counts**: Displays column metadata and current row counts for `raw_payloads`, `route_stops`, and `vehicle_observations`.
  - **Observation Inspection**: Dumps active vehicle observations for a target route, showing vehicle IDs, line names, bearings, and coordinates.
  - **Route Bounding Boxes**: Computes coordinate envelopes ($\min / \max$ latitude & longitude) for TfL route stops to verify geographic coverage.
  - **Vehicle-to-Route Proximity Audit**: Computes Haversine distance from each vehicle to the nearest stop on the route, tagging vehicles as `[ON-ROUTE]` ($d < 500\text{ m}$) or `[OFF-ROUTE]` ($d \ge 500\text{ m}$).
- **CLI Commands**:
  ```powershell
  python Demo/inspect_db.py                  # Diagnostic dump for line 38 (default)
  python Demo/inspect_db.py --line 73        # Diagnostic dump for line 73
  ```

#### 4. `backfill_geometry.py` (Offline Geometry Population)
- **Purpose**: Populates the `route_geometry` table directly from cached raw TfL JSON payloads in `Demo/data/raw/` without making new network calls.
- **CLI Commands**:
  ```powershell
  python Demo/backfill_geometry.py
  ```

#### 5. `countdown.py` (Countdown & Disruption Logger, T04)
- **Purpose**: Keeps the history of TfL Countdown predictions, the baseline our model is compared with in the backtest (T18), and of disruptions on the pilot lines. Runs as a separate process next to `collector.py` and writes to the same database, so the GPS collection never stops.
- **Core Operations**:
  - **Arrivals**: `GET /Line/38,73,158/Arrivals` every 30 s (about 630 predictions, up to 30 min ahead). TfL refreshes its predictions about every 30 s, and its CDN serves cached copies, sometimes older than one already received, so a response is stored only when its TfL `timestamp` is newer than every stored one. Raw JSON is archived gzipped (~35 KB per response) unless `--raw none`.
  - **Disruptions**: `GET /Line/{line}/Disruption` for each line every 5 min (the records don't say which line they belong to, hence one call per line). Each distinct disruption is stored once, with `first_seen_at` / `last_seen_at`; every poll is logged in `raw_payloads`, so "no disruption" can be told apart from "not polled".
  - **Joining**: TfL `vehicleId` equals BODS `vehicle_ref` (38 of 38 fresh buses on 2026-12-06) and `naptanId` is the ATCO code. TfL `tripId` matches `vehicle_journey_ref` for only some buses (27 of 41), so join on vehicle and stop. Countdown's prediction at cutoff *t* is the row with the latest `tfl_timestamp` ≤ *t* (`docs/data_contract.md` §6). Timestamps are stored in the `recorded_at` format (`YYYY-MM-DDTHH:MM:SS+00:00`).
  - **Size**: up to ~1.8 million prediction rows (~400 MB in SQLite) and ~100 MB of gzipped raw JSON per day; less at night.
- **CLI Commands** (in a second window, with the same `IACD_DATA_DIR` as the collector):
  ```powershell
  $env:IACD_DATA_DIR = "C:\IACD_data"
  python Demo/countdown.py              # Continuous; Ctrl+C to stop
  python Demo/countdown.py --once       # One arrivals poll and one disruptions poll
  python Demo/countdown.py --raw none   # Don't archive raw JSON (default: gzip)
  ```

#### 6. `arrivals.py` (Observed Stop Passages, T07)
- **Purpose**: Works out when each bus passed each stop, from its matched GPS reports. This is the ground truth that our ETA model and TfL Countdown are both scored against (`docs/data_contract.md` §6). Countdown is never used as the truth.
- **Core Operations**:
  - **Matching first**: runs `matcher.py --historical` for new reports (incremental), unless `--no-match`.
  - **Trips**: groups matches by (`line_ref`, `vehicle_journey_ref`, date of `origin_aimed_departure`), or by vehicle and `origin_aimed_departure` without a journey ref, kept apart per vehicle. A trip keeps the branch most of its reports matched.
  - **Cleaning**: drops off-route reports, reports more than 30 m behind the furthest point already reached, and reports that would need more than 80 km/h. Smaller backward moves (GPS jitter) count as standing still, so a stop is never passed twice.
  - **Passages**: when `route_arc_m` passes a stop's position (`PreparedBranch.stop_positions_m`) between two consecutive reports, the time is interpolated linearly. `gap_s`, the time between those reports, is stored as the uncertainty; passages with `gap_s` > 180 s (`contract.ARRIVAL_MAX_GAP_S`) are dropped.
  - **Departures**: the same interpolation 30 m past the trip's origin stop (`origin_ref`, `contract.DEPARTURE_OFFSET_M`), giving the departure delay against `origin_aimed_departure`.
  - **Checks printed every run**: passages out of order, speed between consecutive passages, share of spanned stops with a passage, departure delay spread, and three trips to check by hand with `--show-trip`. First run (2026-12-06, 55 min of data): 128 trips, 1,080 passages, 26 departures; 0 out of order; median 13 km/h, none above 80 km/h; 95% stop coverage.
  - **Output**: rebuilds table `observed_arrivals` on each run (a few seconds per day of data).
- **CLI Commands**:
  ```powershell
  python Demo/arrivals.py --db C:\IACD_data\bus_data.db                      # Match new reports, rebuild observed_arrivals
  python Demo/arrivals.py --db C:\IACD_data\bus_data.db --show-trip "73|392123|2026-12-06"  # Hand check one trip
  python Demo/arrivals.py --no-match                                          # Use vehicle_matches as it is
  ```

#### 7. `features.py` (Features and ETA Dataset, T11)
- **Purpose**: Builds the training data for the ETA model (T12): one sample per (GPS report at cutoff time *t*, stop further along the same trip that the bus was observed passing within the next 30 min). Target `eta_s` = observed passage − *t*. Column definitions, rules and known limits: `docs/dicionario_dados.md` (Portuguese).
- **Core Operations**:
  - **Same inputs as `arrivals.py`**: runs the matcher for new reports (unless `--no-match`), then reuses `arrivals.load_trips` / `trip_events` in memory, so features and targets come from the same clean tracks and passages. `observed_arrivals` is not rewritten.
  - **Features**: position (`stops_ahead`, `dist_to_stop_m`, `progress`), local time (`hour`, `day_type`), the bus's own recent state (`avg_speed_kmh`, `segment_delay_s`, `headway_s`, `headway_ratio`, `departure_delay_s`), and the road ahead (`hist_travel_s`: sum of historical median segment times, also the T12 baseline; `ahead_delay_s` / `ahead_coverage`: current delay of other buses on those segments).
  - **No leakage**: a passage is only *known* at the report after it. Features only use the bus's own reports up to *t* and other buses' passages known by *t*; this is asserted for every report.
  - **Chronological split**: train = target passage before the split time *S*, test = *t* ≥ *S*, samples straddling *S* are dropped; historical medians use the training period only. `--test-frac 0` keeps everything as training data (the medians loaded by the T17 worker).
  - **Medians without the sample's own day (t11.2)**: a training sample is measured against the medians of the training period without its own service day (04:00–04:00 London), so its own trip and the buses around it are not in its medians, as for a live report. Test samples and the worker use the medians of the whole training period (the saved `history_<stamp>.json`). `--in-sample-medians` gives the earlier t11.1 behaviour, only to compare both on the same data.
  - **Reusable for serving**: `History.from_json`, `report_features` and `target_features` are what the T17 worker calls, so training and serving compute features the same way.
  - **Checks printed every run**: samples by split and line, missing-value shares, target percentiles, and test MAE of `hist_travel_s` and of TfL Countdown (`countdown_eta_s`, joined as in `docs/data_contract.md` §6) on the same samples. First run (2026-12-06, about 2.7 h of data): 66,910 samples in 2.4 s and 166 MB.
  - **Delay-risk samples (T13)**: the same run writes `risk_<stamp>.csv.gz`, one sample per report: `risk_features` (the report's state and the road it should cover in 15 min by the medians) and the label of `risk_label` (own delay over the next 15 min against the medians > 120 s, window cut at the route end, unobserved windows dropped). Columns: `docs/dicionario_dados.md` §8.
  - **Output**: `<IACD_DATA_DIR>/datasets/eta_<stamp>.csv.gz`, `risk_<stamp>.csv.gz` and `history_<stamp>.json` (medians, split time, versions, counts).
- **CLI Commands**:
  ```powershell
  python Demo/features.py --db C:\IACD_data\bus_data.db                           # Last 30% of the time span as test
  python Demo/features.py --db C:\IACD_data\bus_data.db --split-at 2026-12-13T00:00:00Z
  python Demo/features.py --db C:\IACD_data\bus_data.db --test-frac 0 --horizon-min 30
  python Demo/features.py --no-match --no-export                               # Checks only
  python Demo/features.py --db ... --split-at ... --in-sample-medians          # t11.1 medians, for comparison only
  ```

#### 8. `eta_model.py` (ETA Model, T12)
- **Purpose**: Trains the ETA model on a `features.py` export and evaluates it on the export's chronological test split, against two rules and TfL Countdown. Method, metrics and results: `docs/modelos.md` (Portuguese).
- **Core Operations**:
  - **Compared predictions**: `hist_travel_s` (historical medians), `hist_travel_s + ahead_delay_s` (medians plus the current delay of other buses on the segments ahead), the model, and Countdown on the samples with a Countdown prediction at most 300 s old.
  - **Model**: scikit-learn `HistGradientBoostingRegressor` (absolute-error loss, native NaN and categorical support) on the 15 features; target `eta_s` (`direct`) or `eta_s − hist_travel_s` (`residual`); predictions clipped at 0.
  - **Selection without the test split**: the last 20% of the training period is a validation period (same no-straddling rule as the split); 2 targets × 3 presets are scored there; the best one is refitted on the whole training split.
  - **Report**: MAE (headline), RMSE, bias, by line and by horizon (0–2 … 20–30 min); the Countdown comparison on the same samples; train / validation / test MAE side by side; permutation importance.
  - **Artifact**: `<IACD_DATA_DIR>/models/eta_<stamp>.joblib` (estimator, target, categories) and `eta_<stamp>.json` (`model_version`, role, dataset and history files, configuration, metrics, library versions). `EtaModel.load`, `prepare_X` and `latest_model` are what the T17 worker uses.
  - **Deployment model**: fit on a `--test-frac 0` export with the configuration of an evaluation run (`--from`); it is paired with that export's `history_<stamp>.json`.
- **CLI Commands**:
  ```powershell
  $env:IACD_DATA_DIR = "C:\IACD_data"
  python Demo/eta_model.py                                                  # Newest dataset; select, fit, evaluate, save
  python Demo/eta_model.py --dataset C:\IACD_data\datasets\eta_<stamp>.csv.gz --no-save
  python Demo/eta_model.py --dataset <--test-frac 0 export> --from C:\IACD_data\models\eta_<stamp>.json
  ```

#### 9. `risk_model.py` (Delay-Risk Model, T13)
- **Purpose**: Trains the probability of a delay event (own delay over the next 15 min > 120 s, `docs/data_contract.md` §7 definition 5), the `delay_risk` the worker sends to the API. Method and results: `docs/modelos.md` §2 (Portuguese).
- **Core Operations**:
  - **Model**: scikit-learn `HistGradientBoostingClassifier` (log loss) on 14 features, the three presets of `eta_model.py`, chosen by validation ROC AUC, then calibrated with an isotonic regression on the validation period (the final model is the inner-train model plus that calibration).
  - **Report**: log loss and Brier against a constant base rate, ROC AUC, average precision, a reliability table, and precision / recall / false-positive rate at several thresholds and against the API's current reason rule (low speed, segment delay or headway ratio), overall and by line.
  - **Thresholds**: recommends `ALERT_RISK_MEDIUM` (max F1) and `ALERT_RISK_HIGH` (max F0.5) from the validation period; stored in the model JSON.
  - **Artifact**: `<IACD_DATA_DIR>/models/risk_<stamp>.joblib` + `.json` (`model_version` `risk-t13.1-<stamp>`). Fit the ETA and risk deployment models on the same `--test-frac 0` export so they share one `history_<stamp>.json`.
- **CLI Commands**:
  ```powershell
  python Demo/risk_model.py                                                 # Newest risk dataset
  python Demo/risk_model.py --dataset C:\IACD_data\datasets\risk_<stamp>.csv.gz --no-save
  python Demo/risk_model.py --dataset <--test-frac 0 export> --from C:\IACD_data\models\risk_<stamp>.json
  ```

#### 10. `worker.py` (Live Inference Worker, T17)
- **Purpose**: Turns live GPS reports into predictions for the API and dashboard, next to the collector and without blocking it. Details: `docs/servico_inferencia.md` (Portuguese).
- **Core Operations** (every `WORKER_INTERVAL_S`, 10 s):
  - **Same code as training**: matches the new reports, rebuilds the trips of the last 3 h with `arrivals.py`, and computes `report_features` / `target_features` / `risk_features` with the models' `history_<stamp>.json`.
  - **What is predicted**: each bus's newest report, once, if it is at most 300 s old (`LIVE_MAX_STALENESS_S`): ETA for every stop ahead within the ETA model's 30-min horizon, and one delay risk. Buses standing at the end of their route are skipped.
  - **Output**: one `POST /predictions/batch` per cycle (`X-API-Key`), with `model_version` = `eta-…+risk-…`.
  - **Models**: the newest deployment ETA and risk pair sharing one history file, checked every 60 s and swapped without a restart; a pair that fails to load is ignored.
  - **Degradation and health**: API, database or model problems are logged and the next cycle runs; `worker_status.json` (state, counts, fetch → post latency p50/p95) feeds `healthcheck.py worker`.
- **CLI Commands**:
  ```powershell
  python Demo/worker.py --once --dry-run                       # One cycle, printed, nothing posted
  python Demo/worker.py --api-url http://127.0.0.1:8000        # Loop, posting to a local API
  ```

#### 11. `backtest.py` (Backtest, T18)
- **Purpose**: Scores the saved *evaluation* ETA and risk models on the test split of their datasets, without refitting, against the observed passages and TfL Countdown. Details: `docs/modelos.md` §3 (Portuguese).
- **Core Operations**:
  - **ETA**: coverage by line and horizon (reports the worker could serve, Countdown at most 300 s old); error on the common subset (same vehicle, stop and cutoff); 95% bootstrap intervals by trip for the MAE differences; error by day type and hour.
  - **Alerts**: replays the API's alert lifecycle per bus over the test period and matches it with the delay episodes of the labels: episode recall, lead time (to `delay_onset_s`), false alerts per bus-hour, per-report precision and false-positive rate, next to the API's reason rule and an "always in alert" reference.
  - **Output**: `backtest_<stamp>.md` (Portuguese) and `.json` in `IACD_DATA_DIR/reports/` or `--out-dir`.
- **CLI Commands**:
  ```powershell
  python Demo/backtest.py                                      # Newest evaluation models, first fetches from the database
  python Demo/backtest.py --eta-model <eta .json> --risk-model <risk .json> --out-dir reports
  ```
- **Final run (14 Dec 2026)**: `reports/backtest_20261214T220555Z.md`, on the frozen snapshot with the API thresholds 0.27 / 0.46. ETA MAE 102.8 s vs Countdown 110.9 s on the common subset (−8.1 s, 95% CI [−10.2; −5.8]); risk ROC AUC 0.798; at 0.27, 85% of delay episodes warned with a median lead of 828 s. Summary: `docs/relatorio_ml.md` §6.

#### 12. `coverage.py` (Data Coverage Report and Snapshot, T09)
- **Purpose**: Checks that the collected history can train and backtest the models, and freezes it into a hashed snapshot. Details and the freeze procedure: `docs/cobertura_dados.md` (Portuguese).
- **Core Operations**:
  - **Report** (database opened read-only): volume by line and London day and the service profile by hour; collection gaps (BODS fetches, Countdown snapshots, `countdown.py` disruption polls, silences of each line); timestamps (delay to the first fetch of each report, copies per report, report interval, clock checks, empty fields); matching and stop passages by line (passages rebuilt in memory); Countdown pairing (observed passages with a prediction for the same vehicle and stop shortly before) and whether the TfL and BODS keys join; disruptions seen.
  - **Snapshot** (`--snapshot DIR`): copies the database with SQLite's backup API (consistent while the collector writes), matches the copy's remaining reports and rebuilds its `observed_arrivals`, writes the copy's SHA-256 to `<copy>.sha256` and reports on the copy. The source database is not changed; later steps only read the snapshot (`features.py --no-match`, `backtest.py --db`), so the hash keeps identifying the training data.
  - **Output**: `coverage_<stamp>.md` (Portuguese) and `.json` in `IACD_DATA_DIR/reports/` or `--out-dir`.
- **CLI Commands**:
  ```powershell
  python Demo/coverage.py                                     # Live database, read-only
  python Demo/coverage.py --snapshot C:\IACD_data\snapshots   # Freeze: copy, match, hash, report
  python Demo/coverage.py --db C:\IACD_data\snapshots\bus_data_<stamp>.db --out-dir reports
  ```
- **Final run (14 Dec 2026)**: snapshot `bus_data_20261214T001755Z.db` (SHA-256 in `reports/coverage_20261214T002631Z.md`); final report `reports/coverage_20261214T220441Z.md`: 174.6 h, 342,156 reports, 14 gaps over 120 s (~33.4 h, causes in `docs/cobertura_dados.md` §4), 96.3% of passages pairable with Countdown.

#### 13. `validation.py` (End-to-End Validation, T20)
- **Purpose**: Measures the running Compose stack without changing it: NFR-01 latency, freshness, API quotas, secrets and runtime settings. Details: `docs/validacao.md` (Portuguese).
- **Core Operations**:
  - **Latency**: one run = one GPS report predicted, from the collector's first fetch (`fetched_at`) to the API storing the prediction (`predicted_at`), read-only inside the `api` container; p50 / p95 / p99 and the share ≤ 30 s overall, by line and by hour; episodes over 30 s with their likely cause (a worker or API start in the container logs); gaps with no posts.
  - **Freshness**: renewal interval of each bus's prediction, and a live sample of `/predictions/latest` and `/vehicles` (age of what is served, share of live buses with a prediction).
  - **Quotas**: BODS requests of the host and Compose collectors (one key) against the BODS one-request-per-5-s rule; TfL requests against its limits (Countdown counted only when it stored responses in the window; it does not run on the VM); BODS errors in the Compose collector's log.
  - **Secrets and settings**: `.env` untracked and ignored, `.env.example` empty, the BODS key in no tracked file (and in how many history commits), key-like values; each service's settings from `docker compose config`, secrets shown only as set / empty.
  - **Output**: `validation_<stamp>.md` (Portuguese), `.json` and `_logs.txt` (start, warning and error lines, keys redacted) in `IACD_DATA_DIR/reports/` or `--out-dir`.
- **CLI Commands**:
  ```powershell
  python Demo/validation.py --no-save                         # Print the report
  python Demo/validation.py --out-dir reports                 # Save it (2–3 min with the 120 s API sample)
  ```
- **Final VM measurement, 15 Dec 2026.** With the final models, fetch-to-storage latency was 6.7 s at p50, 10.4 s at p95 and 10.9 s at p99. Of 57,692 reports, 99.69% were within 30 s, meeting NFR-01. The JSON counted 868,747 predictions. A separate SQL query recorded 865,534, and the difference remains unresolved. Live coverage was 309/327 across 12 samples. The worker recorded zero restarts. On 16 Dec, all nine PostgreSQL resilience scenarios passed. [Results and evidence](docs/validacao.md).

#### 14. `resilience.py` (Fault Tests, T20)
- **Purpose**: Breaks a throwaway copy of the stack on purpose and measures the recovery (NFR-03), persistence, a setting changed without code (NFR-02) and the API's refusal of posts without the internal key. Details: `docs/validacao.md` §3 (Portuguese).
- **Safety**: accepts only disposable `iacd-test` / `iacd-test-*` projects (own volumes and network); never starts `countdown`. Uses already built images and cleans only its owned test project (`--keep` keeps it). The collector consumes BODS quota; the test API listens on 127.0.0.1:8001 (`--api-port` if that port is taken) and the test collector uses the same BODS key. During the final VM run, the operational collector was paused for the test.
- **Scenarios (PostgreSQL)**: `auth`, `api_stop`, `api_pause`, `worker_restart`, `collector_exit`, `collector_network`, `postgres_stop`, `config`, `persistence`. SQLite-only lock scenarios remain available for the legacy backend. Each measures recovery and checks the first new prediction within 120 s and all tested services healthy within 180 s, plus its own check.
- **Output**: `resilience_<stamp>.md` (Portuguese), `.json` and `_logs.txt` (each scenario's container logs, keys redacted).
- **CLI Commands**:
  ```powershell
  python Demo/resilience.py --out-dir reports                         # PostgreSQL scenarios (trained models required)
  python Demo/resilience.py --scenarios api_stop,worker_restart --no-save
  ```

#### 15. `drift.py` (Drift Report, T22)
- **Purpose**: Shows how the data and the errors change from day to day and from the training to the test period, on the saved *evaluation* models and all the rows of their datasets, without refitting. Details: `docs/relatorio_ml.md` §7 (Portuguese).
- **Core Operations**:
  - **Per service day** (04:00–04:00 London) **and split** (a day cut by the split time gives two rows): ETA samples and trips, MAE of the medians and of medians + ahead (all rows) and of a Countdown prediction at most 300 s old, the medians' bias, the model's MAE on test rows only; delay-event rate, `future_delay_s`, and the risk model's mean probability, log loss and ROC AUC on test rows.
  - **Per line**: the delay-event rate and the medians + ahead MAE of each day and split.
  - **Training vs test**: mean, median, share missing and population stability index (PSI) of every model feature and label.
  - **Output**: `drift_<stamp>.md` (Portuguese) and `.json` in `IACD_DATA_DIR/reports/` or `--out-dir`.
- **CLI Commands**:
  ```powershell
  python Demo/drift.py --no-save                               # Newest evaluation models, print only
  python Demo/drift.py --eta-model <eta .json> --risk-model <risk .json> --out-dir reports
  ```
- **Final run (14 Dec 2026)**: `reports/drift_20261214T221315Z.md` (t22.2, which fixes the PSI of tied or binary features). Labels stable (delay events 27.5% → 27.1%); only `day_type` shifts (PSI 2.4: the test is mostly weekend). Summary: `docs/relatorio_ml.md` §7.2.

### 7.3 Database Schema (PostgreSQL runtime / SQLite historical data)

The operational schema is initialized from `infra/postgres/schema.sql`. The following ingestion and matching tables keep their contract names; the PostgreSQL database also holds API `predictions` and `alerts`.

- **`raw_payloads`**: Audit log of API responses (`id`, `source`, `line_ref`, `direction`, `fetched_at`, `file_path`, `byte_size`, `content_type`).
- **`route_stops`**: Ordered sequence of stops per route and direction (`line_ref`, `direction`, `branch_index`, `sequence_order`, `atco_code`, `stop_name`, `latitude`, `longitude`, `fetched_at`).
- **`route_geometry`**: True road polyline coordinates per route, direction, and branch (`id`, `line_ref`, `direction`, `branch_index`, `vertex_order`, `latitude`, `longitude`, `fetched_at`).
- **`vehicle_observations`**: Parsed AVL telemetry from BODS (`id`, `fetched_at`, `recorded_at`, `line_ref`, `published_line_name`, `vehicle_ref`, `operator_ref`, `direction_ref`, `destination_name`, `bearing`, `latitude`, `longitude`, `raw_payload_id`, `direction`, `vehicle_journey_ref`, `origin_ref`, `destination_ref`, `origin_aimed_departure`). The last five columns were added in December 2026; `collector.py` adds them to older databases automatically.
- **`vehicle_matches`**: Written by `matcher.py --historical`; one row per distinct report (`observation_id` = `vehicle_observations.id` of its first occurrence). Columns: `vehicle_ref`, `line_ref`, `direction` (of the matched branch), `branch_index`, `vehicle_journey_ref`, `recorded_at`, `seg_from_atco`, `seg_to_atco` (next stop), `seg_index`, `seg_t`, `route_arc_m`, `arc_source` (`road` / `stops`), `dist_m`, `off_route`, `direction_source`, `heading_diff_deg`, `matcher_version`, `matched_at`. Indexed by trip (`line_ref`, `vehicle_journey_ref`, `recorded_at`) and by vehicle.
- **`countdown_snapshots`**: Written by `countdown.py`; one row per stored TfL Arrivals response (`id`, `fetched_at`, `tfl_timestamp`, `lines`, `n_predictions`, `raw_payload_id`).
- **`countdown_predictions`**: One row per bus and stop in a snapshot (`snapshot_id`, `tfl_timestamp`, `line_ref`, `direction`, `vehicle_ref`, `trip_id`, `atco_code`, `time_to_station_s`, `expected_arrival`, `destination_name`). Indexed by (`vehicle_ref`, `atco_code`, `tfl_timestamp`) for the backtest and by (`line_ref`, `tfl_timestamp`).
- **`line_disruptions`**: One row per distinct disruption on a pilot line (`line_ref`, `category`, `type`, `description`, `created`, `last_update`, `affected_stops`, `first_seen_at`, `last_seen_at`).
- **`observed_arrivals`**: Rebuilt by `arrivals.py`; one row per stop passage (`method` = `passage`) or origin departure (`departure`) of a trip: `trip_key`, `vehicle_ref`, `line_ref`, `direction`, `branch_index`, `vehicle_journey_ref`, `origin_aimed_departure`, `stop_seq`, `atco_code`, `stop_position_m`, `passed_at`, `gap_s`, `before_observation_id`, `after_observation_id`, `matcher_version`, `arrivals_version`, `computed_at`. Indexed by stop and time, and by vehicle and time.

<!-- CHANGED: new §7.4 -->
### 7.4 Known Limitations & Data Quirks

These are **not bugs** — they are properties of the upstream feeds or trade-offs made
for PL1 scope. Know them before writing PL2 code.

**Direction vocabulary.** Use the `direction` column, not `direction_ref`. See §1 Pitfall 6.

**Historical matching uses the current topology.** `route_stops` and `route_geometry`
hold only the latest TfL sequence, and `matcher.py --historical` matches every report
against it. Don't mix observations from before and after a route change in one
database (route 38's October observations no longer fit its December route).

**`fetched_at` vs `recorded_at`.** Every `vehicle_observations` row carries both:

- `fetched_at` — when the collector pulled the BODS feed (uniform across all rows in one cycle).
- `recorded_at` — when the bus itself last reported (varies per vehicle). BODS re-sends each
  bus's last report until a new one arrives (3.5 copies per distinct report), so 20–35% of
  rows are more than 5 minutes old, and some are hours old (buses that stopped reporting but
  stay in the feed). Each distinct report, though, is first fetched a median 27 s after its
  `recorded_at` (p99 51 s; T09 coverage report, `docs/cobertura_dados.md`).

`recorded_at` is the event time. Live views drop rows where `fetched_at − recorded_at`
exceeds `contract.LIVE_MAX_STALENESS_S` (300 s, same as the API). BODS also re-sends a
bus's last report in later cycles, so historical processing keeps one row per
`(vehicle_ref, recorded_at)`.

**Duplicate positions are possible.** BODS occasionally emits two distinct
`VehicleRef`s reporting byte-identical `(recorded_at, lat, lon)` — either two
physically co-located buses at a stand, or a source-side duplication. PL2 feature
engineering should deduplicate on `(vehicle_ref, recorded_at, lat, lon)` before
aggregation.

**Raw XML fields.** TFLO records carry `VehicleJourneyRef`, `OriginRef`,
`DestinationRef` and `OriginAimedDepartureTime` in ~99.7% of records; these are now
stored (see §7.3). `ItemIdentifier` and `ValidUntilTime` are present but not stored.
`<MonitoredCall>`, `<BlockRef>` and `<ProgressRate>` do **not** appear in TFLO payloads.
Further fields can be backfilled without re-fetching: extend `parse_bods_vehicles` and
run `collector.py --backfill-raw`.

**Raw archive grows fast.** ~6.8 MB per 25-second cycle ≈ **24 GB/day** uncompressed,
~2 GB/day with `--raw gzip`. See §8.
<!-- /CHANGED -->

---

## 🛠️ 8. Development & Verification Runbook

### Alternative deployment with Kubernetes (T19)

The application can also run on a single-node Kubernetes cluster using Minikube, reusing the existing application images and PostgreSQL schema.

The Kubernetes deployment has independent persistent volumes, configuration, secrets and validation evidence. Docker Compose remains the operational environment for the final T20 validation.

- Kubernetes manifests: [`infra/k8s/`](infra/k8s/)
- Architecture, deployment procedure and validation results: [`docs/kubernetes.md`](docs/kubernetes.md)
- Deployment and resilience evidence: [`reports/t19/`](reports/t19/)

### Run the API Capability Test Suite
Verify that all external feeds, schemas, and endpoints are healthy:
```powershell
python tests_api/run_all_tests.py
```
*Expected Output*: `ALL PASS` across Tests 01 to 05 in under 20 seconds. Generated reports will be written to `reports/api_capability_report.md`.

### Run Individual Tests
```powershell
python tests_api/test_01_bods_avl.py       # Live vehicle counts and schema coverage
python tests_api/test_02_tfl_topology.py   # Stop sequence and coordinate validity
python tests_api/test_03_rate_limits.py    # Request latency and throttling checks
python tests_api/test_04_ground_truth.py   # Live Countdown predictions and horizon
python tests_api/test_05_disruptions.py    # Active disruptions and incident feeds
```

<!-- CHANGED: new §8 additions -->
### Verify BODS freshness (optional diagnostic)

If identical vehicle counts across consecutive poll cycles ever look suspicious,
compare MD5 hashes of consecutive BODS responses. Fresh data produces distinct
hashes and usually a slightly growing byte size; caching at the source or a CDN
would produce identical hashes.

```python
import hashlib, requests, time
from Demo.collector import BODS_BASE_URL, BODS_HEADERS, TFL_OPERATOR_REF

for _ in range(3):
    r = requests.get(f"{BODS_BASE_URL}datafeed/",
                     headers=BODS_HEADERS,
                     params={"operatorRef": TFL_OPERATOR_REF})
    print(len(r.content), hashlib.md5(r.content).hexdigest())
    time.sleep(26)
```

Distinct hashes + growing byte size = fresh data. Identical hashes = caching at
the source or a CDN. As of the last test (2026-10-29), hashes differed each cycle
and the collector's data was fresh.

The collector sends `Cache-Control: no-cache` with every BODS request, which rules
out this class of caching bug.

### Raw archive storage

`data/raw/` accumulates ~6.8 MB per cycle (~24 GB/day if continuous). For the demo,
`--once` avoids this entirely. For multi-hour or multi-day runs:

- `--raw gzip` compresses each payload as it is written (~0.6 MB per cycle, ~2 GB/day).
- `--raw none` stores no raw payload; `raw_payloads` still records the fetch, with an
  empty `file_path`.
- Set `IACD_DATA_DIR` to a folder outside OneDrive (see §7.2).

### Run the Demo unit tests
```powershell
python -m unittest discover -s Demo/tests -v
```
No network access needed; the tests use small inline payloads and temporary databases.
<!-- /CHANGED -->

### Run the stack with Docker Compose (T15)

`docker-compose.yml` runs five services: the existing two application images (`Demo/Dockerfile`, `Api_service/Dockerfile`) and PostgreSQL 17 (T05). SQLite is retained for offline snapshots and training; see `docs/persistencia.md`.

| Service | Command | Health check |
| :--- | :--- | :--- |
| `postgres` | PostgreSQL 17, internal port 5432, dedicated volume | `pg_isready` over TCP |
| `collector` | `collector.py --raw ${COLLECTOR_RAW:-none}` | a BODS fetch logged in the last 90 s (`Demo/healthcheck.py collector`) |
| `countdown` | `countdown.py --raw ${COUNTDOWN_RAW:-gzip}` | a Countdown response stored in the last 300 s (`healthcheck.py countdown`) |
| `api` | `uvicorn app.main:app` on `127.0.0.1:${API_PORT:-8000}` | `GET /health` returns 200 |
| `worker` | `worker.py` (T17), posts to `http://api:8000` | a cycle in the last 120 s, models loaded, last post OK (`healthcheck.py worker`) |

Prerequisite: Docker Desktop running.

```powershell
copy .env.example .env                # set BODS_API_KEY, POSTGRES_PASSWORD and INTERNAL_API_KEY
docker compose up -d --build         # or: docker compose up -d --build collector api worker
docker compose ps                     # wait until all are "healthy" (~2 min; the worker needs models)
docker compose logs -f collector      # logs are kept, capped at 5 x 10 MB per service
start http://127.0.0.1:8000           # dashboard
docker compose exec postgres psql -U iacd -d iacd -c "SELECT COUNT(*) FROM vehicle_observations;"
docker compose down                   # stops the stack; the data stays in the volume
```

- **Models for the worker:** copy the deployment ETA and risk models and their history file into the volume; the worker picks them up within a minute (newer ones later, without a restart). Copy the `.joblib` files and the history first, the `.json` files last:
  ```powershell
  docker compose cp C:\IACD_data\models\eta_<stamp>.joblib worker:/data/models/
  docker compose cp C:\IACD_data\models\risk_<stamp>.joblib worker:/data/models/
  docker compose cp C:\IACD_data\datasets\history_<stamp>.json worker:/data/models/
  docker compose cp C:\IACD_data\models\eta_<stamp>.json worker:/data/models/
  docker compose cp C:\IACD_data\models\risk_<stamp>.json worker:/data/models/
  ```
- **Alerts (T16):** one open alert per bus, updated while the risk stays above `ALERT_RISK_MEDIUM`, closed below it minus `ALERT_CLEAR_MARGIN`, expired after `ALERT_EXPIRE_S` without a prediction. Thresholds and the other settings are in `.env` (see `.env.example`).
- **Storage (T05):** PostgreSQL stores the operational tables in `postgres-data`. Application services share `iacd-data` at `/data` for models, status and raw files. Both volumes survive restarts and `docker compose down`; **never use `docker compose down -v` on a data-bearing project.** Port 5432 is not published.
- **Trade-off:** PostgreSQL supports concurrent clients; SQLite is still the frozen historical/training format. The existing spatial matching remains in Python (no PostGIS dependency). See `docs/persistencia.md` for copy migration, retention, recovery evidence and remaining validation.
- **Back up PostgreSQL** (consistent logical backup; copy raw files/models separately):
  ```powershell
  docker compose exec -T postgres pg_dump -U iacd -d iacd -Fc -f /tmp/iacd.dump
  docker compose cp postgres:/tmp/iacd.dump .\iacd.dump
  ```
- **Historical SQLite:** the host collector and training scripts still use their own SQLite file; keep the Ricardo collection and frozen snapshots intact. Do not mix host and runtime IDs or copy a live SQLite file directly.
- **Polling intervals (NFR-02):** `BODS_POLL_INTERVAL_S` (25 s, minimum 10), `COUNTDOWN_INTERVAL_S` (30 s, minimum 10) and `DISRUPTIONS_INTERVAL_S` (300 s, minimum 60) in `.env`; host runs read the same environment variables. Below the minimum the script refuses to start (exit code 2).
- A second stack for tests (its own volume): `docker compose -p iacd-test up -d --build`, removed with `docker compose -p iacd-test down -v`. `Demo/resilience.py` uses the same project name and cleans it up itself.
- Running the stack while a host collector also runs downloads the BODS feed twice (~6 MB every 25 s each).
- **Final deployment:** this Compose stack on the team's VM (`collector`, `api`, `worker` and `postgres`; no `countdown`; a fresh PostgreSQL, no history migrated). This stack provided the final operational latency measurement. The fault tests ran in the isolated `iacd-test` project on the same VM. Kubernetes (T19) is an alternative deployment of the same images, with its own PostgreSQL and its own evidence.

### Validation (T20)

Both scripts run on the host with Docker running; details and the latest results in `docs/validacao.md`.

```powershell
$env:IACD_DATA_DIR = "C:\IACD_data"                 # host collector database (quotas) and models (fault tests)
python Demo/validation.py --out-dir reports         # read-only: latency, freshness, quotas, secrets, settings
python Demo/resilience.py --out-dir reports         # scripted faults on the disposable project iacd-test; models required
docker compose -p iacd-test ps -a                   # afterwards: nothing left (unless --keep)
```

- `validation.py` changes nothing; it can run at any time, also during the collection.
- `resilience.py` accepts only disposable `iacd-test` / `iacd-test-*` projects. Its PostgreSQL scenario (`postgres_stop`) stops the database for 45 s: the API answers 503 meanwhile, and the collector, worker and API must reconnect without a container restart and without losing rows. It needs trained models; the collector also consumes BODS quota. Never run against the operational project or reuse its volumes. SQLite lock results in the earlier report remain historical evidence.

---

## 📋 9. Roadmap for Next Development Phase (PL2)

1. **Continuous Data Collection Worker** *(Running in `Demo/collector.py` and `Demo/countdown.py`; coverage report and frozen snapshot in `Demo/coverage.py`, T09)*:
   - Record BODS SIRI-VM and TfL Arrivals for routes 38, 73, and 158 into SQLite for one week (6–13 Dec 2026, beyond the 24- to 48-hour minimum), check coverage, gaps, timestamps and Countdown pairing, and freeze a hashed snapshot for the final training.
2. **Spatial Route Snapping** *(Prototyped in `Demo/matcher.py`)*:
   - Utilize nearest-segment distance calculations using native WGS84 coordinates from `tests_api/test_02_tfl_topology.py` and `Demo/matcher.py` to associate raw GPS points with ordered stop-to-stop links and segment progress ($t$).
3. **Feature Engineering Pipeline** *(Implemented in `Demo/features.py`, T11)*:
   - Compute the average speed, the current segment delay relative to historical medians, the delay of the buses ahead, headway and time-of-day encodings (TfL disruptions are stored as context, not used as features).
4. **Model Training & Evaluation** *(ETA model in `Demo/eta_model.py`, T12; delay-risk model in `Demo/risk_model.py`, T13)*:
   - Train regression models (scikit-learn `HistGradientBoostingRegressor`) predicting travel time to subsequent stops.
   - Evaluate against the TfL Countdown baseline predictions, reporting MAE and RMSE improvements; backtest of both models and of the alerts in `Demo/backtest.py` (T18).
5. **Live Serving & Alerts** *(Inference worker in `Demo/worker.py`, T17; alert lifecycle in `Api_service/`, T16)*:
   - Predict ETA and delay risk for every live bus every 10 s, post them to the API, and keep one alert per bus while its risk stays high.