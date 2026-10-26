"""
Test 04: Ground Truth ETA & Countdown Baseline Feasibility Test.
Validates availability, granularity, and structure of real-time arrival predictions from TfL Countdown.
Directly addresses Canvas Section I requirement: 'Build historical ETA backtest vs TfL/Countdown baseline'.
"""
import time
import requests
from datetime import datetime, timezone
from tests_api.config import TFL_BASE_URL, TFL_HEADERS, PILOT_LINES

def run_test():
    print("==================================================")
    print("TEST 04: Ground Truth ETA & Baseline Feasibility")
    print("==================================================")
    results = {
        "test_name": "Ground Truth ETA & Baseline Feasibility",
        "passed": False,
        "metrics": {},
        "notes": []
    }

    all_arrivals = []
    line_metrics = {}

    for line in PILOT_LINES:
        url = f"{TFL_BASE_URL}Line/{line}/Arrivals"
        t0 = time.time()
        try:
            resp = requests.get(url, headers=TFL_HEADERS, timeout=15)
            dt = time.time() - t0
            if resp.status_code != 200:
                results["notes"].append(f"Failed to fetch arrivals for line {line}: HTTP {resp.status_code}")
                continue

            arrivals = resp.json()
            all_arrivals.extend(arrivals)

            # Analyze arrival predictions for this line
            time_to_station_sec = [a.get("timeToStation", 0) for a in arrivals if "timeToStation" in a]
            vehicles = set(a.get("vehicleId") for a in arrivals if a.get("vehicleId"))
            stations = set(a.get("stationName") for a in arrivals if a.get("stationName"))

            max_horizon_min = round(max(time_to_station_sec) / 60, 1) if time_to_station_sec else 0
            avg_horizon_min = round((sum(time_to_station_sec) / len(time_to_station_sec)) / 60, 1) if time_to_station_sec else 0

            line_metrics[line] = {
                "total_predicted_arrivals": len(arrivals),
                "unique_vehicles": len(vehicles),
                "unique_stations_monitored": len(stations),
                "max_prediction_horizon_min": max_horizon_min,
                "avg_prediction_horizon_min": avg_horizon_min,
                "latency_sec": round(dt, 2)
            }

            print(f"\n--- Line {line} Arrival Predictions ---")
            print(f"  Live arrivals queued: {len(arrivals):3d}")
            print(f"  Active vehicles monitored: {len(vehicles):2d}")
            print(f"  Unique stop points with ETA: {len(stations):2d}")
            print(f"  Prediction horizon: up to {max_horizon_min} min ahead (Avg: {avg_horizon_min} min)")

        except Exception as e:
            results["notes"].append(f"Error querying arrivals for {line}: {str(e)}")

    # Check schema completeness of arrivals
    required_keys = ["id", "vehicleId", "stationName", "lineName", "expectedArrival", "timeToStation"]
    sample_arrival = all_arrivals[0] if all_arrivals else {}
    present_keys = [k for k in required_keys if k in sample_arrival]

    print("\n[Ground Truth Schema Check]")
    print(f"  Sample arrival payload: {sample_arrival.get('vehicleId')} -> '{sample_arrival.get('stationName')}' in {sample_arrival.get('timeToStation')}s (ETA: {sample_arrival.get('expectedArrival')})")
    print(f"  Essential fields verified: {len(present_keys)}/{len(required_keys)}")

    results["metrics"]["line_details"] = line_metrics
    results["metrics"]["total_live_predictions"] = len(all_arrivals)
    results["metrics"]["has_all_required_fields"] = len(present_keys) == len(required_keys)

    # Feasibility conclusion:
    # We can continuously capture this endpoint to store:
    # 1. Official TfL ETA at t_predict (the baseline model)
    # 2. Actual arrival timestamp when timeToStation reaches 0 (the actual ground truth)
    results["metrics"]["baseline_comparison_feasible"] = True

    results["passed"] = len(all_arrivals) > 50 and results["metrics"]["has_all_required_fields"]
    status_str = "PASSED" if results["passed"] else "FAILED"
    print(f"\nResult: {status_str}")
    return results

if __name__ == "__main__":
    run_test()
