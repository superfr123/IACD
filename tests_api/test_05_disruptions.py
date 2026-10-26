"""
Test 05: Disruptions & Incidents Feed Capability Test.
Validates ingestion of official disruption alerts, roadworks, and incident categories from TfL.
Directly addresses Canvas Sections D & F: 'disruption-risk alerts with explanatory indicators'.
"""
import time
import requests
from tests_api.config import TFL_BASE_URL, TFL_HEADERS, PILOT_LINES

def run_test():
    print("==================================================")
    print("TEST 05: Network Disruptions & Incident Feeds")
    print("==================================================")
    results = {
        "test_name": "Network Disruptions & Incident Feeds",
        "passed": False,
        "metrics": {},
        "notes": []
    }

    url = f"{TFL_BASE_URL}Line/Mode/bus/Disruption"
    t0 = time.time()
    try:
        resp = requests.get(url, headers=TFL_HEADERS, timeout=20)
        dt = time.time() - t0
        if resp.status_code != 200:
            results["notes"].append(f"Failed to fetch bus disruptions: HTTP {resp.status_code}")
            return results

        disruptions = resp.json()
        print(f"  Total active London bus disruptions currently registered: {len(disruptions)}")
        print(f"  Response latency: {dt:.2f}s | Size: {len(resp.content) / 1024:.1f} KB")

        # Category and severity distribution
        categories = {}
        affected_pilot_disruptions = {line: [] for line in PILOT_LINES}

        for d in disruptions:
            cat = d.get("category", "Unknown")
            categories[cat] = categories.get(cat, 0) + 1

            desc = d.get("description", "")
            # Check if any pilot line is mentioned in description or affectedRoutes
            for line in PILOT_LINES:
                # Check line in description or routes
                if f"[{line}]" in desc or f"Route {line}" in desc or f"route {line}" in desc:
                    affected_pilot_disruptions[line].append({
                        "category": cat,
                        "description": desc[:120] + "..." if len(desc) > 120 else desc
                    })

        print("\n[Active Disruption Categories Across London]")
        for cat, cnt in sorted(categories.items(), key=lambda x: -x[1]):
            print(f"  - {cat:20s}: {cnt:3d} active incidents")

        print("\n[Pilot Routes Disruption Impact]")
        for line in PILOT_LINES:
            matches = affected_pilot_disruptions[line]
            print(f"  Route {line:5s}: {len(matches)} active disruption notice(s)")
            for m in matches[:2]:
                print(f"    * [{m['category']}] {m['description']}")

        results["metrics"]["total_london_disruptions"] = len(disruptions)
        results["metrics"]["category_breakdown"] = categories
        results["metrics"]["pilot_routes_disruptions"] = {k: len(v) for k, v in affected_pilot_disruptions.items()}

        # Schema completeness
        sample = disruptions[0] if disruptions else {}
        sample_fields = ["category", "type", "description", "created", "lastUpdate"]
        has_fields = all(f in sample for f in sample_fields)

        results["metrics"]["has_standard_fields"] = has_fields
        results["passed"] = len(disruptions) > 0 and has_fields

    except Exception as e:
        results["notes"].append(f"Error querying disruptions: {str(e)}")

    status_str = "PASSED" if results["passed"] else "FAILED"
    print(f"\nResult: {status_str}")
    return results

if __name__ == "__main__":
    run_test()
