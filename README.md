# MMTC-PAMP Digital Gold Price Monitor (₹0 / 100% Free)

A fully automated, cloud-based price monitor for **MMTC-PAMP digital gold** (`https://www.mmtcpamp.com/digital-gold`). It checks the live BUY price every hour, records history and the highest price seen, and sends a Gmail alert whenever the price drops by **2% or more** from the highest recorded price.

No computer or phone needs to stay on.

---

## Why this architecture? (₹0 cost)

| Component | Service | Cost |
|---|---|---|
| Hourly scheduler & runner | **GitHub Actions** (public repo = unlimited free minutes) | **₹0** |
| Price history & alert state | **`state.json`** committed automatically to the repo | **₹0** |
| Email notifications | **Gmail SMTP** using a free Google App Password | **₹0** |
| Price fetch | **`curl_cffi`** (Chrome TLS fingerprint to official `/api/getQuote`) | **₹0** |

> **Why not Cloudflare Workers / Google Apps Script?**  
> MMTC-PAMP uses Akamai Bot Manager, which checks the TLS fingerprint of incoming requests. Plain `curl`, Google Apps Script, Cloudflare Workers, and headless Chromium all get HTTP `403 Access Denied`. Python's `curl_cffi` (`impersonate="chrome131"`) uses a standard Chrome TLS signature and reliably receives HTTP `200` with live JSON from the official endpoint.

---

## One-time setup (about 5 minutes, no coding)

1. **Create a free GitHub account** (if you don't have one) at https://github.com.
2. **Create a new *public* repository** (e.g. `mmtc-gold-tracker`).  
   *(Public repos get unlimited free GitHub Actions minutes.)*
3. **Upload the files in this folder** to that repository:
   - `monitor.py`
   - `requirements.txt`
   - `state.json`
   - `.gitignore`
   - `.github/workflows/monitor.yml`
4. **Create a Gmail App Password** (so you never share your real Gmail password):
   - Go to https://myaccount.google.com/security → turn on **2-Step Verification**.
   - Search for **App passwords** → create one named `Gold Monitor`.
   - Copy the 16-character password.
5. **Add your 3 Secrets in GitHub** (Settings → Secrets and variables → Actions → **New repository secret**):
   - `GMAIL_USER` — your Gmail address (e.g. `you@gmail.com`)
   - `GMAIL_APP_PASSWORD` — the 16-character App Password (spaces are fine)
   - `NOTIFY_EMAIL` — the email address where you want alerts sent (can be the same Gmail)
6. **Enable Actions & run once:**
   - Open the **Actions** tab in your repo → enable workflows if prompted.
   - Click **MMTC-PAMP Gold Price Monitor** → **Run workflow**.
   - After ~30 seconds, `state.json` updates with the latest live price. From then on it runs **automatically every hour** at minute `:07`.

---

## How the 2% threshold works

```
Percentage drop = ((Highest recorded price - Current price) / Highest recorded price) × 100
```

- **Baseline:** The first valid reading becomes your starting high price.
- **High water mark:** Whenever a new higher price is observed, `highest_price` increases. It **never** resets just because an alert was sent.
- **Trigger:** An alert is emailed when `Percentage drop >= 2.0%`.
- **No duplicate spam:** Once an alert fires, `alert_active` is set to `true`. Even if the price stays down or falls further, you will **not** receive hourly repeat emails.
- **Re-arming after recovery:** The system automatically re-arms once the price recovers to within half the threshold (for 2%, that means recovering to within **1.0%** of the high) **or** sets a new all-time high. After that, a new ≥2% drop will trigger a fresh alert.
- **Anomaly protection:** Prices outside ₹3,000–₹40,000/g or jumping >40% in a single hour are flagged and ignored so bad data never causes a false alert.

---

## How to change the alert threshold later (no code edits)

1. Open your GitHub repository → **Settings** → **Secrets and variables** → **Actions**.
2. Click the **Variables** tab (not Secrets).
3. Click **New repository variable**:
   - Name: `ALERT_THRESHOLD`
   - Value: e.g. `3.0` (for 3%) or `1.5` (for 1.5%)
4. Save. The very next hourly run uses your new threshold automatically.

---

## Recovery & troubleshooting

- **If you get an `[Gold Monitor] ERROR` email:**
  - Open your repo → **Actions** tab → click the latest failed run to see the exact error message.
  - Most transient network/API blips resolve automatically on the next hourly run.
  - Error emails are throttled to at most **1 per 24 hours** so you won't be flooded.
- **If GitHub pauses scheduled workflows (after 60 days of no repo activity):**
  - Open the **Actions** tab and click **Enable workflow**.
- **If you want to manually trigger a check:**
  - **Actions** → **MMTC-PAMP Gold Price Monitor** → **Run workflow**.
- **If `state.json` ever gets corrupted:**
  - Delete `state.json` or replace it with `{}` and run the workflow once. It will cleanly rebuild a fresh baseline.
- **If Gmail stops sending:**
  - Check that your 16-character App Password in `GMAIL_APP_PASSWORD` has not been revoked in Google Account → Security → App passwords.
