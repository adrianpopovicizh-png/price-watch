#!/usr/bin/env python3
"""Price watch: checks the items in items.yaml once a day and emails you
only when your exact version (colour, size, ...) is in stock AND its price
is clearly below its usual price, or below a target you set.

Usage
  python tracker.py                 run the daily check (sends email if needed)
  python tracker.py --no-email      run the check but only print the email
  python tracker.py --inspect URL   list a product's options, sizes and prices
  python tracker.py --test-email    send a short test email

Email settings come from environment variables (GitHub secrets):
  SMTP_USER      Gmail address that sends the alerts
  SMTP_PASSWORD  Gmail app password for that address
  MAIL_TO        where alerts go (defaults to SMTP_USER)
"""
import argparse
import datetime as dt
import html
import json
import os
import re
import smtplib
import statistics
import sys
import time
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import requests
import yaml

ROOT = Path(__file__).resolve().parent
ITEMS_FILE = ROOT / "items.yaml"
HISTORY_FILE = ROOT / "data" / "history.json"
TEMPLATE_FILE = ROOT / "dashboard_template.html"
DASHBOARD_FILE = ROOT / "docs" / "index.html"
TZ = ZoneInfo("Europe/Zurich")

DEFAULTS = {
    "drop_percent": 10,          # alert when price is >= this % below the usual price
    "usual_window_days": 60,     # the usual price = median over this many days
    "min_history_days": 7,       # days of data needed before "usual" means anything
    "further_drop_percent": 3,   # after an alert, only re-alert if it drops this much more
    "error_days_before_notice": 3,
}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA, "Accept-Language": "en;q=0.9,de;q=0.8"})


class ItemError(Exception):
    """A problem with one item that should be reported, not crash the run."""


def http_get(url, want_json=False):
    r = SESSION.get(url, timeout=30)
    r.raise_for_status()
    return r.json() if want_json else r.text


# ---------------------------------------------------------------- helpers
def norm(s):
    s = re.sub(r"\s+", " ", str(s if s is not None else "")).strip().lower()
    s = s.replace("colour", "color")
    try:  # "10.0" == "10", "7.50" == "7.5"
        f = float(s)
        return ("%f" % f).rstrip("0").rstrip(".")
    except ValueError:
        return s


def money(value, currency):
    if value is None:
        return "–"
    sym = {"USD": "$", "EUR": "€", "GBP": "£"}.get(currency or "")
    return f"{sym}{value:,.2f}" if sym else f"{currency or ''} {value:,.2f}".strip()


def today_local():
    return dt.datetime.now(TZ).date()


# ---------------------------------------------------------------- Shopify
_currency_cache = {}


def shopify_urls(url):
    parts = urlsplit(url)
    m = re.search(r"/products/([^/?#]+)", parts.path)
    if not m:
        return None
    handle = m.group(1).removesuffix(".js").removesuffix(".json")
    loc = re.match(r"^/([a-z]{2}(?:-[a-z]{2})?)/", parts.path, re.I)  # e.g. /en-ch/
    prefix = f"/{loc.group(1)}" if loc else ""
    base = f"{parts.scheme}://{parts.netloc}{prefix}"
    variant_id = parse_qs(parts.query).get("variant", [None])[0]
    return base, f"{base}/products/{handle}.js", variant_id


def shopify_currency(base):
    if base not in _currency_cache:
        try:
            _currency_cache[base] = http_get(f"{base}/cart.js", want_json=True).get("currency", "")
        except Exception:
            _currency_cache[base] = ""
    return _currency_cache[base]


def option_names(product):
    return [o["name"] if isinstance(o, dict) else str(o) for o in product.get("options", [])]


def variant_options(v, names):
    return {norm(n): v.get(f"option{i + 1}") for i, n in enumerate(names)}


def choose_variant(product, wanted, variant_id):
    variants, names = product["variants"], option_names(product)
    if variant_id:
        for v in variants:
            if str(v["id"]) == str(variant_id):
                return v
    if not wanted:
        if len(variants) == 1:
            return variants[0]
        raise ItemError("This product comes in several versions. Add a 'variant:' line, "
                        f"e.g. variant: {{{names[0]}: ...}}. Options: {describe_options(product)}")
    want = {norm(k): norm(v) for k, v in wanted.items()}

    def same(shop_value, val):  # "43" matches the shop's "9 | 43" (US | EU sizes)
        parts = {norm(p) for p in re.split(r"[|/]", str(shop_value or ""))}
        return norm(shop_value) == val or val in parts

    for v in variants:
        opts = variant_options(v, names)
        if all(k in opts and same(opts[k], val) for k, val in want.items()):
            return v
    raise ItemError(f"No version matches {wanted}. Options: {describe_options(product)}")


def describe_options(product):
    out = []
    for o in product.get("options", []):
        if isinstance(o, dict):
            out.append(f"{o['name']} = {', '.join(map(str, o.get('values', [])))}")
    return "; ".join(out)


def read_shopify(item, urls):
    base, js_url, variant_id = urls
    product = http_get(js_url, want_json=True)
    if not isinstance(product, dict) or "variants" not in product:
        raise ValueError("not a Shopify product")
    v = choose_variant(product, item.get("variant"), variant_id)
    names = option_names(product)
    chosen = variant_options(v, names)
    size_key = next((norm(n) for n in names if "size" in norm(n)), None)
    sizes = []
    if size_key:  # sizes in stock for the same colour/width as the chosen version
        for other in product["variants"]:
            o = variant_options(other, names)
            same_rest = all(norm(o[k]) == norm(chosen[k]) for k in o if k != size_key)
            if other.get("available") and same_rest:
                sizes.append(str(o[size_key]))
    was = v.get("compare_at_price")
    label = ", ".join(f"{n} {v.get(f'option{i + 1}')}" for i, n in enumerate(names)
                      if v.get(f"option{i + 1}") and n.lower() != "title")
    return {
        "title": product.get("title"),
        "variant": label or None,
        "price": v["price"] / 100,
        "was": was / 100 if was else None,
        "currency": item.get("currency") or shopify_currency(base),
        "available": bool(v.get("available")),
        "sizes": sizes,
    }


# ---------------------------------------------------------------- any shop (schema.org data)
def _walk(node):
    if isinstance(node, dict):
        yield node
        for x in node.values():
            yield from _walk(x)
    elif isinstance(node, list):
        for x in node:
            yield from _walk(x)


def _offers(o):
    o = o.get("offers") if isinstance(o, dict) else None
    if isinstance(o, dict) and "offers" in o:
        o = o["offers"]
    return o if isinstance(o, list) else [o] if isinstance(o, dict) else []


def read_generic(item):
    page = http_get(item["url"])
    blocks = re.findall(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", page, re.S | re.I)
    rows = []
    for b in blocks:
        try:
            data = json.loads(b.strip())
        except ValueError:
            continue
        for node in _walk(data):
            types = node.get("@type")
            types = types if isinstance(types, list) else [types]
            if "Product" not in types:
                continue
            label = " ".join(str(node.get(k, "")) for k in ("name", "color", "size", "sku"))
            for off in _offers(node):
                price = off.get("price") or off.get("lowPrice")
                if price in (None, ""):
                    continue
                avail = str(off.get("availability", ""))
                rows.append({
                    "label": norm(label + " " + str(off.get("name", "")) + " " + str(off.get("sku", ""))),
                    "title": node.get("name"),
                    "price": float(str(price).replace(",", "")),
                    "currency": off.get("priceCurrency", ""),
                    "available": (None if not avail else
                                  any(s in avail for s in ("InStock", "LimitedAvailability", "OnlineOnly"))),
                })
    if not rows:
        m = re.search(r'property="(?:product|og):price:amount"\s+content="([\d.,]+)"', page)
        if not m:
            raise ItemError("Couldn't find a price on this page (the shop may block automated visits).")
        c = re.search(r'property="(?:product|og):price:currency"\s+content="(\w+)"', page)
        rows = [{"label": "", "title": None, "price": float(m.group(1).replace(",", "")),
                 "currency": c.group(1) if c else "", "available": None}]
    wanted = item.get("variant") or {}
    if wanted:
        def hit(r):
            return all(re.search(rf"(?<![\w.]){re.escape(norm(val))}(?![\w.])", r["label"])
                       for val in wanted.values())
        rows = [r for r in rows if hit(r)] or None
        if rows is None:
            raise ItemError(f"Couldn't find the version {wanted} on this page.")
    r = rows[0]
    avail = r["available"] if len(rows) == 1 else any(x["available"] for x in rows)
    return {"title": r["title"], "variant": ", ".join(map(str, wanted.values())) or None,
            "price": r["price"], "was": None, "currency": item.get("currency") or r["currency"],
            "available": avail, "sizes": []}


def read_item(item):
    urls = shopify_urls(item["url"])
    if urls:
        try:
            return read_shopify(item, urls)
        except ItemError:
            raise
        except Exception:
            pass  # not Shopify after all, or the .js endpoint is closed
    return read_generic(item)


# ---------------------------------------------------------------- the daily check
def load_config():
    cfg = yaml.safe_load(ITEMS_FILE.read_text(encoding="utf-8")) or {}
    settings = {**DEFAULTS, **(cfg.get("settings") or {})}
    items = [i for i in (cfg.get("items") or []) if i and i.get("url") and not i.get("paused")]
    for i in items:
        i.setdefault("id", re.sub(r"[^a-z0-9]+", "-", (i.get("name") or i["url"]).lower()).strip("-")[:60])
    return settings, items


def load_history():
    if HISTORY_FILE.exists():
        return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    return {"items": {}}


def usual_price(points, today, settings):
    start = today - dt.timedelta(days=settings["usual_window_days"])
    prices = [p["p"] for p in points
              if p["d"] != today.isoformat() and dt.date.fromisoformat(p["d"]) >= start]
    if len(prices) < settings["min_history_days"]:
        return None
    return round(statistics.median(prices), 2)


def check_item(item, rec, obs, today, s):
    """Update the item's record with today's reading; return alert events."""
    events = []
    drop = item.get("drop_percent", s["drop_percent"])
    target = item.get("target_price")
    need_stock = item.get("require_in_stock", True)
    prev = rec["points"][-1] if rec["points"] else None
    point = {"d": today.isoformat(), "p": obs["price"], "ok": obs["available"]}
    if obs.get("was"):
        point["was"] = obs["was"]
    rec["points"] = [p for p in rec["points"] if p["d"] != point["d"]] + [point]
    usual = usual_price(rec["points"], today, s)
    rec.update(usual=usual, currency=obs["currency"], sizes=obs["sizes"],
               variant=obs.get("variant") or rec.get("variant"), errors=0, last_error=None,
               error_noticed=False, checked=today.isoformat())

    price = obs["price"]
    reasons = []
    if usual and price <= usual * (1 - drop / 100):
        reasons.append(f"{round(100 * (1 - price / usual))}% below its usual {money(usual, obs['currency'])}")
    if target and price <= target:
        reasons.append(f"at or under your target {money(target, obs['currency'])}")
    in_stock = (not need_stock) or obs["available"] in (True, None)  # None = shop doesn't say
    is_deal = bool(reasons) and in_stock

    alert = rec.setdefault("alert", {"active": False})
    base = dict(id=item["id"], name=item.get("name") or obs["title"], url=item["url"], price=price,
                currency=obs["currency"], usual=usual, target=target, sizes=obs["sizes"],
                variant=rec.get("variant"), stock_unknown=obs["available"] is None, reasons=reasons)
    if is_deal:
        if not alert["active"]:
            events.append({**base, "kind": "deal"})
            rec["alert"] = {"active": True, "price": price, "d": today.isoformat()}
        elif price <= alert["price"] * (1 - s["further_drop_percent"] / 100):
            events.append({**base, "kind": "further", "previous": alert["price"]})
            rec["alert"] = {"active": True, "price": price, "d": today.isoformat()}
    else:
        rec["alert"] = {"active": False}
        if (item.get("notify_back_in_stock") and prev and prev.get("ok") is False
                and obs["available"] is True):
            events.append({**base, "kind": "back"})
    return events


def run(send=True, save=True, today=None):
    s, items = load_config()
    hist = load_history()
    today = today or today_local()
    events = []
    for n, item in enumerate(items):
        rec = hist["items"].setdefault(item["id"], {"points": []})
        rec.update(name=item.get("name"), url=item["url"], target=item.get("target_price"),
                   drop=item.get("drop_percent", s["drop_percent"]))
        try:
            obs = read_item(item)
        except Exception as e:  # keep going with the other items
            rec["errors"] = rec.get("errors", 0) + 1
            rec["last_error"] = str(e)[:300]
            print(f"[{item['id']}] ERROR: {e}", file=sys.stderr)
            if rec["errors"] >= s["error_days_before_notice"] and not rec.get("error_noticed"):
                events.append({"kind": "error", "id": item["id"], "name": item.get("name") or item["id"],
                               "url": item["url"], "message": rec["last_error"], "days": rec["errors"]})
                rec["error_noticed"] = True
            continue
        if not rec.get("name"):
            rec["name"] = obs["title"]
        events += check_item(item, rec, obs, today, s)
        print(f"[{item['id']}] {money(obs['price'], obs['currency'])} "
              f"in_stock={obs['available']} usual={rec['usual']}")
        if n < len(items) - 1:
            time.sleep(2)  # be polite to the shops
    hist["checked_at"] = dt.datetime.now(TZ).isoformat(timespec="minutes")
    hist["settings"] = s
    if save:
        HISTORY_FILE.parent.mkdir(exist_ok=True)
        HISTORY_FILE.write_text(json.dumps(hist, indent=1, ensure_ascii=False), encoding="utf-8")
        write_dashboard(hist, [i["id"] for i in items])
    if events:
        subject, text, body = compose_email(events)
        if send:
            send_email(subject, text, body)
        else:
            print("\n--- email that would be sent ---\nSubject:", subject, "\n", text)
    return events


# ---------------------------------------------------------------- email
def compose_email(events):
    deals = [e for e in events if e["kind"] in ("deal", "further")]
    if len(events) == 1:
        e = events[0]
        subject = {"deal": f"Price drop: {e['name']} now {money(e.get('price'), e.get('currency'))}",
                   "further": f"Even cheaper: {e['name']} now {money(e.get('price'), e.get('currency'))}",
                   "back": f"Back in your size: {e['name']}",
                   "error": f"Price watch can't read: {e['name']}"}[e["kind"]]
    else:
        subject = f"Price watch: {len(deals)} price drop{'s' * (len(deals) != 1)}" if deals \
            else f"Price watch: {len(events)} updates"
    text_parts, html_parts = [], []
    for e in events:
        name, url = html.escape(e["name"] or ""), html.escape(e["url"], quote=True)
        if e["kind"] == "error":
            line = (f"{e['name']}: couldn't read the price for {e['days']} days in a row. "
                    f"Reason: {e['message']}. The shop may have changed its page.")
            text_parts.append(line + f"\n{e['url']}")
            html_parts.append(f"<p style='margin:0 0 18px'><b>{name}</b><br>"
                              f"Couldn't read the price for {e['days']} days in a row.<br>"
                              f"<span style='color:#666'>{html.escape(e['message'])}</span><br>"
                              f"<a href='{url}'>Open the page</a></p>")
            continue
        price = money(e["price"], e["currency"])
        head = {"deal": "Price drop", "further": f"Dropped again (was {money(e.get('previous'), e['currency'])} "
                "when I last told you)", "back": "Back in stock in your size"}[e["kind"]]
        why = "; ".join(e["reasons"])
        variant = f" — {e['variant']}" if e.get("variant") else ""
        sizes = f"Sizes in stock: {', '.join(e['sizes'])}" if e.get("sizes") else ""
        stock_note = "Note: this shop doesn't say whether your size is in stock." if e["stock_unknown"] else ""
        text_parts.append("\n".join(x for x in (f"{head}: {e['name']}{variant}", f"Now {price}. {why}".strip(),
                                                sizes, stock_note, e["url"]) if x))
        html_parts.append(
            "<table role='presentation' style='margin:0 0 22px;border-left:4px solid #d7263d;"
            "padding-left:12px'><tr><td style='font:14px/1.5 Arial,sans-serif;color:#14161a'>"
            f"<div style='color:#d7263d;font-weight:bold'>{html.escape(head)}</div>"
            f"<div style='font-size:17px;font-weight:bold'>{name}{html.escape(variant)}</div>"
            f"<div style='font-size:26px;font-weight:bold;margin:4px 0'>{html.escape(price)}</div>"
            f"<div>{html.escape(why)}</div>"
            + (f"<div style='color:#555'>{html.escape(sizes)}</div>" if sizes else "")
            + (f"<div style='color:#555'>{html.escape(stock_note)}</div>" if stock_note else "")
            + f"<div style='margin-top:8px'><a href='{url}' style='color:#d7263d'>Open in the shop →</a>"
            "</div></td></tr></table>")
    footer = "You get one email per drop. Edit items.yaml in your price-watch repository to change what's tracked."
    text = "\n\n".join(text_parts) + "\n\n" + footer
    body = ("<div style='max-width:560px;font:14px/1.5 Arial,sans-serif;color:#14161a'>"
            + "".join(html_parts)
            + f"<p style='color:#888;font-size:12px'>{html.escape(footer)}</p></div>")
    return subject, text, body


def send_email(subject, text, body):
    user, pw = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    to = os.environ.get("MAIL_TO") or user
    if not (user and pw):
        print("SMTP_USER / SMTP_PASSWORD not set: email not sent.\nSubject:", subject, file=sys.stderr)
        return
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, f"Price watch <{user}>", to
    msg.set_content(text)
    msg.add_alternative(body, subtype="html")
    with smtplib.SMTP_SSL(os.environ.get("SMTP_HOST", "smtp.gmail.com"), 465, timeout=30) as smtp:
        smtp.login(user, pw.replace(" ", ""))
        smtp.send_message(msg)
    print("Email sent to", to)


# ---------------------------------------------------------------- dashboard
def write_dashboard(hist, active_ids):
    items = []
    for iid in active_ids:
        r = hist["items"].get(iid)
        if not r:
            continue
        last = r["points"][-1] if r["points"] else None
        if r.get("errors"):  # today's check failed
            status = "error"
        elif r.get("alert", {}).get("active"):
            status = "deal"
        elif last and last.get("ok") is False:
            status = "out"
        elif not r.get("usual") and not r.get("target"):
            status = "learning"
        else:
            status = "watching"
        items.append({"id": iid, "name": r.get("name") or iid, "url": r["url"],
                      "variant": r.get("variant"), "currency": r.get("currency", ""),
                      "points": r["points"][-180:], "usual": r.get("usual"), "target": r.get("target"),
                      "drop": r.get("drop"), "sizes": r.get("sizes", []), "status": status,
                      "error": r.get("last_error")})
    data = {"checked_at": hist.get("checked_at"), "settings": hist.get("settings", DEFAULTS), "items": items}
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    page = TEMPLATE_FILE.read_text(encoding="utf-8").replace("/*__DATA__*/null", blob)
    DASHBOARD_FILE.parent.mkdir(exist_ok=True)
    DASHBOARD_FILE.write_text(page, encoding="utf-8")


# ---------------------------------------------------------------- CLI
def inspect(url):
    urls = shopify_urls(url)
    if urls:
        try:
            p = http_get(urls[1], want_json=True)
            names = option_names(p)
            print(p["title"], f"({shopify_currency(urls[0]) or 'currency unknown'})")
            print("Options:", describe_options(p))
            for v in p["variants"]:
                was = f" (was {v['compare_at_price'] / 100:.2f})" if v.get("compare_at_price") else ""
                print(f"  {'IN ' if v['available'] else 'out'}  {v['title']:<30} {v['price'] / 100:.2f}{was}"
                      f"   id={v['id']}")
            print("\nvariant: line to use, e.g.:", {n: p["variants"][0][f"option{i + 1}"] for i, n in enumerate(names)})
            return
        except Exception as e:
            print("Not readable as a Shopify product:", e)
    print(json.dumps(read_generic({"url": url}), indent=1))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-email", action="store_true", help="print the email instead of sending it")
    ap.add_argument("--inspect", metavar="URL", help="show a product's options, sizes and prices")
    ap.add_argument("--test-email", action="store_true", help="send a test email and exit")
    a = ap.parse_args()
    if a.inspect:
        inspect(a.inspect)
    elif a.test_email:
        send_email("Price watch: test email",
                   "This is a test. Your price watch can send emails.",
                   "<p>This is a test. Your price watch can send emails.</p>")
    else:
        run(send=not a.no_email)
