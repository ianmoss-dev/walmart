"""
Pulls YOUR OWN Walmart purchase history into a CSV.

Uses a real (visible) browser via Playwright so you log in yourself --
the script never sees or stores your password. Your session is cached
in a local profile folder so you don't have to log in every run.

Walmart's site renders order history via client-side API calls, and the
DOM's CSS classes are auto-generated/unstable, so this script leans on
two extraction strategies:
  1) Sniff the JSON API responses the page itself loads (robust to CSS
     changes) and heuristically find order/item records in them.
  2) Fall back to scraping visible text from elements whose data-testid
     mentions "order" (more stable than class names, still may need
     tweaking if Walmart changes their markup).

Since I can't run this against your live, logged-in account myself,
strategy #1 dumps every captured JSON payload to walmart_debug_captures/
so we can adjust the field-extraction logic together after a first run
if the heuristic parser doesn't find clean records.

Note: automated scraping likely isn't covered by Walmart's Terms of Use,
even against your own account. Use at your own discretion, keep request
volume low (this script already throttles itself), and prefer Walmart's
official "Download My Data" privacy-center export if you just want a
one-time archive rather than a repeatable script.
"""

import argparse
import csv
import json
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeoutError

PROFILE_DIR = Path.home() / ".cache" / "walmart_scraper_profile"
ORDERS_URL = "https://www.walmart.com/orders"

# Keys that suggest a JSON dict represents a single order.
ORDER_KEY_HINTS = {"orderid", "ordernumber", "purchaseorderid"}
# Keys that suggest a JSON dict represents a single line item.
ITEM_KEY_HINTS = {"producttitle", "itemname", "title", "productname"}
PRICE_KEY_HINTS = {"price", "unitprice", "linetotal", "itemprice", "amount"}


def find_records(obj, path=""):
    """Recursively walk parsed JSON, yielding (path, dict) for dicts that
    look like order or line-item records based on key-name hints."""
    records = []
    if isinstance(obj, dict):
        keys_lower = {k.lower() for k in obj.keys()}
        if keys_lower & ORDER_KEY_HINTS or (
            keys_lower & ITEM_KEY_HINTS and keys_lower & PRICE_KEY_HINTS
        ):
            records.append((path, obj))
        for k, v in obj.items():
            records.extend(find_records(v, f"{path}.{k}"))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            records.extend(find_records(v, f"{path}[{i}]"))
    return records


def flatten_record(d, prefix=""):
    flat = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            flat.update(flatten_record(v, prefix=f"{key}."))
        elif isinstance(v, list):
            flat[key] = json.dumps(v)[:500]
        else:
            flat[key] = v
    return flat


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="walmart_purchase_history.csv")
    parser.add_argument("--debug-dir", default="walmart_debug_captures")
    parser.add_argument("--max-scrolls", type=int, default=25)
    parser.add_argument(
        "--headless", action="store_true",
        help="Run without a visible window. Only useful after a session "
             "is already cached in the profile dir -- you can't log in "
             "manually in headless mode.",
    )
    args = parser.parse_args()

    debug_dir = Path(args.debug_dir)
    debug_dir.mkdir(exist_ok=True)
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    captured = []

    with sync_playwright() as p:
        # Walmart's login flow runs bot-detection (PerimeterX) that flags
        # Playwright's bundled Chromium and throws up a "press & hold"
        # human-check that loops back to login. Launching real installed
        # Chrome (channel="chrome") and stripping the obvious automation
        # tells makes the session look like a normal browser.
        launch_kwargs = dict(
            headless=args.headless,
            viewport={"width": 1280, "height": 1000},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/126.0.0.0 Safari/537.36"
            ),
            locale="en-US",
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            context = p.chromium.launch_persistent_context(
                str(PROFILE_DIR), channel="chrome", **launch_kwargs
            )
        except Exception:
            # Real Chrome isn't installed -- fall back to bundled Chromium.
            context = p.chromium.launch_persistent_context(
                str(PROFILE_DIR), **launch_kwargs
            )

        # Patch over the most common automation fingerprints before any
        # page script runs.
        context.add_init_script(
            """
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
            Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
            window.chrome = { runtime: {} };
            """
        )

        page = context.pages[0] if context.pages else context.new_page()

        def on_response(response):
            ctype = response.headers.get("content-type", "")
            if "application/json" not in ctype:
                return
            try:
                body = response.json()
            except Exception:
                return
            captured.append({"url": response.url, "body": body})

        page.on("response", on_response)

        print(f"Navigating to {ORDERS_URL} ...")
        page.goto(ORDERS_URL, wait_until="domcontentloaded")
        time.sleep(2)

        if "account" in page.url.lower() and "login" in page.url.lower() or \
           page.locator("input[type='email'], input[name='email']").count() > 0:
            print(
                "\nLooks like you're not logged in. A browser window should be "
                "open -- log into your Walmart account there (handle any MFA/"
                "captcha yourself), then come back here."
            )
            input("Press Enter once you're logged in and can see your account... ")
            page.goto(ORDERS_URL, wait_until="domcontentloaded")
            time.sleep(2)

        print("Loading full order history (clicking 'show more' / scrolling)...")
        for i in range(args.max_scrolls):
            clicked = False
            for label in ("show more orders", "show more", "load more"):
                btn = page.get_by_text(re.compile(label, re.I))
                if btn.count() > 0:
                    try:
                        btn.first.click(timeout=2000)
                        clicked = True
                        time.sleep(1.5)
                        break
                    except PWTimeoutError:
                        pass
            if not clicked:
                page.mouse.wheel(0, 3000)
                time.sleep(1.2)
            if i % 5 == 0:
                print(f"  ...scroll/click pass {i + 1}/{args.max_scrolls}")

        time.sleep(2)

        # Dump raw captures for manual inspection / refining the parser later.
        for idx, cap in enumerate(captured):
            safe_name = re.sub(r"[^a-zA-Z0-9]+", "_", cap["url"])[-120:]
            out_path = debug_dir / f"{idx:03d}_{safe_name}.json"
            out_path.write_text(json.dumps(cap["body"], indent=2)[:2_000_000])
        print(f"Saved {len(captured)} captured API responses to {debug_dir}/")

        records = []
        for cap in captured:
            for path, rec in find_records(cap["body"]):
                flat = flatten_record(rec)
                flat["_source_url"] = cap["url"]
                flat["_json_path"] = path
                records.append(flat)

        if not records:
            print(
                "\nNo order-shaped records found in captured API responses.\n"
                "Falling back to scraping visible order-card text from the page.\n"
                "This will likely need manual cleanup -- check "
                f"{args.output} and {debug_dir}/ afterward."
            )
            cards = page.locator("[data-testid*=order i], [data-testid*=Order i]")
            count = cards.count()
            print(f"Found {count} elements with an 'order'-ish data-testid.")
            for i in range(count):
                text = cards.nth(i).inner_text().strip()
                if text:
                    records.append({"raw_text": text})

        if not records:
            print(
                "Couldn't find any order data automatically. Check the "
                f"debug captures in {debug_dir}/ so we can adjust the parser."
            )
            context.close()
            sys.exit(1)

        all_fields = []
        for r in records:
            for k in r:
                if k not in all_fields:
                    all_fields.append(k)

        with open(args.output, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=all_fields)
            writer.writeheader()
            for r in records:
                writer.writerow(r)

        print(f"\nWrote {len(records)} record(s) to {args.output}")
        context.close()


if __name__ == "__main__":
    main()
