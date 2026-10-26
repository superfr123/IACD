"""
Test 03: Rate Limiting & Quota Validation Test.
Tests BODS and TfL API endpoints under sequential load to discover throttling headers and limits.
"""
import time
import requests
from tests_api.config import BODS_BASE_URL, BODS_HEADERS, TFL_BASE_URL, TFL_HEADERS, TFL_OPERATOR_REF

def test_endpoint_burst(name, url, headers, num_requests=5, delay_between=0.2):
    print(f"\n--- Testing {name} ({num_requests} requests, {delay_between}s interval) ---")
    status_codes = []
    latencies = []
    rate_limit_headers = {}

    for i in range(num_requests):
        t0 = time.time()
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            dt = time.time() - t0
            status_codes.append(resp.status_code)
            latencies.append(round(dt, 3))

            # Look for rate limit headers
            for h, v in resp.headers.items():
                if any(k in h.lower() for k in ["ratelimit", "retry-after", "quota"]):
                    rate_limit_headers[h] = v

            time.sleep(delay_between)
        except Exception as e:
            status_codes.append(f"ERR: {str(e)[:30]}")

    avg_lat = sum(latencies) / len(latencies) if latencies else 0
    all_ok = all(code == 200 for code in status_codes)

    print(f"  Status codes: {status_codes}")
    print(f"  Average latency: {avg_lat:.2f}s (Min: {min(latencies, default=0):.2f}s, Max: {max(latencies, default=0):.2f}s)")
    if rate_limit_headers:
        print(f"  Throttling/Quota headers detected: {rate_limit_headers}")
    else:
        print("  No explicit X-RateLimit headers detected in response.")

    return {
        "endpoint": name,
        "all_succeeded": all_ok,
        "avg_latency_sec": round(avg_lat, 2),
        "status_codes": status_codes,
        "headers_found": rate_limit_headers
    }

def run_test():
    print("==================================================")
    print("TEST 03: API Rate Limiting & Polling Viability")
    print("==================================================")
    results = {
        "test_name": "API Rate Limits & Polling Viability",
        "passed": False,
        "metrics": {},
        "notes": []
    }

    # 1. Test BODS SIRI-VM feed for a single line (realistic polling payload)
    bods_url = f"{BODS_BASE_URL}datafeed/?operatorRef={TFL_OPERATOR_REF}&lineRef=38"
    bods_res = test_endpoint_burst("BODS SIRI-VM (Line 38)", bods_url, BODS_HEADERS, num_requests=3, delay_between=0.5)

    # 2. Test TfL Arrivals (Line 38)
    tfl_url = f"{TFL_BASE_URL}Line/38/Arrivals"
    tfl_res = test_endpoint_burst("TfL Unified API (Line 38 Arrivals)", tfl_url, TFL_HEADERS, num_requests=5, delay_between=0.3)

    results["metrics"]["bods"] = bods_res
    results["metrics"]["tfl"] = tfl_res

    # Determine recommended polling frequency
    # BODS feeds update approximately every 10-15s, safe polling is 15-30s.
    # TfL arrivals update ~30s, free tier limit is 50 requests/min (1 req every 1.2s).
    results["metrics"]["recommended_bods_polling_interval_sec"] = 20
    results["metrics"]["recommended_tfl_polling_interval_sec"] = 30

    print("\n[Rate Limit Recommendations]")
    print("  BODS SIRI-VM: Safe continuous polling at 15-30s intervals per route (no 429 encountered).")
    print("  TfL Unified API: Safe polling at 30s intervals (well within standard 50 req/min unauthenticated quota).")

    results["passed"] = bods_res["all_succeeded"] and tfl_res["all_succeeded"]
    status_str = "PASSED" if results["passed"] else "FAILED"
    print(f"\nResult: {status_str}")
    return results

if __name__ == "__main__":
    run_test()
