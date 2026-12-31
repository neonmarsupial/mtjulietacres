#!/usr/bin/env python3
"""
Fetch active long-term rental listings for ZIP 37122 from RentCast API,
apply deterministic guardrails, and atomically update listings.json.
"""

import argparse
import json
import os
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

RENTCAST_API_URL = "https://api.rentcast.io/v1/listings/rental/long-term"
DEFAULT_ZIP = "37122"
DEFAULT_LIMIT = 500
MIN_BEDS = 3
MIN_BATHS = 2
MIN_LOT_SQFT = 43560  # 1 acre = 43,560 sq ft
LISTINGS_PATH = Path("listings.json")
SAMPLE_PATH = Path("tests/sample_response.json")
NOTIFICATION_PATH = Path(".notify_message.txt")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def is_safe_https_url(url: str) -> bool:
    """Allow strictly https:// URLs with a valid hostname."""
    if not isinstance(url, str):
        return False
    parsed = urllib.parse.urlparse(url.strip())
    return parsed.scheme == "https" and bool(parsed.netloc)


def build_search_url(address: str) -> str:
    """Build a safe https:// search URL from a listing's street address."""
    query = urllib.parse.quote_plus(f"{address} rental")
    url = f"https://www.google.com/search?q={query}"
    return url if is_safe_https_url(url) else ""


def parse_number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
        return num if num >= 0 else None
    except (ValueError, TypeError):
        return None


def evaluate_lot_size(raw_lot_sqft: Any) -> Tuple[bool, Optional[float], str]:
    """
    Returns (keep_listing, acres_or_none, acreage_status).
    - Known >= 1 acre -> (True, acres, "verified")
    - Known < 1 acre  -> (False, acres, "below_min")
    - Missing / null  -> (True, None, "unverified")
    """
    sqft = parse_number(raw_lot_sqft)
    if sqft is None or sqft == 0:
        return True, None, "unverified"
    acres = round(sqft / MIN_LOT_SQFT, 2)
    if sqft >= MIN_LOT_SQFT:
        return True, acres, "verified"
    return False, acres, "below_min"


def normalize_listing(raw: Dict[str, Any], now_iso: str) -> Optional[Dict[str, Any]]:
    """
    Validate and normalize a single RentCast listing record.
    Returns None if the listing fails required schema or bed/bath/acreage guardrails.
    """
    if not isinstance(raw, dict):
        return None

    listing_id = raw.get("id")
    if not isinstance(listing_id, str) or not listing_id.strip():
        return None
    listing_id = listing_id.strip()

    beds = parse_number(raw.get("bedrooms"))
    baths = parse_number(raw.get("bathrooms"))
    if beds is None or baths is None:
        return None
    if beds < MIN_BEDS or baths < MIN_BATHS:
        return None

    keep_lot, acres, acreage_status = evaluate_lot_size(raw.get("lotSize"))
    if not keep_lot:
        return None

    formatted_address = str(raw.get("formattedAddress") or "").strip()
    if not formatted_address:
        parts = [
            str(raw.get("addressLine1") or "").strip(),
            str(raw.get("city") or "").strip(),
            str(raw.get("state") or "").strip(),
            str(raw.get("zipCode") or "").strip(),
        ]
        formatted_address = ", ".join(p for p in parts if p)
    if not formatted_address:
        return None

    search_url = build_search_url(formatted_address)
    if not is_safe_https_url(search_url):
        return None

    price = parse_number(raw.get("price"))
    sqft = parse_number(raw.get("squareFootage"))
    status = str(raw.get("status") or "Active").strip()

    return {
        "id": listing_id,
        "address": formatted_address,
        "city": str(raw.get("city") or "Mt. Juliet").strip(),
        "state": str(raw.get("state") or "TN").strip(),
        "zipCode": str(raw.get("zipCode") or DEFAULT_ZIP).strip(),
        "price": int(price) if price is not None else None,
        "bedrooms": beds,
        "bathrooms": baths,
        "squareFootage": int(sqft) if sqft is not None else None,
        "lotSizeSqFt": int(raw["lotSize"]) if acres is not None else None,
        "acres": acres,
        "acreageStatus": acreage_status,
        "propertyType": str(raw.get("propertyType") or "Unknown").strip(),
        "status": status,
        "listedDate": raw.get("listedDate") or None,
        "searchUrl": search_url,
        "createdAt": now_iso,
        "updatedAt": now_iso,
        "lastSeenAt": now_iso,
        "previousPrice": None,
        "changeType": "new",
    }


def merge_listings(
    existing_store: Dict[str, Any],
    incoming_raw: List[Dict[str, Any]],
    now_iso: str,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Merge normalized incoming listings into the existing store keyed by RentCast id.
    Preserves createdAt for existing listings and detects meaningful price/status changes.
    """
    existing_map: Dict[str, Dict[str, Any]] = dict(existing_store.get("listings", {}))
    updated_map: Dict[str, Dict[str, Any]] = dict(existing_map)

    new_items: List[Dict[str, Any]] = []
    updated_items: List[Dict[str, Any]] = []

    for raw in incoming_raw:
        candidate = normalize_listing(raw, now_iso)
        if candidate is None:
            continue

        lid = candidate["id"]
        if lid not in existing_map:
            updated_map[lid] = candidate
            new_items.append(candidate)
        else:
            prev = existing_map[lid]
            merged = dict(candidate)
            merged["createdAt"] = prev.get("createdAt", now_iso)
            merged["lastSeenAt"] = now_iso

            price_changed = prev.get("price") != candidate.get("price")
            status_changed = prev.get("status") != candidate.get("status")

            if price_changed or status_changed:
                merged["previousPrice"] = prev.get("price")
                merged["updatedAt"] = now_iso
                merged["changeType"] = "updated"
                updated_items.append(merged)
            else:
                merged["previousPrice"] = prev.get("previousPrice")
                merged["updatedAt"] = prev.get("updatedAt", prev.get("createdAt", now_iso))
                merged["changeType"] = prev.get("changeType", "unchanged")

            updated_map[lid] = merged

    new_store = {
        "metadata": {
            "zipCode": DEFAULT_ZIP,
            "lastUpdated": now_iso,
            "totalActive": len(updated_map),
            "source": "RentCast API",
        },
        "listings": updated_map,
    }
    return new_store, new_items, updated_items


def load_json_file(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {
            "metadata": {
                "zipCode": DEFAULT_ZIP,
                "lastUpdated": None,
                "totalActive": 0,
                "source": "RentCast API",
            },
            "listings": {},
        }
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or not isinstance(data.get("listings"), dict):
        raise ValueError(f"Invalid listings store schema in {path}")
    return data


def atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    """Write JSON atomically using a temporary file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp_listings_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            json.dump(data, tmp_file, indent=2, sort_keys=True)
            tmp_file.write("\n")
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def fetch_rentcast_listings(api_key: str) -> List[Dict[str, Any]]:
    params = urllib.parse.urlencode(
        {
            "zipCode": DEFAULT_ZIP,
            "status": "Active",
            "limit": DEFAULT_LIMIT,
        }
    )
    url = f"{RENTCAST_API_URL}?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "X-Api-Key": api_key,
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if not isinstance(payload, list):
        raise ValueError("Unexpected RentCast response format: expected a JSON array.")
    return payload


def build_notification_text(new_items: List[Dict[str, Any]], updated_items: List[Dict[str, Any]]) -> str:
    lines: List[str] = []
    if new_items:
        lines.append(f"{len(new_items)} new rental(s) in {DEFAULT_ZIP}:")
        for item in new_items[:5]:
            price_str = f"${item['price']:,}/mo" if item["price"] else "Price N/A"
            lot_str = f"{item['acres']} ac" if item["acres"] is not None else "Unverified ac"
            lines.append(f"- {item['address']} | {price_str} | {item['bedrooms']:g}bd/{item['bathrooms']:g}ba | {lot_str}")
    if updated_items:
        lines.append(f"{len(updated_items)} updated rental(s) in {DEFAULT_ZIP}:")
        for item in updated_items[:5]:
            price_str = f"${item['price']:,}/mo" if item["price"] else "Price N/A"
            lines.append(f"- {item['address']} | {price_str} ({item['status']})")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Update 37122 rental listings from RentCast API.")
    parser.add_argument("--dry-run", action="store_true", help="Use tests/sample_response.json instead of the API.")
    parser.add_argument("--listings-file", type=Path, default=LISTINGS_PATH)
    parser.add_argument("--sample-file", type=Path, default=SAMPLE_PATH)
    args = parser.parse_args()

    existing_store = load_json_file(args.listings_file)

    if args.dry_run:
        print(f"[dry-run] Loading sample response from {args.sample_file}")
        with args.sample_file.open("r", encoding="utf-8") as fh:
            raw_listings = json.load(fh)
        if not isinstance(raw_listings, list):
            print("Sample file must contain a JSON array.", file=sys.stderr)
            return 1
    else:
        api_key = os.environ.get("RENTCAST_API_KEY", "").strip()
        if not api_key:
            print("ERROR: RENTCAST_API_KEY environment variable is missing.", file=sys.stderr)
            return 1
        try:
            raw_listings = fetch_rentcast_listings(api_key)
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            print(f"WARNING: RentCast request failed ({exc}). Keeping existing {args.listings_file}.", file=sys.stderr)
            return 0

    if not raw_listings:
        print(f"WARNING: Zero listings returned. Keeping existing {args.listings_file}.")
        return 0

    now_iso = utc_now_iso()
    new_store, new_items, updated_items = merge_listings(existing_store, raw_listings, now_iso)

    print(
        f"Processed {len(raw_listings)} raw listing(s): "
        f"{len(new_items)} new, {len(updated_items)} updated, "
        f"{new_store['metadata']['totalActive']} total qualifying."
    )

    if args.dry_run:
        print("[dry-run] Skipping write to listings.json.")
        return 0

    atomic_write_json(args.listings_file, new_store)

    if new_items or updated_items:
        msg = build_notification_text(new_items, updated_items)
        NOTIFICATION_PATH.write_text(msg, encoding="utf-8")
        print("Notification payload written for workflow.")
    elif NOTIFICATION_PATH.exists():
        NOTIFICATION_PATH.unlink()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
