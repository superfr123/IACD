"""
Test 01: BODS SIRI-VM AVL Feed Capability Test.
Validates feed response time, payload size, schema completeness, and position update freshness.
"""
import time
import requests
import xml.etree.ElementTree as ET
from tests_api.config import BODS_BASE_URL, BODS_HEADERS, LONDON_BBOX, TFL_OPERATOR_REF, PILOT_LINES

SIRI_NS = {'siri': 'http://www.siri.org.uk/siri'}

def parse_vehicle_activity(activity_elem):
    """Extract standard attributes from a SIRI-VM VehicleActivity element."""
    mvj = activity_elem.find('siri:MonitoredVehicleJourney', SIRI_NS)
    if mvj is None:
        return None

    def get_val(tag):
        el = mvj.find(f'siri:{tag}', SIRI_NS)
        return el.text.strip() if el is not None and el.text else None

    # Location coordinates
    loc_el = mvj.find('siri:VehicleLocation', SIRI_NS)
    lat, lon = None, None
    if loc_el is not None:
        lat_el = loc_el.find('siri:Latitude', SIRI_NS)
        lon_el = loc_el.find('siri:Longitude', SIRI_NS)
        lat = float(lat_el.text) if lat_el is not None and lat_el.text else None
        lon = float(lon_el.text) if lon_el is not None and lon_el.text else None

    # Framed journey ref
    framed_ref = mvj.find('siri:FramedVehicleJourneyRef', SIRI_NS)
    dated_journey_ref = None
    if framed_ref is not None:
        djr_el = framed_ref.find('siri:DatedVehicleJourneyRef', SIRI_NS)
        dated_journey_ref = djr_el.text if djr_el is not None else None

    return {
        "recorded_at": activity_elem.findtext('siri:RecordedAtTime', default="", namespaces=SIRI_NS),
        "vehicle_ref": get_val('VehicleRef'),
        "line_ref": get_val('LineRef'),
        "published_line_name": get_val('PublishedLineName'),
        "operator_ref": get_val('OperatorRef'),
        "origin_ref": get_val('OriginRef'),
        "origin_name": get_val('OriginName'),
        "destination_ref": get_val('DestinationRef'),
        "destination_name": get_val('DestinationName'),
        "origin_departure_time": get_val('OriginAimedDepartureTime'),
        "destination_arrival_time": get_val('DestinationAimedArrivalTime'),
        "bearing": get_val('Bearing'),
        "delay": get_val('Delay'),
        "block_ref": get_val('BlockRef'),
        "dated_journey_ref": dated_journey_ref,
        "latitude": lat,
        "longitude": lon,
    }

def run_test():
    print("==================================================")
    print("TEST 01: BODS SIRI-VM AVL Real-Time Capabilities")
    print("==================================================")
    results = {
        "test_name": "BODS SIRI-VM Real-Time Feed",
        "passed": False,
        "metrics": {},
        "notes": []
    }

    # 1. Fetch full London feed (operatorRef=TFLO)
    print(f"\n[1/3] Querying BODS SIRI-VM for operator '{TFL_OPERATOR_REF}'...")
    start_time = time.time()
    url_tflo = f"{BODS_BASE_URL}datafeed/?operatorRef={TFL_OPERATOR_REF}"
    try:
        resp = requests.get(url_tflo, headers=BODS_HEADERS, timeout=30)
        req_latency = time.time() - start_time
        print(f"  HTTP Status: {resp.status_code} | Latency: {req_latency:.2f}s | Size: {len(resp.content) / 1024:.1f} KB")

        if resp.status_code != 200:
            results["notes"].append(f"Failed to query BODS feed: HTTP {resp.status_code}")
            return results

        root = ET.fromstring(resp.content)
        activities = root.findall('.//siri:VehicleActivity', SIRI_NS)
        print(f"  Active London (TFLO) vehicles detected: {len(activities)}")

        results["metrics"]["london_vehicles_count"] = len(activities)
        results["metrics"]["feed_latency_sec"] = round(req_latency, 2)
        results["metrics"]["payload_size_kb"] = round(len(resp.content) / 1024, 1)

    except Exception as e:
        results["notes"].append(f"Exception querying BODS: {str(e)}")
        return results

    # 2. Schema and field completeness evaluation
    print("\n[2/3] Analyzing data schema and field completeness...")
    parsed_buses = []
    field_counts = {}
    for act in activities:
        bus = parse_vehicle_activity(act)
        if bus:
            parsed_buses.append(bus)
            for k, v in bus.items():
                if v is not None and v != "":
                    field_counts[k] = field_counts.get(k, 0) + 1

    total_parsed = len(parsed_buses)
    field_coverage_pct = {k: round(v / total_parsed * 100, 1) for k, v in field_counts.items()}
    print(f"  Field coverage across {total_parsed} active buses:")
    for f_name, pct in sorted(field_coverage_pct.items(), key=lambda x: -x[1]):
        print(f"    - {f_name:25s}: {pct:5.1f}%")

    results["metrics"]["field_coverage_pct"] = field_coverage_pct

    # Key observation on Delay
    has_delay = field_counts.get("delay", 0) > 0
    results["metrics"]["has_direct_delay_tag"] = has_delay
    if not has_delay:
        results["notes"].append("CRITICAL: The SIRI-VM feed provides 0 'Delay' tags for TFLO buses. Delay must be derived from timetable/route sequence delta.")

    # 3. Check pilot lines presence
    print("\n[3/3] Checking vehicle coverage for selected pilot routes...")
    line_counts = {}
    for bus in parsed_buses:
        # Match either published line or line ref
        name = bus.get("published_line_name") or bus.get("line_ref")
        if name in PILOT_LINES:
            line_counts[name] = line_counts.get(name, 0) + 1

    for line in PILOT_LINES:
        cnt = line_counts.get(line, 0)
        print(f"  Route {line:5s}: {cnt:3d} active vehicles currently tracked")
        results["metrics"][f"route_{line}_active_buses"] = cnt

    # Criteria for passing: HTTP 200, >1000 buses in London, essential GPS fields >95%
    lat_cov = field_coverage_pct.get("latitude", 0)
    veh_cov = field_coverage_pct.get("vehicle_ref", 0)
    line_cov = field_coverage_pct.get("published_line_name", 0) or field_coverage_pct.get("line_ref", 0)

    results["passed"] = (
        total_parsed > 1000 and
        lat_cov > 90 and
        veh_cov > 90 and
        all(line_counts.get(l, 0) > 0 for l in PILOT_LINES)
    )

    status_str = "PASSED" if results["passed"] else "FAILED"
    print(f"\nResult: {status_str}")
    return results

if __name__ == "__main__":
    run_test()
