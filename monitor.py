#!/usr/bin/env python3
"""
MMTC-PAMP Digital Gold — automated BUY-price monitor.

Fetches the live MMTC-PAMP digital-gold BUY price (per gram) from the official
site's quote endpoint using a Chrome-TLS request (Akamai Bot Manager otherwise
returns 403), tracks history + all-time high, and emails a Gmail alert when the
price drops >= ALERT_THRESHOLD percent from the recorded high.

Designed to run on a free GitHub Actions cron (hourly), persisting state in
state.json (committed back to the repo each run). Also runnable locally.

This file is import-safe: the pure logic (parse_quote, evaluate) is exercised by
tests/test_alert_logic.py without any network access.
"""
from __future__ import annotations

import json
import os
import smtplib
import ssl
import sys
import time
import traceback
from dataclasses import dataclass, asdict
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from typing import Any, Optional

try:
    from zoneinfo import ZoneInfo  # Python 3.9+
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore

# ---------------------------------------------------------------------------
# Configuration (all overridable via environment / GitHub Secrets)
# ---------------------------------------------------------------------------
PAGE_URL = "https://www.mmtcpamp.com/digital-gold"
API_URL = "https://www.mmtcpamp.com/api/getQuote"
CURRENCY_PAIR = "XAU/INR"
TXN_TYPE = "BUY"

# Comfortable sanity bounds for gold per gram in INR (catches garbage responses)
MIN_PRICE_PER_G = 3000.0
MAX_PRICE_PER_G = 40000.0
MAX_SINGLE_STEP_PCT = 40.0  # ignore a reading that jumps >40% vs previous

ERROR_EMAIL_COOLDOWN_H = 24      # at most one error email per 24h
REARM_HYSTERESIS_FRAC = 0.5      # re-arm only after drop falls below threshold/2
MAX_HISTORY = 5000
RETRIES = 3
RETRY_BACKOFF_S = 4


def get_config() -> dict:
    threshold = float(os.environ.get("ALERT_THRESHOLD", "2.0"))
    return {
        "threshold": threshold,
        "gmail_user": os.environ.get("GMAIL_USER", ""),
        "gmail_app_password": (os.environ.get("GMAIL_APP_PASSWORD", "") or "").replace(" ", ""),
        "notify_email": os.environ.get("NOTIFY_EMAIL", "") or os.environ.get("GMAIL_USER", ""),
        "page_url": PAGE_URL,
    }


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------
@dataclass
class Reading:
    ts_ist: str
    ts_iso: str
    price_pre_g: float      # per-gram price BEFORE 3% GST (matches page headline)
    price_total_g: float    # per-gram price WITH 3% GST (what you pay to buy)
    quantity: float
    raw: dict


@dataclass
class AlertEvent:
    kind: str               # "drop" | "error" | "anomaly"
    subject: str
    html: str


# ---------------------------------------------------------------------------
# Price source — Chrome-TLS request to the official quote API
# ---------------------------------------------------------------------------
def fetch_raw_quote() -> dict:
    """Fetch the raw quote dict from MMTC-PAMP using a Chrome TLS fingerprint.
    Raises on any failure (network, non-200, blocked)."""
    from curl_cffi import requests as cffi  # imported lazily so tests don't need it

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Content-Type": "application/json",
        "Origin": "https://www.mmtcpamp.com",
        "Referer": PAGE_URL,
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }
    last_err = None
    for attempt in range(1, RETRIES + 1):
        try:
            resp = cffi.post(
                API_URL,
                headers=headers,
                json={"currencyPair": CURRENCY_PAIR, "type": TXN_TYPE},
                impersonate="chrome131",
                timeout=30,
            )
            if resp.status_code != 200:
                last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
                time.sleep(RETRY_BACKOFF_S * attempt)
                continue
            data = json.loads(resp.text)
            if not isinstance(data, dict):
                last_err = f"unexpected payload type {type(data)}"
                time.sleep(RETRY_BACKOFF_S * attempt)
                continue
            # Validate it is really the MMTC-PAMP XAU/INR BUY quote
            if data.get("currencyPair") != CURRENCY_PAIR or data.get("type") != TXN_TYPE:
                last_err = f"response not XAU/INR BUY: {data}"
                time.sleep(RETRY_BACKOFF_S * attempt)
                continue
            if "totalAmount" not in data or "preTaxAmount" not in data or "quantity" not in data:
                last_err = f"missing fields: {data}"
                time.sleep(RETRY_BACKOFF_S * attempt)
                continue
            return data
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}: {e}"
            time.sleep(RETRY_BACKOFF_S * attempt)
    raise RuntimeError(f"fetch_raw_quote failed after {RETRIES} attempts: {last_err}")


def parse_quote(raw: dict, now_ist: Optional[datetime] = None) -> Reading:
    """Normalize a raw quote into a per-gram Reading, validating units."""
    quantity = float(raw["quantity"])
    if quantity <= 0:
        raise ValueError(f"non-positive quantity: {quantity}")
    total = float(raw["totalAmount"])
    pre = float(raw["preTaxAmount"])
    # Normalize to per-gram (the API amounts scale with quantity)
    price_total_g = total / quantity
    price_pre_g = pre / quantity

    if now_ist is None:
        now_ist = now_ist_time()
    return Reading(
        ts_ist=now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
        ts_iso=now_ist.astimezone(timezone.utc).isoformat(),
        price_pre_g=round(price_pre_g, 2),
        price_total_g=round(price_total_g, 2),
        quantity=quantity,
        raw=raw,
    )


def now_ist_time() -> datetime:
    if ZoneInfo is not None:
        return datetime.now(ZoneInfo("Asia/Kolkata"))
    return datetime.utcnow() + timedelta(hours=5, minutes=30)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------
def default_state() -> dict:
    return {
        "threshold": 2.0,
        "highest_price": None,        # highest price_pre_g ever observed
        "history": [],                # list of observations
        "alert_active": False,        # True = already alerted for current decline
        "last_alert": None,           # details of last drop alert
        "last_error_email_ts": None,  # iso, throttle error emails
        "last_run_ts": None,
        "last_success_ts": None,
        "last_price_pre_g": None,
        "last_error": None,
        "anomaly_count": 0,
    }


def load_state(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            state = json.load(f)
        # merge defaults for forward-compat
        base = default_state()
        base.update(state)
        return base
    except FileNotFoundError:
        return default_state()
    except Exception as e:  # noqa: BLE001
        # Corrupt state file: start fresh but keep nothing risky
        sys.stderr.write(f"WARN: could not load state ({e}); starting fresh\n")
        return default_state()


def save_state(path: str, state: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Core evaluation (pure, unit-tested)
# ---------------------------------------------------------------------------
def evaluate(state: dict, reading: Reading, threshold: float) -> tuple[dict, list[AlertEvent]]:
    """Update state in place and return (state, events) without side effects
    other than mutating the passed state dict."""
    events: list[AlertEvent] = []
    now_iso = reading.ts_iso
    state["last_run_ts"] = now_iso
    state["threshold"] = threshold

    price = reading.price_pre_g

    # --- Anomaly / sanity guard -------------------------------------------
    if not (MIN_PRICE_PER_G <= price <= MAX_PRICE_PER_G):
        state["anomaly_count"] = state.get("anomaly_count", 0) + 1
        state["last_error"] = f"anomaly: price {price} out of bounds [{MIN_PRICE_PER_G},{MAX_PRICE_PER_G}]"
        events.append(AlertEvent(
            kind="anomaly",
            subject="[Gold Monitor] Anomalous price ignored",
            html=_anomaly_html(reading, state["anomaly_count"]),
        ))
        # Do NOT update high/alerts on a suspect reading; just log it.
        _append_history(state, reading, flagged=True)
        return state, events

    prev = state.get("last_price_pre_g")
    if prev is not None and prev > 0:
        step_pct = abs(price - prev) / prev * 100
        if step_pct > MAX_SINGLE_STEP_PCT:
            state["anomaly_count"] = state.get("anomaly_count", 0) + 1
            state["last_error"] = (
                f"anomaly: single-step change {step_pct:.1f}% exceeds {MAX_SINGLE_STEP_PCT}% "
                f"(prev {prev}, now {price})"
            )
            events.append(AlertEvent(
                kind="anomaly",
                subject="[Gold Monitor] Suspicious price jump ignored",
                html=_anomaly_html(reading, state["anomaly_count"], prev, step_pct),
            ))
            _append_history(state, reading, flagged=True)
            return state, events

    # --- Normal reading ---------------------------------------------------
    state["last_success_ts"] = now_iso
    state["last_price_pre_g"] = price
    state["last_error"] = None

    # Baseline + all-time high (never decreases)
    if state["highest_price"] is None or price > state["highest_price"]:
        state["highest_price"] = price

    highest = state["highest_price"]
    percent_drop = (highest - price) / highest * 100.0 if highest > 0 else 0.0

    rearm_drop = threshold * REARM_HYSTERESIS_FRAC  # recover this far before re-arming

    if percent_drop >= threshold:
        if not state["alert_active"]:
            # New qualifying decline -> send one alert
            state["alert_active"] = True
            detail = {
                "ts_ist": reading.ts_ist,
                "price": price,
                "highest": highest,
                "percent_drop": round(percent_drop, 2),
                "link": PAGE_URL,
            }
            state["last_alert"] = detail
            events.append(AlertEvent(
                kind="drop",
                subject=f"[Gold Alert] MMTC-PAMP digital gold DOWN {percent_drop:.2f}%",
                html=_drop_html(reading, highest, percent_drop, threshold),
            ))
        # else: already alerted for this decline -> suppress duplicates
    else:
        # Price is NOT in a qualifying drop.
        # Re-arm only after sufficient recovery (hysteresis) or a new high.
        if state["alert_active"] and percent_drop <= rearm_drop:
            state["alert_active"] = False  # system re-armed for the next decline

    _append_history(state, reading, flagged=False)
    return state, events


def _append_history(state: dict, reading: Reading, flagged: bool) -> None:
    state["history"].append({
        "ts_ist": reading.ts_ist,
        "ts_iso": reading.ts_iso,
        "price_pre_g": reading.price_pre_g,
        "price_total_g": reading.price_total_g,
        "quantity": reading.quantity,
        "flagged": flagged,
    })
    # cap history
    if len(state["history"]) > MAX_HISTORY:
        state["history"] = state["history"][-MAX_HISTORY:]


# ---------------------------------------------------------------------------
# Notification (Gmail SMTP) — only used at runtime, not in tests
# ---------------------------------------------------------------------------
def send_email(cfg: dict, to: str, subject: str, html: str) -> None:
    user = cfg["gmail_user"]
    pw = cfg["gmail_app_password"]
    if not user or not pw or not to:
        raise RuntimeError("Gmail credentials not configured (GMAIL_USER/GMAIL_APP_PASSWORD/NOTIFY_EMAIL)")
    msg = MIMEText(html, "html", "utf-8")
    msg["From"] = user
    msg["To"] = to
    msg["Subject"] = subject
    ctx = ssl.create_default_context()
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as s:
        s.starttls(context=ctx)
        s.login(user, pw)
        s.send_message(msg)


def maybe_send_error_email(cfg: dict, state: dict, error_msg: str) -> None:
    """Throttled error email (<=1 per ERROR_EMAIL_COOLDOWN_H)."""
    now = datetime.now(timezone.utc)
    last = state.get("last_error_email_ts")
    if last:
        try:
            last_dt = datetime.fromisoformat(last)
            if (now - last_dt) < timedelta(hours=ERROR_EMAIL_COOLDOWN_H):
                return
        except Exception:
            pass
    html = (
        f"<h2>MMTC-PAMP Gold Monitor — ERROR</h2>"
        f"<p>The hourly price check failed and was not silently swallowed.</p>"
        f"<pre>{error_msg}</pre>"
        f"<p>Time (IST): {now_ist_time().strftime('%Y-%m-%d %H:%M:%S')}</p>"
        f"<p>Page: <a href='{PAGE_URL}'>{PAGE_URL}</a></p>"
    )
    try:
        send_email(cfg, cfg["notify_email"], "[Gold Monitor] ERROR — price check failed", html)
        state["last_error_email_ts"] = now.isoformat()
    except Exception as e:  # noqa: BLE001
        sys.stderr.write(f"Could not send error email: {e}\n")


# ---------------------------------------------------------------------------
# HTML builders
# ---------------------------------------------------------------------------
def _drop_html(r: Reading, highest: float, pct: float, threshold: float) -> str:
    return f"""
    <div style="font-family:Segoe UI,Arial,sans-serif;max-width:560px">
      <h2 style="color:#b45309">&#9660; MMTC-PAMP Digital Gold Price Alert</h2>
      <p>The live BUY price has dropped <b>{pct:.2f}%</b> from its recorded high
         (alert threshold: {threshold:.1f}%).</p>
      <table style="border-collapse:collapse;font-size:15px">
        <tr><td style="padding:6px 12px;color:#555">Current BUY price / gram</td>
            <td style="padding:6px 12px"><b>&#8377;{r.price_pre_g:,.2f}</b> (pre-GST)</td></tr>
        <tr><td style="padding:6px 12px;color:#555">With 3% GST (you pay)</td>
            <td style="padding:6px 12px">&#8377;{r.price_total_g:,.2f} / gram</td></tr>
        <tr><td style="padding:6px 12px;color:#555">Previous high</td>
            <td style="padding:6px 12px">&#8377;{highest:,.2f} / gram</td></tr>
        <tr><td style="padding:6px 12px;color:#555">Decrease</td>
            <td style="padding:6px 12px"><b>{pct:.2f}%</b></td></tr>
        <tr><td style="padding:6px 12px;color:#555">Observed at (IST)</td>
            <td style="padding:6px 12px">{r.ts_ist}</td></tr>
      </table>
      <p style="margin-top:14px"><a href="{PAGE_URL}"
         style="background:#b45309;color:#fff;padding:9px 16px;border-radius:6px;text-decoration:none">
         View official MMTC-PAMP page</a></p>
      <p style="color:#888;font-size:12px">Tracked per gram, matching the site's "Live Buy Price".
         This alert will not repeat for the same decline; a new alert fires only after the price
         recovers and drops again by {threshold:.1f}% or more.</p>
    </div>"""


def _anomaly_html(r: Reading, count: int, prev: Optional[float] = None, step: Optional[float] = None) -> str:
    extra = ""
    if prev is not None and step is not None:
        extra = f"<p>Previous price: &#8377;{prev:,.2f} &middot; Step change: {step:.1f}%</p>"
    return f"""
    <div style="font-family:Segoe UI,Arial,sans-serif;max-width:560px">
      <h2 style="color:#b91c1c">MMTC-PAMP Gold Monitor — Anomalous reading</h2>
      <p>A price reading was rejected by the sanity guard and NOT used for alerts:</p>
      <p>Observed: &#8377;{r.price_pre_g:,.2f} / gram at {r.ts_ist}</p>
      {extra}
      <p>Anomaly count (lifetime): {count}</p>
      <p>Page: <a href="{PAGE_URL}">{PAGE_URL}</a></p>
    </div>"""


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def run(state_path: str = "state.json") -> int:
    cfg = get_config()
    state = load_state(state_path)
    try:
        raw = fetch_raw_quote()
        reading = parse_quote(raw)
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}\n{traceback.format_exc()}"
        sys.stderr.write(f"FETCH ERROR: {err}\n")
        state["last_error"] = str(e)
        maybe_send_error_email(cfg, state, str(e))
        save_state(state_path, state)
        return 1

    state, events = evaluate(state, reading, cfg["threshold"])

    # Send any alerts (drop / anomaly). Errors here are reported but not fatal.
    for ev in events:
        if ev.kind in ("drop", "anomaly") and cfg["gmail_user"]:
            try:
                send_email(cfg, cfg["notify_email"], ev.subject, ev.html)
            except Exception as e:  # noqa: BLE001
                sys.stderr.write(f"EMAIL ERROR ({ev.kind}): {e}\n")
                state["last_error"] = f"email: {e}"

    save_state(state_path, state)
    # Console summary (useful in logs / local runs)
    print(json.dumps({
        "ts_ist": reading.ts_ist,
        "price_pre_g": reading.price_pre_g,
        "price_total_g": reading.price_total_g,
        "highest": state["highest_price"],
        "alert_active": state["alert_active"],
        "events": [e.kind for e in events],
        "history_len": len(state["history"]),
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run(os.environ.get("STATE_PATH", "state.json")))
