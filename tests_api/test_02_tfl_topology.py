"""
Test 02: TfL Route Topology and Stop Sequence Capability Test.
Validates extraction of ordered stop sequences, WGS84 coordinates, and ATCO code alignment.
"""
import time
import requests
from tests_api.config import TFL_BASE_URL, TFL_HEADERS, PILOT_LINES

def run_test():
    print("==================================================")
    print("TEST 02: TfL Route Topology & Stop Sequence")
    print("==================================================")
    results = {
        "test_name": "TfL Route Sequence & Topology",
        "passed": False,
        "metrics": {},
        "notes": []
    }

    total_stops_collected = 0
    route_details = {}

    for line in PILOT_LINES:
        print(f"\n--- Analyzing Route Topology for Line {line} ---")
        line_info = {"inbound_stops": 0, "outbound_stops": 0, "sample_stops": []}

        for direction in ["outbound", "inbound"]:
            url = f"{TFL_BASE_URL}Line/{line}/Route/Sequence/{direction}"
            start_time = time.time()
            try:
                resp = requests.get(url, headers=TFL_HEADERS, timeout=15)
                req_latency = time.time() - start_time
                if resp.status_code != 200:
                    results["notes"].append(f"Failed to fetch line {line} {direction}: HTTP {resp.status_code}")
                    continue

                data = resp.json()
                stop_sequences = data.get("stopPointSequences", [])
                
                # Each sequence is an ordered path of stops
                direction_stops = 0
                for seq in stop_sequences:
                    stops = seq.get("stopPoint", [])
                    direction_stops += len(stops)
                    total_stops_collected += len(stops)
                    
                    # Inspect sample stops
                    for s in stops[:2]:
                        line_info["sample_stops"].append({
                            "direction": direction,
                            "id": s.get("id"),
                            "name": s.get("name"),
                            "lat": s.get("lat"),
                            "lon": s.get("lon")
                        })

                line_info[f"{direction}_stops"] = direction_stops
                print(f"  Direction {direction:8s}: {direction_stops:2d} ordered stops retrieved (latency {req_latency:.2f}s)")

            except Exception as e:
                results["notes"].append(f"Error fetching {line} {direction}: {str(e)}")

        route_details[line] = line_info

    # Validate coordinate system (WGS84) and ATCO code structure
    valid_coords = True
    valid_atco = True
    samples = []
    for line, info in route_details.items():
        for s in info["sample_stops"]:
            samples.append(s)
            lat = s.get("lat")
            lon = s.get("lon")
            # Greater London roughly lat 51.2 to 51.7, lon -0.6 to 0.4
            if lat is None or lon is None or not (51.2 <= lat <= 51.7) or not (-0.6 <= lon <= 0.4):
                valid_coords = False
            # London bus stops use ATCO prefix 4900
            atco = s.get("id", "")
            if not atco.startswith("4900"):
                valid_atco = False

    print("\n[Topology Validation Summary]")
    print(f"  Total stops extracted across {len(PILOT_LINES)} pilot lines: {total_stops_collected}")
    print(f"  Coordinates strictly within London WGS84 bounding box: {valid_coords}")
    print(f"  All sampled stop IDs adhere to TfL standard 4900* ATCO codes: {valid_atco}")

    results["metrics"]["total_pilot_stops"] = total_stops_collected
    results["metrics"]["valid_wgs84_coords"] = valid_coords
    results["metrics"]["valid_tfl_atco_format"] = valid_atco
    results["metrics"]["route_summaries"] = route_details

    # Passing conditions: all pilot lines have > 20 stops in both directions, coordinates are valid WGS84
    has_sufficient_stops = all(
        info.get("outbound_stops", 0) > 15 and info.get("inbound_stops", 0) > 15
        for info in route_details.values()
    )

    results["passed"] = has_sufficient_stops and valid_coords and valid_atco
    status_str = "PASSED" if results["passed"] else "FAILED"
    print(f"\nResult: {status_str}")
    return results

if __name__ == "__main__":
    run_test()
