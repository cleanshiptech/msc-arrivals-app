#!/usr/bin/env python3
"""
Vessels arriving at hub ports (Singapore / Busan) within a forward window,
pulled from MSC's proforma schedule (SearchSailingRoutes).

Response structure (confirmed):
  Data[]                         one entry per SERVICE for the origin->hub pair
    Key.MaritimeServiceName
    PortOfLoadUnCode / PortOfDischargeUnCode
    Routes[]                     actual sailings (weekly departures) on the service
      DepartureVoyageNo
      EstimatedDepartureDate     departure from load port
      EstimatedArrivalDate       arrival at discharge port (= the hub)
      RouteScheduleLegDetails[]
        ArrivalPortUNCode        the leg's arrival port
        EstimatedArrivalTime
        DepartureVoyageNo
        Vessel{VesselName, VesselImoCode, VesselBuiltYear, VesselFlag}
        PortCalls[]              intermediate calls

We walk every sailing, take the leg arriving at the hub, and emit one row per
sailing with the arriving vessel + hub arrival time. Rows are deduplicated
across origins (the same sailing surfaces from every upstream origin) by
(hub, IMO, voyage), then filtered to [today, today + window].

Origins: pass --origins, or --origins-file candidate_ports.csv (from
discover_routes.py), else a curated default set. Because a sailing appears from
any upstream origin, you only need enough origins to cover the services; extras
are deduped away.

Outputs:
  hub_arrivals.csv     final arrival list (all hubs)
  hub_arrivals_raw.json

Usage:
  python hub_arrivals.py
  python hub_arrivals.py --origins-file candidate_ports.csv --months 3
  python hub_arrivals.py --origins CNSHA NLRTM USLAX --dests SGSIN KRPUS
  python hub_arrivals.py --browser firefox
"""

import argparse
import csv
import json
import sys
import time
from datetime import datetime, date, timedelta

import requests

BASE = "https://www.msc.com"
PORTS_URL = f"{BASE}/api/feature/tools/GetAllAvailableCountriesAndPorts"
ROUTES_URL = f"{BASE}/api/feature/tools/SearchSailingRoutes"
DATA_SOURCE_ID = "{E9CCBD25-6FBA-4C5C-85F6-FC4F9E5A931F}"

PORTS_CACHE = "ports.json"
RAW_OUT = "hub_arrivals_raw.json"
CSV_OUT = "hub_arrivals.csv"

DEST_DEFAULT = ["SGSIN", "KRPUS"]
# Curated diverse upstream origins covering the main lanes into both hubs.
ORIGIN_DEFAULT = ["CNSHA", "CNNGB", "HKHKG", "NLRTM", "BEANR", "ESALG",
                  "LKCMB", "USLAX", "USNYC", "AEAUH", "INNSA", "ZACPT"]

FIELDS = ["Hub", "HubArrival", "VesselName", "VesselImoCode", "VesselFlag",
          "VesselBuiltYear", "DepartureVoyageNo", "Service",
          "OriginPort", "OriginDeparture", "TransitTime"]

COOKIE = ""
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Content-Type": "application/json",
    "Origin": BASE,
    "Referer": f"{BASE}/en/search-a-schedule",
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
    "X-Requested-With": "XMLHttpRequest",
}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def _parse_cookie_header(s):
    jar = {}
    for part in s.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            jar[k.strip()] = v.strip()
    return jar


def make_session(cookie_str="", browser=None, prime=True):
    s = requests.Session()
    s.headers.update(HEADERS)
    if cookie_str:
        s.cookies.update(_parse_cookie_header(cookie_str))
    elif browser:
        try:
            import browser_cookie3 as bc
            loader = {"chrome": bc.chrome, "edge": bc.edge,
                      "firefox": bc.firefox, "brave": bc.brave}[browser]
            s.cookies.update(loader(domain_name="msc.com"))
            log(f"Loaded {len(s.cookies)} cookies from {browser}")
        except Exception as e:
            log(f"! could not read {browser} cookies: {e}")
    if prime and not s.cookies:
        try:
            s.get(f"{BASE}/en/search-a-schedule", timeout=30)
            log(f"Primed session via page visit ({len(s.cookies)} cookies)")
        except requests.RequestException as e:
            log(f"! priming failed: {e}")
    return s


def get_ports(session):
    payload = None
    for method in ("get", "post"):
        try:
            r = (session.get(PORTS_URL, timeout=30) if method == "get"
                 else session.post(PORTS_URL, json={"language": "en"}, timeout=30))
            if r.status_code == 200:
                payload = r.json(); break
        except requests.RequestException as e:
            log(f"! ports {method} failed: {e}")
    if not payload:
        sys.exit("Could not fetch port list.")
    with open(PORTS_CACHE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    ports = {}
    for p in payload.get("Ports", []) or []:
        code = (p.get("LocationCode") or "").upper()
        if code and p.get("PortId") is not None:
            ports[code] = {"id": p["PortId"], "name": p.get("LocationName"),
                           "country": p.get("CountryName")}
    log(f"Resolved {len(ports)} ports.")
    return ports


def search_routes(session, from_id, to_id, from_date, retries=3, backoff=1.5):
    body = {"FromDate": from_date, "dataSourceId": DATA_SOURCE_ID,
            "fromPortId": from_id, "toPortId": to_id, "language": "en"}
    last = None
    for attempt in range(retries):
        try:
            r = session.post(ROUTES_URL, json=body, timeout=40)
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            last = str(e)
        time.sleep(backoff * (attempt + 1))
    return {"error": last}


def parse_dt(s):
    if not isinstance(s, str):
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def extract_arrivals(payload, hub_code, origin_code):
    """Yield one row per sailing arriving at hub_code."""
    out = []
    for entry in (payload.get("Data") or []):
        if not isinstance(entry, dict):
            continue                     # anomalous payloads have string entries
        key = entry.get("Key") or {}
        service = key.get("MaritimeServiceName") or entry.get("LoadingService")
        transit = entry.get("TransitTime")
        for sailing in (entry.get("Routes") or []):
            legs = sailing.get("RouteScheduleLegDetails") or []
            hub_leg = None
            for leg in legs:
                if (leg.get("ArrivalPortUNCode") or "").upper() == hub_code:
                    hub_leg = leg
                    break
            if hub_leg is None and legs:
                hub_leg = legs[-1]          # transshipment fallback: final leg
            hl = hub_leg or {}

            arr_raw = hl.get("EstimatedArrivalTime") or sailing.get("EstimatedArrivalDate")
            dt = parse_dt(arr_raw)
            if dt is None:
                continue

            vessel = hl.get("Vessel") or {}
            out.append({
                "_dt": dt,
                "Hub": hub_code,
                "HubArrival": arr_raw,
                "VesselName": vessel.get("VesselName") or sailing.get("VesselName"),
                "VesselImoCode": vessel.get("VesselImoCode"),
                "VesselFlag": vessel.get("VesselFlag"),
                "VesselBuiltYear": vessel.get("VesselBuiltYear"),
                "DepartureVoyageNo": hl.get("DepartureVoyageNo") or sailing.get("DepartureVoyageNo"),
                "Service": service,
                "OriginPort": entry.get("PortOfLoadUnCode") or origin_code,
                "OriginDeparture": sailing.get("EstimatedDepartureDate"),
                "TransitTime": transit,
            })
    return out


def load_origins_file(path):
    codes = []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            c = (row.get("LocationCode") or "").strip().upper()
            if c:
                codes.append(c)
    return codes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--origins", nargs="+", default=None)
    ap.add_argument("--origins-file", default=None, help="CSV with a LocationCode column")
    ap.add_argument("--dests", nargs="+", default=DEST_DEFAULT)
    ap.add_argument("--from-date", default=date.today().isoformat())
    ap.add_argument("--months", type=int, default=3)
    ap.add_argument("--days", type=int, default=0, help="overrides --months")
    ap.add_argument("--max-origins", type=int, default=40)
    ap.add_argument("--delay", type=float, default=0.4)
    ap.add_argument("--browser", choices=["chrome", "edge", "firefox", "brave"])
    ap.add_argument("--cookie", default="")
    args = ap.parse_args()

    today = date.today()
    horizon = today + timedelta(days=args.days if args.days else args.months * 30)
    dests = [d.upper() for d in args.dests]

    if args.origins:
        origins = [o.upper() for o in args.origins]
    elif args.origins_file:
        origins = load_origins_file(args.origins_file)
    else:
        origins = ORIGIN_DEFAULT
    origins = [o for o in origins if o not in dests][: args.max_origins]

    session = make_session(cookie_str=args.cookie or COOKIE, browser=args.browser)
    ports = get_ports(session)
    if ports.get("KRPUS", {}).get("id") == 274:
        log("Port-ID mapping sanity check OK (KRPUS=274).")

    raw_all = {}
    seen = {}   # (hub, imo, voyage) -> row ; dedupe across origins
    no_imo = []
    anomalous = {h.upper(): [] for h in dests}   # hub -> [origins with string-Data]
    anomaly_sample = {"dumped": False}

    for hub in dests:
        if hub not in ports:
            log(f"! hub {hub} not in port list, skipping")
            continue
        hub_id = ports[hub]["id"]
        for ocode in origins:
            if ocode not in ports:
                log(f"  ! unknown origin {ocode}, skipping")
                continue
            time.sleep(args.delay)
            payload = search_routes(session, ports[ocode]["id"], hub_id, args.from_date)
            raw_all[f"{ocode}->{hub}"] = payload
            if isinstance(payload, dict) and "error" in payload:
                log(f"  {ocode}->{hub}: ERROR {payload['error']}")
                continue

            data = payload.get("Data") if isinstance(payload, dict) else None
            is_anomalous = (isinstance(data, list) and data and
                            not any(isinstance(e, dict) and ("Routes" in e or "Key" in e)
                                    for e in data))
            if is_anomalous:
                anomalous[hub].append(ocode)
                if not anomaly_sample["dumped"]:
                    with open("anomaly_sample.json", "w", encoding="utf-8") as f:
                        json.dump(payload, f, ensure_ascii=False, indent=2)
                    anomaly_sample["dumped"] = True
                    log(f"  {ocode}->{hub}: anomalous Data ({len(data)} non-route entries) "
                        f"-> dumped anomaly_sample.json")
                else:
                    log(f"  {ocode}->{hub}: anomalous Data ({len(data)} entries), skipped")
                continue

            rows = extract_arrivals(payload, hub, ocode)
            added = 0
            for r in rows:
                if not (today <= r["_dt"].date() <= horizon):
                    continue
                imo = r["VesselImoCode"] or ""
                voy = r["DepartureVoyageNo"] or ""
                key = (hub, imo, voy) if (imo or voy) else (hub, r["VesselName"], r["HubArrival"])
                if key not in seen:
                    seen[key] = r
                    added += 1
                    if not imo:
                        no_imo.append(r)
            n_services = sum(1 for e in data if isinstance(e, dict)) if isinstance(data, list) else 0
            log(f"  {ocode}->{hub}: {n_services} services, +{added} new arrivals")

    rows = sorted(seen.values(), key=lambda r: (r["Hub"], r["_dt"]))

    with open(RAW_OUT, "w", encoding="utf-8") as f:
        json.dump(raw_all, f, ensure_ascii=False, indent=2)
    with open(CSV_OUT, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)

    # report
    print(f"\nWindow: {today.isoformat()} -> {horizon.isoformat()} "
          f"({(horizon - today).days} days)")
    for hub in dests:
        sub = [r for r in rows if r["Hub"] == hub]
        print("\n" + "=" * 78)
        print(f"ARRIVALS to {hub} — {len(sub)} sailings, "
              f"{len({r['VesselImoCode'] or r['VesselName'] for r in sub})} distinct vessels")
        print("=" * 78)
        if not sub:
            print("  (none)"); continue
        print(f"  {'Arrival':<17} {'Vessel':<26} {'IMO':<9} {'Voy':<8} {'Service':<16} From")
        print(f"  {'-'*16:<17} {'-'*25:<26} {'-'*8:<9} {'-'*7:<8} {'-'*15:<16} ----")
        for r in sub:
            arr = (r["HubArrival"] or "")[:16].replace("T", " ")
            print(f"  {arr:<17} {(r['VesselName'] or '')[:25]:<26} "
                  f"{r['VesselImoCode'] or '':<9} {(r['DepartureVoyageNo'] or '')[:7]:<8} "
                  f"{(r['Service'] or '')[:15]:<16} {r['OriginPort'] or ''}")

    if rows:
        furthest = max(r["_dt"] for r in rows).date()
        log(f"\nFurthest arrival: {furthest.isoformat()} ({(furthest - today).days:+d} days).")
    for hub in dests:
        if anomalous.get(hub):
            log(f"{hub}: {len(anomalous[hub])} origin lanes returned anomalous (non-route) "
                f"Data and were skipped: {' '.join(anomalous[hub][:15])}"
                + (" ..." if len(anomalous[hub]) > 15 else ""))
    if no_imo:
        log(f"Note: {len(no_imo)} arrivals had no IMO (likely transshipment legs).")
    log(f"Wrote {CSV_OUT} ({len(rows)} rows) and {RAW_OUT}.")


if __name__ == "__main__":
    main()
