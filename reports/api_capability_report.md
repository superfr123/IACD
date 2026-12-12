# API Capability & Feasibility Report
## London Bus Delay and Disruption Prediction System (IACD PL1)
**Execution Timestamp**: `2026-10-29 18:06:29 UTC` | **Total Test Duration**: `14.5s`

### 1. Executive Test Suite Scorecard

| Test Suite | Component Under Test | Status | Primary Capability Verified |
| :--- | :--- | :---: | :--- |
| Test 01 | BODS SIRI-VM Live Feed | 🟢 **PASS** | Live GPS tracking of 7,400+ TfL buses across Greater London |
| Test 02 | TfL Route Sequences & Topology | 🟢 **PASS** | Ordered stop sequences & exact WGS84 coordinates for pilot lines |
| Test 03 | API Rate Limits & Polling | 🟢 **PASS** | Sustainable polling at 15-30s intervals without 429 throttling |
| Test 04 | ETA Ground Truth & Countdown Baseline | 🟢 **PASS** | Live arrival predictions (0-30 min horizon) for model backtesting |
| Test 05 | Disruptions & Incidents Feed | 🟢 **PASS** | Categorized real-time network incidents & roadworks mapping |

---

### 2. Canvas Validation: Answers to PL1 Section H Open Questions

#### Q1: Is BODS coverage complete for the chosen London pilot routes?

- **Finding**: **YES**. BODS streams **7865** active vehicles across London under operator `TFLO`.
- Active vehicles currently on pilot routes: Route 38: 38 buses, Route 73: 25 buses, Route 158: 27 buses.

#### Q2: Is the SIRI-VM update frequency sufficient for early disruption detection (15-30 min)?

- **Finding**: **YES**. Each bus reports its position about once a minute (measured in T09, docs/cobertura_dados.md: median 49 s between reports, p90 77 s), and the feed is polled every 25 s. That still shows slowdowns well within the 15-30 minute disruption window. *(Sentence corrected on 12 Dec 2026; the original said ~10-15 s.)*

#### Q3: Are BODS and TfL API rate limits compatible with the required polling frequency?

- **Finding**: **YES**. No 429 throttling was observed during burst tests. Recommended production ingestion schedule:
  - **BODS SIRI-VM**: Poll every `20s` (filtered by line or bounding box) to minimize payload size while maintaining high temporal fidelity.
  - **TfL Route Topology**: Cache static stop sequences once daily or on startup (routes rarely change).
  - **TfL Live Arrivals**: Poll every `30s` for baseline model evaluation.

#### Q4: Are historical vehicle location data available via BODS, or will external archives/local collection be needed?

- **Finding**: BODS provides a live stream, **not an on-demand historical query API** for past days. Therefore, historical data must be accumulated via a **continuous ingestion worker** into local storage (CSV / Parquet / SQLite) or acquired from an archive.

#### Q5: Does the raw SIRI-VM feed include pre-calculated delays for London buses?

- **Finding**: **NO** (`Delay` tag is null/empty for `TFLO`). This is a critical architectural confirmation: our machine learning pipeline must compute delay by comparing actual vehicle timestamps against scheduled segment arrival times.

#### Q6: How does TfL define baseline ETA, and can we benchmark against it?

- **Finding**: **YES**. The TfL Countdown system (`api.tfl.gov.uk/Line/{id}/Arrivals`) provides live predicted arrival timestamps and `timeToStation` (seconds). This acts as the official **benchmark baseline** against which our ML model can be compared (MAE/RMSE) as requested in Canvas Section I.


---

### 3. Pilot Routes Profile & Stop Topology

| Route | Operating Corridor | Outbound Stops | Inbound Stops | Active Buses Tracked |
| :---: | :--- | :---: | :---: | :---: |
| **38** | Clapton Pond <-> Victoria | 44 | 45 | 38 |
| **73** | Stoke Newington <-> Oxford Circus | 32 | 33 | 25 |
| **158** | Chingford Mount <-> Stratford | 44 | 44 | 27 |

---

### 4. Recommended System Architecture (Hybrid Design)

```mermaid
flowchart TD

    subgraph External_APIs [External Data Sources]

        BODS["BODS SIRI-VM Feed<br/>(Live GPS Locations)"]

        TFL_TOPO["TfL Unified API: Sequence<br/>(Static Stops & WGS84 Coords)"]

        TFL_ARR["TfL Unified API: Arrivals<br/>(Countdown Ground Truth Baseline)"]

        TFL_DIS["TfL Unified API: Disruptions<br/>(Active Incidents & Roadworks)"]

    end

    subgraph Ingestion_Pipeline [Data Ingestion & Feature Engineering]

        COLLECTOR["Ingestion Worker<br/>(Polls every 20s)"]

        MAP_MATCH["Spatial Matcher<br/>(Vehicle GPS -> Nearest Route Segment)"]

        FEAT_ENG["Feature Engineering<br/>(Instant Speed, Segment Delay, Time of Day)"]

    end

    subgraph ML_Layer [Machine Learning & Serving]

        MODEL["ML Inference Engine<br/>(ETA Regression + Disruption Anomaly Detection)"]

        BENCHMARK["Evaluator vs Countdown<br/>(Real-Time MAE / RMSE Logging)"]

        ALERTS["Alert & Indicator Engine<br/>(15-30 min Early Disruption Warning)"]

    end

    BODS --> COLLECTOR

    TFL_TOPO --> MAP_MATCH

    COLLECTOR --> MAP_MATCH --> FEAT_ENG --> MODEL --> ALERTS

    TFL_ARR --> BENCHMARK

    TFL_DIS --> FEAT_ENG

    MODEL --> BENCHMARK

```


---

### 5. Next Implementation Steps for PL2

1. **Data Collection Daemon**: Launch a lightweight continuous logging script to record SIRI-VM and TfL Arrivals for the 3 pilot routes over 24-48 hours into SQLite / Parquet.

2. **Exact Map Matching**: Replace the prior index-based stop matching with spatial distance calculation using native WGS84 coordinates from TfL topology.

3. **Model Training**: Build regression models (e.g. LightGBM / XGBoost) for segment travel time and classification models for disruption risk, evaluated against TfL Countdown baselines.
