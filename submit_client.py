#!/usr/bin/env python3
"""
Trexsim API Automation Client (Watchdog Edition)

Reads generated alphas directly from 'expressions.jsonl' and submits them
sequentially to Trexsim using fast mode. Maintains a local ledger to resume 
safely if stopped. Features an aggressive retry loop to recover from server drops.
"""

import json, os, random, re, time, csv, sys
import requests

COOKIE_FILE = "trexsim_cookies.json"
LEDGER_FILE = "ledger.csv"
INPUT_FILE = "expressions.jsonl"
BASE = "https://www.trexsim.com/trexsim/pysim/alpha/"

# Accelerated Throttling & Watchdog Configuration
MIN_GAP, MAX_GAP = 10, 25           # Pauses 10-25 seconds between fast runs
BREAK_EVERY = 100                   # Takes a break every 100 alphas
BREAK_MIN, BREAK_MAX = 120, 300     # 2-5 minute break
MAX_RETRIES = 5                     # How many times to retry a dead connection
COOLDOWN_S = 60                     # Seconds to wait if Trexsim hangs before retrying

def load_session():
    if not os.path.exists(COOKIE_FILE):
        print(f"ERROR: '{COOKIE_FILE}' not found. Please create it with your active session cookies.", file=sys.stderr)
        sys.exit(1)
        
    with open(COOKIE_FILE) as f:
        c = json.load(f)
        
    s = requests.Session()
    s.cookies.update(c)
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:148.0) Gecko/20100101 Firefox/148.0",
        "Referer": BASE,
        "Origin": "https://www.trexsim.com",
    })
    
    if "csrftoken" not in c:
        print("ERROR: 'csrftoken' missing from cookies file.", file=sys.stderr)
        sys.exit(1)
        
    return s, c["csrftoken"]

def fast_submit(session, csrf, expression, mode="os_fast", lookback="300"):
    data = {
        "csrfmiddlewaretoken": csrf,
        "post_type": "simulate",
        "action": "submit",
        "alpha_id": "none",
        "alpha_expression": expression,
        "region_universe": "US:TOP1000",
        "neut": "industry",
        "delay": "0",
        "mode": mode,
        "lookback": lookback,
        "slippage": "no",
        "slippage_value": "0.1",
        "liq_uni_sim": "no",
    }
    
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            print(f"  [Submit] Sending to server... (Attempt {attempt}/{MAX_RETRIES})", file=sys.stderr)
            # Strict 30s timeout prevents the script from hanging infinitely
            r = session.post(BASE, data=data, allow_redirects=True, timeout=30)
            
            try:
                j = r.json()
                if "alpha_id" in j:
                    return str(j["alpha_id"])
                elif "error" in j:
                    raise RuntimeError(f"Server rejected submission: {j['error']}")
            except ValueError:
                pass 
                
            m = re.search(r"/alpha/(\d+)/?", r.url)
            if m:
                return m.group(1)
                
            if r.status_code == 403:
                raise RuntimeError("403 Forbidden - Your CSRF token or session has expired. Please refresh cookies.")
                
            error_snippet = r.text[:800].replace('\n', ' ')
            raise RuntimeError(f"Failed to get alpha ID. Server responded with Status {r.status_code}.\nResponse snippet: {error_snippet}")

        except (requests.exceptions.RequestException, requests.exceptions.Timeout) as e:
            print(f"  [!] Connection dropped during submit: {e}", file=sys.stderr)
            if attempt < MAX_RETRIES:
                print(f"  [!] Trexsim is choking. Cooling down for {COOLDOWN_S}s before retry...", file=sys.stderr)
                time.sleep(COOLDOWN_S)
            else:
                raise RuntimeError("Max retries hit on submission. Server might be down.")

def poll_result(session, alpha_id, timeout_s=180, interval_s=5):
    """Poll until Trexsim finishes simulating alpha_id."""
    url = f"{BASE}{alpha_id}/?format=json"
    waited = 0
    print(f"Polling results for ID {alpha_id}...", file=sys.stderr)
    
    while waited < timeout_s:
        try:
            r = session.get(url, timeout=30)
            
            if r.headers.get("content-type", "").startswith("text/html"):
                raise RuntimeError("Got HTML instead of JSON. Session likely expired; refresh cookies.")
                
            j = r.json()

            # Quota check
            info = j.get("last_submission_info", {})
            if info:
                used = info.get("num_alphas_submitted")
                cap = info.get("total_os_allowed")
                if used is not None and cap is not None and used >= cap:
                    raise RuntimeError(f"Trexsim OS quota reached ({used}/{cap}), resets {info.get('reset_ts')}. Stopping.")

            status = j.get("status")
            if status == "success":
                m = j.get("stats_data", {}).get("metrics", {})
                def f(key):
                    v = m.get(key)
                    return float(v) if v not in (None, "") else None
                    
                return {
                    "ir": f("ir"),
                    "ret": f("ret"),
                    "tvr": f("tvr"),
                    "dd": f("dd"),
                    "ir_tvr": f("ir_tvr"),
                    "is_slow_mode": j.get("is_slow_mode"),
                    "alpha_id": j.get("alpha_id"),
                    "quota_used": info.get("num_alphas_submitted"),
                    "quota_cap": info.get("total_os_allowed"),
                    "quota_reset": info.get("reset_ts"),
                    "raw_status": status,
                }
                
            if status in ("error", "failed"):
                raise RuntimeError(f"Alpha {alpha_id} simulation failed on platform: {j}")

        except (requests.exceptions.RequestException, requests.exceptions.Timeout) as e:
            print(f"  [!] Connection dropped during polling: {e}. Retrying in 5s...", file=sys.stderr)
            time.sleep(5)

        time.sleep(interval_s)
        waited += interval_s
        
    raise TimeoutError(f"Alpha {alpha_id} still running after {timeout_s}s.")

def get_submitted_ids():
    """Read ledger to see what we've already done."""
    if not os.path.exists(LEDGER_FILE):
        return set()
    submitted = set()
    with open(LEDGER_FILE, "r") as f:
        reader = csv.DictReader(f)
        for row in reader:
            submitted.add(row["local_id"])
    return submitted

def append_to_ledger(local_id, platform_id, metrics, family):
    file_exists = os.path.exists(LEDGER_FILE)
    with open(LEDGER_FILE, "a", newline="") as f:
        headers = ["local_id", "platform_id", "family", "ir", "tvr", "ret", "dd", "is_slow_mode", "quota_used", "quota_cap", "quota_reset"]
        writer = csv.DictWriter(f, fieldnames=headers)
        if not file_exists:
            writer.writeheader()
            
        writer.writerow({
            "local_id": local_id,
            "platform_id": platform_id,
            "family": family,
            "ir": metrics.get("ir", ""),
            "tvr": metrics.get("tvr", ""),
            "ret": metrics.get("ret", ""),
            "dd": metrics.get("dd", ""),
            "is_slow_mode": metrics.get("is_slow_mode", ""),
            "quota_used": metrics.get("quota_used", ""),
            "quota_cap": metrics.get("quota_cap", ""),
            "quota_reset": metrics.get("quota_reset", "")
        })

def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="os_fast", help="Submission mode (e.g., os_fast, os_slow)")
    args = ap.parse_args()

    session, csrf = load_session()
    submitted_ids = get_submitted_ids()
    
    if not os.path.exists(INPUT_FILE):
        print(f"ERROR: {INPUT_FILE} not found. Ensure 'expressions.jsonl' is in the directory.", file=sys.stderr)
        sys.exit(1)

    # Load all alphas from the JSONL file
    queue = []
    with open(INPUT_FILE, "r") as f:
        for line in f:
            row = json.loads(line)
            if row["id"] not in submitted_ids:
                queue.append(row)
                
    print(f"Found {len(queue)} pending alphas to submit.", file=sys.stderr)

    last_quota_used = 0
    last_quota_cap = 100

    for i, row in enumerate(queue):
        local_id = row["id"]
        expression = row["expression"].strip()
        lookback = str(row.get("lookback", "300"))
        family = row.get("family", "unknown")

        # Quota safety switch before starting
        if last_quota_cap and last_quota_used >= (last_quota_cap - 2):
            print(f"\n[!] Safety Stop: Approaching OS quota ({last_quota_used}/{last_quota_cap}). Script pausing.", file=sys.stderr)
            sys.exit(0)

        print(f"\n[{i+1}/{len(queue)}] Processing Local ID: {local_id} (Family: {family})")
        
        try:
            platform_id = fast_submit(session, csrf, expression, mode=args.mode, lookback=lookback)
            metrics = poll_result(session, platform_id)
            
            if metrics.get("quota_used") is not None:
                last_quota_used = metrics["quota_used"]
                last_quota_cap = metrics["quota_cap"]
                print(f"  -> Platform ID: {platform_id} | Platform IR: {metrics.get('ir')} | Quota: {last_quota_used}/{last_quota_cap}")

            append_to_ledger(local_id, platform_id, metrics, family)
            
        except Exception as e:
            print(f"  -> Execution halted for {local_id}: {e}", file=sys.stderr)
            # Hard stop only if the session token is completely dead
            if "403 Forbidden" in str(e):
                sys.exit(1)
            # Otherwise, skip this alpha and continue to the next one
            continue

        # Skip wait on the very last item
        if i < len(queue) - 1:
            if (i + 1) % BREAK_EVERY == 0:
                delay = random.randint(BREAK_MIN, BREAK_MAX)
                print(f"  [Taking a longer break for {delay//60} minutes...]")
            else:
                delay = random.randint(MIN_GAP, MAX_GAP)
                print(f"  [Sleeping for {delay} seconds...]")
            time.sleep(delay)

    print("\nQueue completely processed.")

if __name__ == "__main__":
    main()