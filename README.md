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

## 🛠️ 7. Development & Verification Runbook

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

## 📋 8. Roadmap for Next Development Phase (PL2)

1. **Continuous Data Collection Worker**:
   - Implement an automated logging daemon to record BODS SIRI-VM and TfL Arrivals for routes 38, 73, and 158 into SQLite or Parquet format over a 24- to 48-hour continuous window.
2. **Spatial Route Snapping**:
   - Implement nearest-segment distance calculations using native WGS84 coordinates from `tests_api/test_02_tfl_topology.py` to associate raw GPS points with ordered stop-to-stop links.
3. **Feature Engineering Pipeline**:
   - Compute instantaneous vehicle speeds, current segment delay relative to schedule, time-of-day encodings, and active disruption flags.
4. **Model Training & Evaluation**:
   - Train regression models (e.g. LightGBM / XGBoost) predicting travel time to subsequent stops.
   - Evaluate against the TfL Countdown baseline predictions, reporting MAE and RMSE improvements.
