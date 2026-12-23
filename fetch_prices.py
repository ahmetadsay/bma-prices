#!/usr/bin/env python3
"""
Reads the Queen price a shopper actually sees for each mattress in
products.json, and writes prices.json for BestMattressAustralia.com.au.

Two readings per product:

  list price  from the store's Shopify /products/<handle>.js — reliable, but it
              is the list price, and for brands that discount client-side it
              never shows the sale.
  shelf price from the rendered product page in a real browser, after the
              store's own scripts have run — see extract.js.

`sale` is written only when the shelf price is lower than the list price.

Member prices (2026-10-12). Sleep Republic and Ecosa now show their 20% off as
a "Member Price" that anyone gets by giving an email address. When a member
price is below every other price on the page, it becomes `sale` and the entry
carries "member": true, so the site can say "member price, free sign-up".

Stores that are not on Shopify (Emma, Ecosa, Sleeping Duck, Ergoflex, added
2026-10-05; Origin until it moved to Shopify on 2026-12-07) carry a "reader"
in products.json instead of a variant id.
Their Queen price comes straight from data the page itself ships — JSON-LD,
WooCommerce's variation list, Next.js page data or Ergoflex's basket data —
see page_price(). No browser is needed for them; method is "page".

If a page cannot be read, it is tried once more after a pause, and if that
fails too the last good reading is kept for up to seven days. After that the product falls back to its list price with no sale, because an
old sale price may have ended and the safe mistake is to quote too high, never
too low.

    python fetch_prices.py               full run (needs Playwright + Chromium)
    python fetch_prices.py --no-browser  list prices only, for a quick local check
"""

import datetime as dt
import html as htmllib
import json
import pathlib
import re
import statistics as st
import sys
import time
import urllib.request
from urllib.parse import urlparse

HERE = pathlib.Path(__file__).parent
OUT = HERE / "prices.json"
HISTORY = HERE / "history.json"
STALE_DAYS = 7
# The run goes red (so someone looks) when a product has had no fresh reading
# for STUCK_DAYS runs in a row, or when more than MAX_FAILURES products fail at
# once, which points at the bot rather than at one store. A store that has a
# bad day stays quiet: Origin's Store API answered GitHub's runner with
# something other than JSON on 18, 23 and 25 October 2026, and on 25 October a
# red run threw away the 73 readings that had worked.
STUCK_DAYS = 3
MAX_FAILURES = 10
RETRY_PAUSE = 20          # seconds before the second attempt at a failed read
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"


def list_price(product):
    req = urllib.request.Request(product["url"] + ".js", headers={"User-Agent": UA})
    data = json.loads(urllib.request.urlopen(req, timeout=30).read())
    for v in data["variants"]:
        if v["id"] == product["variant"]:
            price = v["price"] / 100
            compare = (v.get("compare_at_price") or 0) / 100
            return max(price, compare), price
    raise ValueError(f"variant {product['variant']} not found")


def fetch_html(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-AU"})
    return urllib.request.urlopen(req, timeout=40).read().decode("utf-8", "replace")


def _ld_products(html):
    """Every schema.org Product in the page's JSON-LD, ProductGroup variants included."""
    found = []

    def walk(o):
        if isinstance(o, dict):
            if o.get("@type") == "Product":
                found.append(o)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    for block in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html, re.S):
        try:
            walk(json.loads(block))
        except ValueError:
            continue
    return found


def page_price(p):
    """(rrp, sale) for a store that is not on Shopify, read from data the page
    itself carries, so no browser is needed. Each reader names the one place in
    that store's HTML where the Queen price lives. sale is None when no discount
    shows. "no_was": true records the selling price only, and never the store's
    own "was" figure (see Emma in products.json). The third value is True when
    sale is a member price (schema.org validForMemberTier, e.g. Ecosa)."""
    reader = p["reader"]
    rrp = sale = member = None
    # wcstore reads JSON, not the page: WooCommerce's public Store API for one
    # variation. Origin's product page came back from GitHub's US runner without
    # its variation list on 2026-10-06; the API answers the same either way.
    html = "" if reader == "wcstore" else fetch_html(p["url"])

    if reader == "wcstore":
        api = "{0.scheme}://{0.netloc}/wp-json/wc/store/v1/products/{1}".format(urlparse(p["url"]), p["variant"])
        body = fetch_html(api)
        try:
            prices = json.loads(body)["prices"]
        except ValueError:
            raise ValueError(f"Store API sent something other than JSON: {body[:150]!r}")
        unit = 10 ** int(prices.get("currency_minor_unit", 2))
        price, regular = int(prices["price"]) / unit, int(prices["regular_price"]) / unit
        rrp, sale = (regular, price) if regular > price else (price, None)

    elif reader == "jsonld":
        # A Product (or ProductGroup variant) whose name matches, e.g. "| Queen".
        for prod in _ld_products(html):
            if re.search(p["match"], prod.get("name", "")):
                offer = prod.get("offers") or {}
                offer = offer[0] if isinstance(offer, list) else offer
                spec = offer.get("priceSpecification") or []
                if offer.get("price") is not None:
                    price = float(offer["price"])
                else:
                    # Lounge Lovers (2026-11-21) puts the price only in a plain
                    # PriceSpecification, with no priceType and no member tier.
                    plain = [s for s in (spec if isinstance(spec, list) else [spec])
                             if s.get("price") is not None and not s.get("validForMemberTier")
                             and "Strikethrough" not in str(s.get("priceType", ""))]
                    price = float(plain[0]["price"])
                was = None
                for s in spec if isinstance(spec, list) else [spec]:
                    if "Strikethrough" in str(s.get("priceType", "")):
                        was = float(s["price"])
                    elif s.get("validForMemberTier") and s.get("price") is not None:
                        mp = float(s["price"])
                        member = mp if member is None else min(member, mp)
                rrp, sale = (was, price) if was and was > price else (price, None)
                break

    elif reader == "woocommerce":
        # WooCommerce's variation list: display_price is what the shopper pays.
        m = re.search(r'data-product_variations="([^"]*)"', html)
        for v in json.loads(htmllib.unescape(m.group(1))) if m else []:
            if any(re.search(p["match"], str(a)) for a in v.get("attributes", {}).values()):
                price, regular = float(v["display_price"]), float(v["display_regular_price"])
                rrp, sale = (regular, price) if regular > price else (price, None)
                break

    elif reader == "nextjs":
        # Next.js page data: a variants list keyed by SKU.
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
        for v in re.finditer(r'\{"price":(\d+(?:\.\d+)?),"options":\{[^}]*\},"sku":"([^"]+)"', m.group(1) if m else ""):
            if v.group(2) == p["sku"]:
                rrp = float(v.group(1))
                break

    elif reader == "ergoflex":
        # Ergoflex's basket data: {"<id>":{"ID":"<id>","RRP":..,"Price":..,"ReducedPrice":..}}
        m = re.search(r'"%s":\{"ID":"%s",(.*?)\}' % (p["sku"], p["sku"]), html)
        if m:
            data = json.loads("{" + m.group(1) + "}")
            full = max(float(data.get("RRP") or 0), float(data.get("Price") or 0))
            reduced = float(data.get("ReducedPrice") or 0)
            rrp, sale = (full, reduced) if 0 < reduced < full else (full, None)

    if rrp is None:
        raise ValueError(f"{reader}: no Queen price found")
    is_member = False
    if member and rrp * 0.5 <= member < (sale or rrp):
        sale, is_member = member, True
    if p.get("no_was"):
        rrp, sale, is_member = (sale or rrp), None, False
    lo = p.get("min", 200)
    if not lo <= (sale or rrp) <= 10000:
        raise ValueError(f"{reader}: implausible price {sale or rrp}")
    return rrp, sale, is_member


def twice(read, p):
    """read(p), and once more after a pause if it fails: most failures are a
    store having a bad minute."""
    try:
        return read(p)
    except Exception:  # noqa: BLE001
        time.sleep(RETRY_PAUSE)
        return read(p)


# One set of mattresses, the same every week, so the figure moves with prices and
# not with the line-up: every scored mattress on file since October 2026.
TYPICAL_KEYS = ("ecosa", "emma", "ergoflex", "koala", "luxara", "onebed", "origin", "peace-lily", "sleep-firm",
                "sleep-republic", "sleep-republic-es", "sleep-republic-luxe", "sleeping-duck", "yinahla")
TYPICAL_FROM = dt.date(2026, 10, 12)  # the first Monday with a week of readings for all of them
TYPICAL_CARRY = 7                     # a day without a reading uses the last one, up to this many days old
TYPICAL_MIN = 12                      # fewer mattresses than this: no figure


def typical_price(series, today):
    """Median Queen price over TYPICAL_KEYS, today and per week (Monday to Sunday), to the nearest $10."""
    def ten(x):
        return int(x / 10 + 0.5) * 10

    def price(key, day):
        dates = [d for d in series.get(key, {}) if 0 <= (day - dt.date.fromisoformat(d)).days <= TYPICAL_CARRY]
        if not dates:
            return None
        rrp, sale = series[key][max(dates)][:2]
        return sale or rrp

    now = sorted(p for p in (price(k, today) for k in TYPICAL_KEYS) if p)
    if len(now) < TYPICAL_MIN:
        return None
    q1, median, q3 = st.quantiles(now, n=4, method="inclusive")

    weeks, monday = [], TYPICAL_FROM
    while monday <= today:
        days = [monday + dt.timedelta(i) for i in range(7) if monday + dt.timedelta(i) <= today]
        means = []
        for key in TYPICAL_KEYS:
            seen = [p for p in (price(key, d) for d in days) if p]
            if seen:
                means.append(st.mean(seen))
        if len(means) >= TYPICAL_MIN:
            weeks.append([monday.isoformat(), ten(st.median(means))])
        monday += dt.timedelta(7)

    return {"read": today.isoformat(), "n": len(now), "today": ten(median), "low": ten(now[0]), "high": ten(now[-1]),
            "from": ten(q1), "to": ten(q3), "weeks": weeks}


def main():
    use_browser = "--no-browser" not in sys.argv
    products = json.loads((HERE / "products.json").read_text())
    previous = json.loads(OUT.read_text())["brands"] if OUT.exists() else {}
    today = dt.date.today()
    extract = (HERE / "extract.js").read_text()

    page = browser = pw = None
    if use_browser:
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        browser = pw.chromium.launch()
        context = browser.new_context(user_agent=UA, locale="en-AU", timezone_id="Australia/Sydney")
        # GitHub's runners are in the US, and Shopify serves a US visitor a
        # different market with different promotions. These are the cookies an
        # Australian visitor carries; they select the AU market.
        cookies = []
        for host in {urlparse(p["url"]).hostname for p in products if not p.get("reader")}:
            domain = "." + (host[4:] if host.startswith("www.") else host)
            for name, value in (("localization", "AU"), ("cart_currency", "AUD")):
                cookies.append({"name": name, "value": value, "domain": domain, "path": "/"})
        context.add_cookies(cookies)
        page = context.new_page()

    brands, failures, unread = {}, [], []
    for p in products:
        key = p["key"]
        if p.get("reader"):
            # Not on Shopify: one reading straight from the page's own data.
            try:
                rrp, sale, is_member = twice(page_price, p)
            except Exception as e:  # noqa: BLE001
                failures.append(f"{key}: page data — {e}")
                unread.append(key)
                if key in previous:
                    brands[key] = previous[key]
                continue
            brands[key] = {
                "name": p["name"], "size": p["size"], "review": p["review"],
                "source": p["url"], "rrp": round(rrp),
                "sale": round(sale) if sale else None,
                "method": "page", "read": today.isoformat(),
            }
            if is_member:
                brands[key]["member"] = True
            entry = brands[key]
            shown = f"${entry['sale']:,} (list ${entry['rrp']:,})" if entry["sale"] else f"${entry['rrp']:,}"
            print(f"  {key:28} {shown:26} page")
            continue
        try:
            rrp, server_price = twice(list_price, p)
        except Exception as e:  # noqa: BLE001
            failures.append(f"{key}: list price — {e}")
            unread.append(key)
            if key in previous:
                brands[key] = previous[key]
            continue

        shelf, member, method = None, None, "server"
        # Lowest shelf price believed: half the list price, or just under the
        # store's own price when the store itself sells for less than half.
        floor = min(rrp * 0.5, server_price * 0.98)
        # "store_price": true skips the page. OneBed's quilt and protector pages
        # list every size and version side by side, so the first amount shown can
        # belong to another one: until 23 Dec 2026 the quilt pair was read as
        # $200, the price of the single quilt, while the store charged $275.
        if page and not p.get("store_price"):
            try:
                url = f"{p['url']}?variant={p['variant']}"
                resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(4000)   # the stores' discount scripts run after load
                result = page.evaluate(extract, {"rrp": rrp, "floor": floor, "server": server_price})
                status = resp.status if resp else "?"
                refused = None
                if not result.get("form") and not result.get("seen"):
                    refused = result.get("blocked") or (f"HTTP {status}" if status == 403 else None)
                if refused:
                    # Turned away, not a slow page: Sleep Republic's bot filter
                    # (Blockify, from 19 Nov 2026) and Protect-A-Bed's HTTP 403
                    # for three of its pages. A reload 30 s later got the same
                    # answer in every run from 19 Nov to 7 Dec, so the list
                    # price is used straight away.
                    print(f"  {key}: turned away by the store ({refused}), list price only")
                elif not result.get("form") and not result.get("seen"):
                    # An empty page: no cart form, no amount at all. Sleep
                    # Collective's stores serve one for a product opened right
                    # after another from the same store (run log, 6 Nov 2026),
                    # so wait and load it once more.
                    print(f"  {key}: empty page (HTTP {status}), loading again in 30 s")
                    page.wait_for_timeout(30000)
                    resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(4000)
                    result = page.evaluate(extract, {"rrp": rrp, "floor": floor, "server": server_price})
                if (not result.get("price") or result["price"] >= rrp) and not result.get("member") and not refused:
                    # No discount yet. The discount apps sometimes finish late,
                    # and a missed discount would publish the list price, so
                    # look once more before believing it.
                    page.wait_for_timeout(8000)
                    result = page.evaluate(extract, {"rrp": rrp, "floor": floor, "server": server_price})
                country = result.get("country")
                if country and country != "AU":
                    # Read in the wrong market: that is some other country's price.
                    failures.append(f"{key}: served market {country}, not AU")
                else:
                    shelf = result["price"]
                    if (not shelf or shelf >= rrp) and server_price < rrp and result.get("serverShown"):
                        # No discount read, yet the page shows the store's own
                        # lower price, not crossed out: the first amount was a
                        # compare-at price struck some other way (Newentor).
                        shelf = server_price
                    member = result.get("member")
                    method = "browser" if shelf else "server"
                    if not shelf and not member and not refused:
                        # The page gave no usable amount: log what it did show,
                        # so a changed page can be diagnosed from the run log.
                        print(f"  {key}: no price read; form {result.get('form')}, amounts {result.get('seen')}")
            except Exception as e:  # noqa: BLE001
                failures.append(f"{key}: page — {e}")

        entry = {
            "name": p["name"], "size": p["size"], "review": p["review"],
            "source": p["url"], "rrp": round(rrp), "sale": None,
            "method": method, "read": today.isoformat(),
        }

        if shelf is not None:
            if shelf < rrp:
                entry["sale"] = round(shelf)
        else:
            # No shelf reading. When the store's own price is already below the
            # list price, use it: it is today's reading, and never below what a
            # shopper pays (Shopify charges that price; discount apps can only
            # take more off). Sleep Republic moved its sale into the Shopify
            # price on 20 Nov 2026, and while its pages rendered empty for the
            # bot (18-23 Nov) it went from 25% to 30% off; a carried reading
            # kept the old 25%. Only when the store's price shows no discount
            # is a recent browser reading of the same list price carried
            # (client-side discounts the .js cannot see). A reading already
            # carried once keeps its original date, so it can be carried again
            # until that date is STALE_DAYS old.
            old = previous.get(key)
            fresh = (
                use_browser and old and old.get("method") in ("browser", "carried")
                and old.get("rrp") == round(rrp)
                and (today - dt.date.fromisoformat(old.get("read", "1970-01-01"))).days <= STALE_DAYS
            )
            if server_price < rrp:
                entry["sale"] = round(server_price)
            elif fresh:
                entry.update(sale=old.get("sale"), method="carried", read=old["read"])
                if old.get("member"):
                    entry["member"] = True

        # A member price anyone can get with an email address, below everything
        # else on the page, is the price a reader can actually pay.
        if member and rrp * 0.5 <= member < (entry["sale"] or rrp):
            entry["sale"] = round(member)
            entry["member"] = True

        if p.get("no_was"):
            # As in page_price(): the store's crossed-out figure is not its own
            # former price (Origin's Shopify compare-at price is labelled
            # "Similar Brands Avg Price"), so only what a shopper pays is kept,
            # as rrp, with no sale.
            entry["rrp"], entry["sale"] = entry["sale"] or entry["rrp"], None
            entry.pop("member", None)

        brands[key] = entry
        shown = f"${entry['sale']:,} (list ${entry['rrp']:,})" if entry["sale"] else f"${entry['rrp']:,}"
        print(f"  {key:28} {shown:26} {entry['method']}{' member' if entry.get('member') else ''}")

    if browser:
        browser.close()
        pw.stop()

    # One point per product per reading date. A carried entry is an older
    # reading already on file, so it adds nothing; a later run on the same day
    # replaces the earlier one, which is how a misread gets corrected.
    history = json.loads(HISTORY.read_text()) if HISTORY.exists() else {}
    series = history.setdefault("brands", {})
    for key, entry in brands.items():
        if entry.get("method") == "carried":
            continue
        point = [entry["rrp"], entry["sale"]] + (["member"] if entry.get("member") else [])
        series.setdefault(key, {})[entry["read"]] = point
    history["_readme"] = ("Every reading fetch_prices.py has made, by product and date: "
                          "[rrp, sale], plus \"member\" when sale was a member price "
                          "(from 2026-10-12). sale is null when no discount was showing.")
    history["brands"] = {k: dict(sorted(v.items())) for k, v in sorted(series.items())}
    HISTORY.write_text(json.dumps(history, indent=1) + "\n")

    OUT.write_text(json.dumps({
        "_readme": "Written by fetch_prices.py every few days. Do not hand-edit. "
                   "`sale` is the price a shopper saw on the rendered product page, "
                   "present only when it was below the list price `rrp`. "
                   "`member`: true means `sale` is a member price, open to anyone "
                   "who signs up with an email address.",
        "_checked": today.isoformat(),
        "_generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "typical": typical_price(history["brands"], today),
        "brands": brands,
    }, indent=2) + "\n")

    print(f"\n{len(brands)} written, {len(failures)} failed")
    for f in failures:
        print("  FAILED", f)
    # Unread today, and its last good reading is STUCK_DAYS or more old.
    stuck = [k for k in unread
             if (today - dt.date.fromisoformat(brands.get(k, {}).get("read", "1970-01-01"))).days >= STUCK_DAYS]
    for k in stuck:
        print(f"  STUCK {k}: no fresh reading since {brands.get(k, {}).get('read', 'ever')}")
    if stuck or len(failures) > MAX_FAILURES:
        sys.exit(1)


if __name__ == "__main__":
    main()
