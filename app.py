# app.py
import os
import sys
import logging
from datetime import datetime, date
from typing import List, Dict, Any

import requests
import pandas as pd
import streamlit as st
from dotenv import load_dotenv

from src.reviewer import review_vendor, DATE_FMT
from src.payday_backend import get_token, list_vendors, fetch_vendor_statement

# ---------------- config / logging ----------------
load_dotenv()

BASE_URL = os.getenv("BASE_URL", "https://api.payday.is").rstrip("/")
API_VERSION = os.getenv("API_VERSION", "alpha")
CLIENT_ID = (os.getenv("PAYDAY_CLIENT_ID") or "").strip()
CLIENT_SECRET = (os.getenv("PAYDAY_CLIENT_SECRET") or "").strip()

DEBUG = "--debug" in sys.argv
logging.basicConfig(
    level=logging.DEBUG if DEBUG else logging.INFO,
    format="%(levelname)s: %(message)s"
)
# remove --debug so parsing stays simple
if DEBUG:
    sys.argv.remove("--debug")

def require_creds():
    if not CLIENT_ID or not CLIENT_SECRET:
        print("Missing PAYDAY_CLIENT_ID or PAYDAY_CLIENT_SECRET in .env")
        sys.exit(1)

# ---------------- auth (cached) ----------------
_TOKEN_CACHE: Dict[str, Any] = {"access_token": None, "exp": None}

def get_token(force: bool = False) -> str:
    """
    Returns an access token. In-memory cache per process.
    Force=True skips cache.
    """
    if not force and _TOKEN_CACHE.get("access_token"):
        return _TOKEN_CACHE["access_token"]

    require_creds()
    url = f"{BASE_URL}/auth/token"
    headers = {
        "Content-Type": "application/json",
        "Api-Version": API_VERSION,
        "Accept": "application/json",
    }
    payload = {"clientId": CLIENT_ID, "clientSecret": CLIENT_SECRET}
    logging.debug(f"POST {url}")
    r = requests.post(url, headers=headers, json=payload, timeout=30)
    if r.status_code >= 400:
        print(f"Auth error {r.status_code}: {r.text}")
        r.raise_for_status()
    data = r.json()
    token = data.get("accessToken")
    if not token:
        raise RuntimeError(f"No accessToken in auth response: {data}")
    _TOKEN_CACHE["access_token"] = token
    return token

def _headers(token: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Api-Version": API_VERSION,
        "Accept": "application/json",
    }

# -------------- HTTP helper with retry --------------
def _get_with_retry(url: str, token: str, params: Dict[str, Any] | None = None) -> requests.Response:
    """GET once; if 401, refresh token once and retry."""
    logging.debug(f"GET {url} params={params}")
    r = requests.get(url, headers=_headers(token), params=params or {}, timeout=30)
    if r.status_code == 401:
        logging.info("401 received. Refreshing token and retrying once…")
        new_token = get_token(force=True)
        r = requests.get(url, headers=_headers(new_token), params=params or {}, timeout=30)
        # update cache if succeeded
        if r.status_code < 400:
            _TOKEN_CACHE["access_token"] = new_token
    return r

# ---------------- CLI ops ----------------
def list_vendors() -> List[Dict[str, Any]]:
    token = get_token()
    url = f"{BASE_URL}/accounting/creditors"
    r = _get_with_retry(url, token, params={"balance": "false"})
    if r.status_code >= 400:
        print(f"Error {r.status_code}: {r.text}")
        r.raise_for_status()
    return r.json()

def list_vendor_balances(asof: str) -> List[Dict[str, Any]]:
    # sanity check date
    try:
        datetime.strptime(asof, "%Y-%m-%d")
    except ValueError:
        print("Invalid date. Use YYYY-MM-DD.")
        sys.exit(1)

    token = get_token()
    url = f"{BASE_URL}/accounting/creditors"
    r = _get_with_retry(url, token, params={"balance": "true", "date": asof})
    if r.status_code >= 400:
        print(f"Error {r.status_code}: {r.text}")
        r.raise_for_status()
    return r.json()

def fetch_vendor_statement(vendor_id: str, date_from: str, date_to: str, perpage: int = 100) -> List[Dict[str, Any]]:
    token = get_token()
    url = f"{BASE_URL}/accounting/creditors/{vendor_id}/accountStatement"

    # validate dates
    for d in (date_from, date_to):
        try:
            datetime.strptime(d, "%Y-%m-%d")
        except ValueError:
            print("Invalid date. Use YYYY-MM-DD.")
            sys.exit(1)

    all_lines: List[Dict[str, Any]] = []
    page = 1
    while True:
        params = {
            "dateFrom": date_from,
            "dateTo": date_to,
            "perpage": perpage,
            "page": page,
        }
        r = _get_with_retry(url, token, params=params)
        if r.status_code >= 400:
            print(f"Error {r.status_code}: {r.text}")
            r.raise_for_status()
        
        data = r.json()
        logging.info(f"Raw API response for {vendor_id} (page {page}): {data}")
        
        lines = data.get("lines", []) if isinstance(data, dict) else data

        if not lines:
            break
        all_lines.extend(lines)
        if len(lines) < perpage:
            break
        page += 1
    return all_lines

# --- Streamlit app logic ---
# --- MODIFIED: Removed caching decorator to force data to refresh on every run ---
def run_full_review(report_date_iso: str):
    logging.info("Starting a new full review.")
    vendors = list_vendors()
    logging.info(f"Found {len(vendors)} vendors.")
    
    total = len(vendors)
    progress = st.progress(0.0, text=f"Reviewing vendors… 0/{total}")

    rows = []
    details = {}
    errors = []

    for i, v in enumerate(vendors, start=1):
        vid = v["id"]
        name = v.get("name", vid)
        logging.info(f"Reviewing vendor {name}...")

        try:
            lines = fetch_vendor_statement(vid, "2020-01-01", report_date_iso)
            logging.info(f"Fetched {len(lines)} transactions for {name}.")
        except Exception as e:
            errors.append((name, str(e)))
            progress.progress(i/total, text=f"Reviewing vendors… {i}/{total}")
            continue

        try:
            review = review_vendor(lines, report_date_iso)
            logging.info(f"Review for {name}: Balance={review['balance']}, Red Flags={len(review['red'])}, Orange Flags={len(review['orange'])}.")
        except Exception as e:
            errors.append((name, f"review error: {e}"))
            progress.progress(i/total, text=f"Reviewing vendors… {i}/{total}")
            continue

        details[vid] = review
        rows.append({
            "Vendor": name,
            "Balance (ISK)": review["balance"],
            "🔴 Red Flags": "; ".join(review["red"]),
            "🟠 Orange Flags": "; ".join(review["orange"]),
            "id": vid,
        })
        progress.progress(i/total, text=f"Reviewing vendors… {i}/{total}")

    progress.empty()
    df = pd.DataFrame(rows).sort_values("Vendor")
    logging.info("Final DataFrame to be displayed:")
    logging.info(df)
    return df, details, errors

def fmt_isk(val) -> str:
    try:
        v = float(val)
        return f"{int(round(v)):,} ISK".replace(",", ".")
    except Exception:
        return str(val)

st.set_page_config(page_title="Vendor Reviewer", layout="wide")

# ---------- Sidebar: Controls ----------
st.sidebar.header("Controls")
report_date = st.sidebar.date_input("Report date", value=date.today())
search = st.sidebar.text_input("Search vendor name", value="")
show_only_flagged = st.sidebar.checkbox("Show only flagged", value=False)
run_review = st.sidebar.button("Run review")

# ---------- Header ----------
st.title("Vendor Reviewer")
st.caption(f"Report date: {report_date.isoformat()}")


# --- Main Logic: run review when button is clicked or on initial load ---
# With no caching decorator, this will re-run on every page load
df_vendors, details, errors = run_full_review(report_date.isoformat())
# --- END MODIFIED ---


# counts for the metric cards
red_count = int((df_vendors["🔴 Red Flags"] != "").sum()) if not df_vendors.empty else 0
orange_count = int((df_vendors["🟠 Orange Flags"] != "").sum()) if not df_vendors.empty else 0


# ----------- Summary cards -----------
col1, col2, col3, col4 = st.columns(4)
with col1:
    st.metric("Vendors reviewed", len(df_vendors))
with col2:
    st.metric("Red flagged", red_count)
with col3:
    st.metric("Orange flagged", orange_count)
with col4:
    st.metric("Last sync", datetime.now().strftime("%H:%M:%S"))

# Show errors (if any)
if errors:
    with st.expander(f"Errors while reviewing ({len(errors)})", expanded=False):
        for name, msg in errors:
            st.write(f"- **{name}**: {msg[:300]}")


# Vendor table
st.dataframe(df_vendors, use_container_width=True)

st.divider()

# --- Main body: table (left) + detail (right) ---
left, right = st.columns([3, 4])

with left:
    st.subheader("Vendors")

    df_show = df_vendors.copy()
    df_show["Balance (ISK)"] = df_show["Balance (ISK)"].map(fmt_isk)

    st.dataframe(
        df_show[["Vendor", "Balance (ISK)", "🔴 Red Flags", "🟠 Orange Flags"]],
        use_container_width=True,
        hide_index=True,
    )

    selected_vendor = st.selectbox(
        "Select vendor",
        options=df_vendors["Vendor"].tolist(),
        index=0 if len(df_vendors) else None,
    )
    selected_row = df_vendors[df_vendors["Vendor"] == selected_vendor].iloc[0] if len(df_vendors) else None


with right:
    st.subheader("Vendor detail")
    if selected_row is not None:
        vid = selected_row["id"]
        st.write(f"**{selected_vendor}**")
        st.write(f"Balance (ISK): {selected_row['Balance (ISK)']:,}")
        st.write(f"Red: {selected_row['🔴 Red Flags'] or '—'}")
        st.write(f"Orange: {selected_row['🟠 Orange Flags'] or '—'}")

        t1, t2, t3 = st.tabs(["AI review", "Transactions", "Open items"])

        with t1:
            st.markdown("**AI summary**")
            ai_text = "This vendor shows repeated 18,004 ISK payments within 2 days, likely duplicates. Monthly pattern breaks after April."
            st.write(ai_text)

            st.markdown("**Your feedback**")
            fb_col1, fb_col2 = st.columns([1, 3])
            with fb_col1:
                confirm = st.button("✅ Confirm issue")
                dismiss = st.button("❌ Dismiss issue")
            with fb_col2:
                note = st.text_input("Optional note")

            if confirm:
                st.success("Flag confirmed and saved")
            if dismiss:
                st.warning("Flag dismissed and saved")

        with t2:
            st.markdown("**Transactions (period)**")

            rev = details.get(vid, {})
            timeline = rev.get("timeline", [])

            if timeline:
                df_tx = pd.DataFrame([
                    {
                        "date": tx["date"].strftime(DATE_FMT) if hasattr(tx["date"], "strftime") else tx["date"],
                        "description": tx.get("desc", ""),
                        "amount": tx.get("amount", 0.0),
                    }
                    for tx in timeline
                ])
                df_tx_show = df_tx.copy()
                df_tx_show["amount"] = df_tx_show["amount"].map(fmt_isk)

                st.dataframe(df_tx_show, use_container_width=True, hide_index=True)
            else:
                st.info("No transactions available for this vendor.")

        with t3:
            st.markdown("**Open items**")
            df_open = pd.DataFrame([
                {"invoice_no": "INV-1029", "date": "2025-05-30", "amount": 36008.0, "status": "Open"},
            ])
            st.dataframe(df_open, use_container_width=True, hide_index=True)

# ---------- Footer ----------
st.divider()
colA, colB = st.columns([1, 5])
with colA:
    st.download_button("Export table (CSV)", data=df_vendors.to_csv(index=False), file_name="vendors_review.csv")
with colB:
    st.caption("Powered by Payday API + OpenAI. This MVP is for internal review only.")
