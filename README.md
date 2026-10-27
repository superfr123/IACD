# London Bus Delay & Disruption Prediction System (IACD PL1 / PL2)

> **LLM / AI AGENT DIRECTIVE**: If you are an AI assistant or LLM reading this repository, read this document thoroughly before proposing code changes, writing pipelines, or training models. It provides the definitive ground truth, architectural consensus, and critical pitfalls to avoid.

---

## 🤖 1. AI Agent Operating Guidelines & Critical Gotchas

Any LLM working in this codebase must adhere to the following rules:

### ⚠️ Pitfall 1: Legacy Code in `Código/` is NOT for London
- The folder `Código/` contains an early exploratory prototype (`API.ipynb`, `Modelo.ipynb`, `avl_recolha_20261023.csv`, `paragens_kinch.csv`).
- **CRITICAL**: This early prototype queried BODS Dataset 464, which belongs to **Kinchbus in Loughborough (East Midlands)**, not London.
- Furthermore, `API.ipynb` used heuristic index-matching (`passo = len(eastings) // num_paragens`) and British National Grid projection (`EPSG:27700`).
- **Rule**: Do **NOT** reuse or extend the coordinate mapping in `Código/` for London routes. Use the production-ready test suite and patterns established in `tests_api/`.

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
        BODS["BODS SIRI-VM Feed<br/>(Live GPS Locations @ 10-15s)"]
        TFL_TOPO["TfL Unified API: Route Sequence<br/>(Static Ordered Stops & WGS84 Coords)"]
        TFL_ARR["TfL Unified API: Line Arrivals<br/>(Countdown Ground-Truth Baseline)"]
        TFL_DIS["TfL Unified API: Bus Disruptions<br/>(Active Incidents & Roadworks)"]
    end

    subgraph Data_Pipeline [Ingestion & Processing Layer]
        WORKER["Continuous Collector Worker<br/>(Polls every 20-30s)"]
        MATCHER["Spatial Route Matcher<br/>(Snaps GPS to Nearest Segment)"]
        FEATURES["Feature Engineering<br/>(Speed, Delay Delta, Time of Day, Congestion)"]
        STORAGE[("Local Storage<br/>SQLite / Parquet Archive")]
    end

    subgraph ML_Layer [Machine Learning & Serving Layer]
        MODEL["ML Inference Engine<br/>(Travel Time Regression & Anomaly Classifier)"]
        BENCHMARK["Baseline Evaluator<br/>(Model vs TfL Countdown MAE/RMSE)"]
        ALERTS["Early Warning Alert Engine<br/>(15-30 min Disruption Warnings)"]
    end

    BODS --> WORKER
    TFL_TOPO --> MATCHER
    TFL_ARR --> BENCHMARK
    TFL_DIS --> FEATURES

    WORKER --> STORAGE
    STORAGE --> MATCHER --> FEATURES --> MODEL
    MODEL --> BENCHMARK
    MODEL --> ALERTS
```

---

## 📁 4. Repository Structure

```
IACD/
├── README.md                                  # This file: Primary developer & LLM guide
├── IACD_PL1_Project_Vision_Canvas (5).docx    # Official PL1 Project Vision Canvas document
│
├── Demo/                                      # Functional ingestion and spatial matching demo pipeline
│   ├── collector.py                           # Hybrid ingestion worker (BODS SIRI-VM + TfL Route Sequences)
│   ├── matcher.py                             # Geodesic spatial snapping to route links & progress calculator
│   ├── inspect_db.py                          # SQLite database schema, row counts, & proximity diagnostic tool
│   └── data/                                  # Pipeline storage directory
│       ├── bus_data.db                        # SQLite database (raw_payloads, route_stops, vehicle_observations)
│       └── raw/                               # Raw BODS XML and TfL JSON response payloads
│
├── tests_api/                                 # Validated API capability testing suite
│   ├── __init__.py
│   ├── config.py                              # Central configuration (keys, URLs, pilot lines)
│   ├── test_01_bods_avl.py                    # BODS SIRI-VM feed latency, schema, & coverage
│   ├── test_02_tfl_topology.py                # TfL route sequences, stop points, & coordinates
│   ├── test_03_rate_limits.py                 # Rate limit burst testing & polling safety
│   ├── test_04_ground_truth.py                # TfL Countdown arrivals ground-truth verification
│   ├── test_05_disruptions.py                 # TfL live disruption notices & incident mapping
│   └── run_all_tests.py                       # Master test runner (outputs report & JSON)
│
├── reports/                                   # Evaluation results and documentation
│   ├── api_capability_report.md               # Scorecard and answers to Canvas Section H questions
│   └── api_capability_results.json            # Machine-readable test metrics and latencies
│
└── Código/                                    # LEGACY exploratory prototype (DO NOT use for London)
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
| **38** | Clapton Pond $\leftrightarrow$ Victoria | 44 | 45 | ~30–35 | High-frequency trunk route through Central London / West End; severe congestion risk. |
| **73** | Stoke Newington $\leftrightarrow$ Oxford Circus | 32 | 33 | ~20–25 | Heavy radial corridor through Islington and King's Cross. |
| **158** | Chingford Mount $\leftrightarrow$ Stratford Bus Station | 44 | 44 | ~20–30 | East London orbital route connecting major residential and transit hubs. |

---

## 🌐 6. API Reference & Authentication

### 6.1 Bus Open Data Service (BODS)
- **Base URL**: `https://data.bus-data.dft.gov.uk/api/v1/`
- **Authentication**: Header `Authorization: Token <API_KEY>` (configured in `tests_api/config.py`).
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

```
BODS SIRI-VM (XML) ──────┐
                         ├──► Demo/collector.py ──► Demo/data/bus_data.db (SQLite)
TfL Unified API (JSON) ──┘                               │
                                                         ▼
                                                 Demo/matcher.py ──► Segment Matches & Progress Primitives
                                                         ▲
                                                 Demo/inspect_db.py (Sanity & Quality Audits)
```

### 7.2 Scripts in `Demo/`

#### 1. `collector.py` (Continuous Ingestion Worker)
- **Purpose**: Ingests static stop topologies from TfL and dynamic GPS telemetry from BODS into a local SQLite database (`data/bus_data.db`) and raw payload archive (`data/raw/`).
- **Core Operations**:
  - **Static Topology Bootstrap**: Fetches ordered stop sequences, stop names, ATCO codes, and native WGS84 coordinates for pilot routes (38, 73, 158) in both `inbound` and `outbound` directions via TfL `/Line/{id}/Route/Sequence/{direction}` and upserts them into `route_stops`.
  - **BODS SIRI-VM Polling**: Periodically fetches the active London fleet (`operatorRef=TFLO`, ~7,400+ vehicles) every 25 seconds.
  - **Client-Side Route Filtering**: Bypasses the BODS `?lineRef=` query parameter bug (which queries internal numeric route IDs) by filtering client-side on `PublishedLineName in ["38", "73", "158"]`.
  - **Raw Payload Archiving**: Stores complete unparsed responses in `Demo/data/raw/` (`bods_tflo_<ts>.xml` and `tfl_sequence_<line>_<dir>_<ts>.json`) and indexes them in the `raw_payloads` table.
  - **Normalized Storage**: Populates `vehicle_observations` with GPS coordinates (`lat`, `lon`), bearing, recorded timestamp, vehicle reference, and route identifiers.
- **CLI Commands**:
  ```powershell
  python Demo/collector.py --once             # Single-cycle fetch (recommended for demos/testing)
  python Demo/collector.py                    # Continuous polling daemon (polls every 25s; Ctrl+C to exit)
  python Demo/collector.py --skip-topology    # Poll vehicles without re-fetching static topology
  ```

#### 2. `matcher.py` (Geodesic Spatial Route Matcher)
- **Purpose**: Associates raw vehicle GPS coordinates with static TfL route topologies to compute segment positions and identify off-route vehicles.
- **Core Operations**:
  - **Geodesic Distance & Nearest Stop**: Calculates spherical Haversine distance (`haversine_m`) between the vehicle and all route stops to identify the closest stop (`nearest_stop`).
  - **Point-to-Segment Projection**: Uses local equirectangular planar projection (`point_to_segment_m`) to compute the perpendicular distance from the vehicle to every consecutive stop-to-stop link (`seg_from → seg_to`), with sub-metre error over typical bus stop intervals.
  - **Segment Progress (`seg_t`)**: Calculates the normalized progress parameter $t \in [0, 1]$ along the matched road segment. This serves as the key primitive for PL2 delay calculations ($delay = observed\_travel\_time - scheduled\_travel\_time$).
  - **Off-Route Detection**: Flags vehicles exceeding `OFF_ROUTE_THRESHOLD_M = 100.0 m` from the nearest route segment as `off_route = True`.
- **Supported Modes & CLI Commands**:
  - **Direct from SQLite**:
    ```powershell
    python Demo/matcher.py --line 38                     # Matches line 38 across all directions
    python Demo/matcher.py --line 38 --direction outbound # Filters by direction
    python Demo/matcher.py --line 38 --out-json matches.json # Saves structured results to JSON
    ```
  - **From Sample JSON Files**:
    ```powershell
    python Demo/matcher.py --stops-json samples/route_38_stops.json --vehicles-json samples/vehicles_38_latest.json
    ```
  - **Export Sample Data**:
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

### 7.3 Database Schema (`Demo/data/bus_data.db`)

- **`raw_payloads`**: Audit log of API responses (`id`, `source`, `line_ref`, `direction`, `fetched_at`, `file_path`, `byte_size`, `content_type`).
- **`route_stops`**: Ordered sequence of stops per route and direction (`line_ref`, `direction`, `branch_index`, `sequence_order`, `atco_code`, `stop_name`, `latitude`, `longitude`, `fetched_at`).
- **`vehicle_observations`**: Parsed AVL telemetry from BODS (`id`, `fetched_at`, `recorded_at`, `line_ref`, `published_line_name`, `vehicle_ref`, `operator_ref`, `direction_ref`, `destination_name`, `bearing`, `latitude`, `longitude`, `raw_payload_id`).

---

## 🛠️ 8. Development & Verification Runbook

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

---

## 📋 9. Roadmap for Next Development Phase (PL2)

1. **Continuous Data Collection Worker** *(Prototyped in `Demo/collector.py`)*:
   - Run automated logging daemon to record BODS SIRI-VM and TfL Arrivals for routes 38, 73, and 158 into SQLite or Parquet format over a 24- to 48-hour continuous window.
2. **Spatial Route Snapping** *(Prototyped in `Demo/matcher.py`)*:
   - Utilize nearest-segment distance calculations using native WGS84 coordinates from `tests_api/test_02_tfl_topology.py` and `Demo/matcher.py` to associate raw GPS points with ordered stop-to-stop links and segment progress ($t$).
3. **Feature Engineering Pipeline**:
   - Compute instantaneous vehicle speeds, current segment delay relative to schedule, time-of-day encodings, and active disruption flags.
4. **Model Training & Evaluation**:
   - Train regression models (e.g. LightGBM / XGBoost) predicting travel time to subsequent stops.
   - Evaluate against the TfL Countdown baseline predictions, reporting MAE and RMSE improvements.
