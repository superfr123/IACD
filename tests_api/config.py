"""
Configuration for API Capability Testing Suite.
Targets Bus Open Data Service (BODS) and Transport for London (TfL) APIs.
"""
import os
from pathlib import Path

# Paths
BASE_DIR = Path(__file__).resolve().parent.parent
REPORTS_DIR = BASE_DIR / "reports"
REPORTS_DIR.mkdir(parents=True, exist_ok=True)

# BODS Configuration
BODS_API_KEY = os.getenv("BODS_API_KEY", "")  # set the environment variable; no key in code
if not BODS_API_KEY:
    print("WARNING: BODS_API_KEY is not set; BODS requests will be rejected.")
BODS_BASE_URL = "https://data.bus-data.dft.gov.uk/api/v1/"
BODS_HEADERS = {"Authorization": f"Token {BODS_API_KEY}"}

# TfL Configuration
TFL_BASE_URL = "https://api.tfl.gov.uk/"
# Optional TfL app_key (public open access allows 50 requests/min without a key)
TFL_APP_KEY = os.getenv("TFL_APP_KEY", "")
TFL_HEADERS = {"User-Agent": "IACD-PL1-LondonBus-Validator/1.0"}
if TFL_APP_KEY:
    TFL_HEADERS["app_key"] = TFL_APP_KEY

# London Geographic Boundaries & Operators
LONDON_BBOX = "-0.51,51.28,0.33,51.69"  # min_lon, min_lat, max_lon, max_lat
TFL_OPERATOR_REF = "TFLO"

# Candidate Pilot Lines (selected for high frequency and varied borough corridors)
# Line 38: Clapton Pond <-> Victoria (Central / City congestion)
# Line 73: Stoke Newington <-> Oxford Circus (Central corridor)
# Line 158: Chingford Mount <-> Stratford (East London orbital corridor)
PILOT_LINES = ["38", "73", "158"]
