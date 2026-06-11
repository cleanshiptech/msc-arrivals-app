#!/usr/bin/env python3
"""
MSC Hub Arrivals — Streamlit overview of vessels arriving at Singapore & Busan.

Primary data source is the CSV published to this repo's `data` branch by a daily
GitHub Action (see .github/workflows/refresh-data.yml). The app reads it via the
raw GitHub URL, caches it for an hour, and offers a ↻ Refresh button.

You can also upload a local hub_arrivals.csv, or — if hub_arrivals.py is importable
and the MSC API is reachable — fetch fresh data live from the sidebar.

Run locally:
    pip install -r requirements.txt
    streamlit run msc_arrivals_app.py
"""

import os
from datetime import date, datetime, timedelta

import pandas as pd
import streamlit as st

try:
    import altair as alt
    HAVE_ALT = True
except Exception:
    HAVE_ALT = False

# Optional live-fetch backend (the CLI module we already built)
try:
    import hub_arrivals as ha
    HAVE_FETCH = True
except Exception:
    HAVE_FETCH = False

HUB_NAMES = {"SGSIN": "Singapore", "KRPUS": "Busan"}

# CSV published by CI to the `data` branch; overridable via .streamlit/secrets.toml
# (DATA_URL = "...") for forks/renames without editing code.
PUBLISHED_CSV_URL = ("https://raw.githubusercontent.com/cleanshiptech/"
                     "msc-arrivals-app/data/data/hub_arrivals.csv")

DISPLAY_COLS = ["Arrival", "HubName", "VesselName", "VesselImoCode", "VesselFlag",
                "VesselBuiltYear", "DepartureVoyageNo", "Service", "OriginPort", "Track"]

st.set_page_config(page_title="MSC Hub Arrivals", page_icon="🚢", layout="wide")


# ----------------------------- data helpers -----------------------------

def published_url() -> str:
    try:
        return st.secrets.get("DATA_URL", PUBLISHED_CSV_URL)
    except Exception:
        return PUBLISHED_CSV_URL


def prepare(df: pd.DataFrame) -> pd.DataFrame:
    """Normalise a raw arrivals frame for display/filtering."""
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.copy()
    # tolerate either an already-parsed _dt or the raw HubArrival string
    df["Arrival"] = pd.to_datetime(df.get("HubArrival"), errors="coerce")
    df = df.dropna(subset=["Arrival"])
    df["ArrivalDate"] = df["Arrival"].dt.date
    df["HubName"] = df["Hub"].map(HUB_NAMES).fillna(df["Hub"])
    df["Track"] = df["VesselImoCode"].apply(
        lambda x: f"https://www.marinetraffic.com/en/ais/details/ships/imo:{x}"
        if pd.notna(x) and str(x).strip() else None
    )
    for c in DISPLAY_COLS:
        if c not in df.columns:
            df[c] = None
    return df.sort_values("Arrival").reset_index(drop=True)


@st.cache_data(show_spinner="Loading published arrivals…", ttl=3600)
def load_published(url: str) -> pd.DataFrame:
    """Read the CI-published CSV from the `data` branch (cached hourly)."""
    df = pd.read_csv(url, dtype=str)
    return prepare(df)


@st.cache_data(show_spinner=False)
def load_csv(path: str, mtime: float) -> pd.DataFrame:
    """mtime is part of the cache key so editing the file busts the cache."""
    df = pd.read_csv(path, dtype=str)
    return prepare(df)


def fetch_live(origins, dests, from_date, window_days, cookie, browser, prog=None):
    session = ha.make_session(cookie_str=cookie or "", browser=browser)
    ports = ha.get_ports(session)
    today = date.today()
    horizon = today + timedelta(days=window_days)
    pairs = [(o, h) for h in dests for o in origins
             if o != h and o in ports and h in ports]
    seen = {}
    for i, (o, h) in enumerate(pairs):
        payload = ha.search_routes(session, ports[o]["id"], ports[h]["id"], from_date)
        if isinstance(payload, dict) and "error" not in payload:
            for r in ha.extract_arrivals(payload, h, o):
                if today <= r["_dt"].date() <= horizon:
                    imo = r.get("VesselImoCode") or ""
                    voy = r.get("DepartureVoyageNo") or ""
                    key = (h, imo, voy) if (imo or voy) else (h, r.get("VesselName"), r.get("HubArrival"))
                    seen.setdefault(key, r)
        if prog is not None:
            prog.progress((i + 1) / len(pairs), text=f"{o} → {h}  ({i+1}/{len(pairs)})")
    rows = [{k: v for k, v in r.items() if k != "_dt"} for r in seen.values()]
    return prepare(pd.DataFrame(rows))


def default_origins():
    """Prefer the discovered candidate_ports.csv, else the curated default."""
    if os.path.exists("candidate_ports.csv"):
        try:
            d = pd.read_csv("candidate_ports.csv", dtype=str)
            codes = [c.strip().upper() for c in d["LocationCode"].dropna()]
            if codes:
                return codes
        except Exception:
            pass
    return getattr(ha, "ORIGIN_DEFAULT", ["CNSHA", "CNNGB", "NLRTM"]) if HAVE_FETCH else []


# ----------------------------- sidebar -----------------------------

st.sidebar.title("🚢 MSC Hub Arrivals")
st.sidebar.caption("Singapore & Busan — proforma schedule overview")

sources = ["Published data", "Upload CSV"]
if HAVE_FETCH:
    sources.append("Fetch live")
source = st.sidebar.radio("Data source", sources)

if "df" not in st.session_state:
    st.session_state.df = pd.DataFrame()
    st.session_state.meta = ""

if source == "Published data":
    st.sidebar.caption("Auto-updated daily by GitHub Actions.")
    if st.sidebar.button("↻ Refresh latest", use_container_width=True):
        load_published.clear()
        st.rerun()
    try:
        st.session_state.df = load_published(published_url())
        st.session_state.meta = "Published data · auto-updated daily by GitHub Actions"
    except Exception:
        st.session_state.df = pd.DataFrame()
        st.sidebar.warning(
            "No published data yet. The daily job may not have run — trigger "
            "**Run workflow** on the *refresh-arrivals* Action, or upload a CSV.")

elif source == "Upload CSV":
    up = st.sidebar.file_uploader("Upload hub_arrivals.csv", type="csv")
    if up is not None:
        st.session_state.df = prepare(pd.read_csv(up, dtype=str))
        st.session_state.meta = f"Uploaded {up.name}"

else:  # Fetch live
    st.sidebar.markdown("**Live fetch settings**")
    st.sidebar.caption("Note: MSC sits behind Akamai — live fetch may be blocked "
                       "from cloud hosts. Works best run locally.")
    dests = st.sidebar.multiselect("Hubs", list(HUB_NAMES), default=list(HUB_NAMES),
                                   format_func=lambda c: f"{HUB_NAMES[c]} ({c})")
    months = st.sidebar.slider("Window (months)", 1, 4, 3)
    origins_text = st.sidebar.text_area(
        "Origin port codes (space/newline separated)",
        " ".join(default_origins()), height=120)
    auth = st.sidebar.selectbox("Akamai auth", ["auto-prime", "browser cookies", "paste cookie"])
    browser = cookie = None
    if auth == "browser cookies":
        browser = st.sidebar.selectbox("Browser", ["firefox", "chrome", "edge", "brave"])
    elif auth == "paste cookie":
        cookie = st.sidebar.text_area("Cookie header", height=80)
    if st.sidebar.button("Fetch now", type="primary", use_container_width=True):
        origins = [c.strip().upper() for c in origins_text.replace("\n", " ").split() if c.strip()]
        prog = st.sidebar.progress(0.0, text="starting…")
        try:
            st.session_state.df = fetch_live(origins, dests, date.today().isoformat(),
                                             months * 30, cookie, browser, prog)
            st.session_state.meta = (f"Live fetch · {len(origins)} origins · "
                                     f"{datetime.now():%Y-%m-%d %H:%M}")
        except Exception as e:
            st.sidebar.error(f"Fetch failed: {e}")
        finally:
            prog.empty()

df = st.session_state.df


# ----------------------------- main -----------------------------

st.title("MSC vessel arrivals — Singapore & Busan")
if st.session_state.meta:
    st.caption(st.session_state.meta)

if df.empty:
    st.info("No data loaded yet. The **Published data** source pulls the latest CSV "
            "committed by the daily GitHub Action; you can also **Upload CSV** or "
            "**Fetch live** from the sidebar.")
    st.stop()

# ---- filters ----
fc = st.container()
with fc:
    c1, c2, c3, c4 = st.columns([1.1, 1.4, 1.6, 1.2])
    hubs_sel = c1.multiselect("Hub", sorted(df["HubName"].unique()),
                              default=sorted(df["HubName"].unique()))
    dmin, dmax = df["ArrivalDate"].min(), df["ArrivalDate"].max()
    drange = c2.date_input("Arrival window", (dmin, dmax), min_value=dmin, max_value=dmax)
    svc_opts = sorted(s for s in df["Service"].dropna().unique())
    svc_sel = c3.multiselect("Service (blank = all)", svc_opts, default=[])
    query = c4.text_input("Search vessel / IMO / voyage", "")

f = df[df["HubName"].isin(hubs_sel)]
if isinstance(drange, (list, tuple)) and len(drange) == 2:
    lo, hi = drange
    f = f[(f["ArrivalDate"] >= lo) & (f["ArrivalDate"] <= hi)]
if svc_sel:
    f = f[f["Service"].isin(svc_sel)]
if query.strip():
    q = query.strip().lower()
    f = f[f[["VesselName", "VesselImoCode", "DepartureVoyageNo"]]
          .apply(lambda r: q in " ".join(str(x).lower() for x in r), axis=1)]

# ---- metrics ----
m1, m2, m3, m4, m5 = st.columns(5)
m1.metric("Arrivals", len(f))
m2.metric("Distinct vessels", f["VesselImoCode"].fillna(f["VesselName"]).nunique())
m3.metric("Services", f["Service"].nunique())
next7 = f[(f["ArrivalDate"] >= date.today()) & (f["ArrivalDate"] <= date.today() + timedelta(days=7))]
m4.metric("Next 7 days", len(next7))
m5.metric("Furthest arrival", str(f["ArrivalDate"].max()) if len(f) else "—")

# ---- timeline ----
st.subheader("Arrivals over time")
daily = f.groupby(["ArrivalDate", "HubName"]).size().reset_index(name="Arrivals")
if HAVE_ALT and not daily.empty:
    chart = (alt.Chart(daily).mark_bar().encode(
        x=alt.X("ArrivalDate:T", title="Arrival date"),
        y=alt.Y("Arrivals:Q", stack="zero", title="Arrivals"),
        color=alt.Color("HubName:N", title="Hub"),
        tooltip=["ArrivalDate:T", "HubName:N", "Arrivals:Q"])
        .properties(height=300))
    st.altair_chart(chart, use_container_width=True)
elif not daily.empty:
    st.bar_chart(daily.pivot_table(index="ArrivalDate", columns="HubName",
                                   values="Arrivals", fill_value=0))

# ---- per-hub quick look: next arrivals ----
st.subheader("Upcoming arrivals by hub")
cols = st.columns(max(1, len(hubs_sel)))
for col, hub in zip(cols, sorted(hubs_sel)):
    sub = f[f["HubName"] == hub].head(8)
    with col:
        st.markdown(f"**{hub}** — next {len(sub)}")
        for _, r in sub.iterrows():
            st.write(f"{r['Arrival']:%a %d %b %H:%M} · **{r['VesselName']}** "
                     f"· {r['Service']}")

# ---- full table ----
st.subheader(f"All matching arrivals ({len(f)})")
st.dataframe(
    f[DISPLAY_COLS],
    hide_index=True, use_container_width=True, height=460,
    column_config={
        "Arrival": st.column_config.DatetimeColumn("Arrival", format="YYYY-MM-DD HH:mm"),
        "HubName": st.column_config.TextColumn("Hub"),
        "VesselName": st.column_config.TextColumn("Vessel", width="medium"),
        "VesselImoCode": st.column_config.TextColumn("IMO"),
        "VesselFlag": st.column_config.TextColumn("Flag"),
        "VesselBuiltYear": st.column_config.TextColumn("Built"),
        "DepartureVoyageNo": st.column_config.TextColumn("Voyage"),
        "Service": st.column_config.TextColumn("Service", width="medium"),
        "OriginPort": st.column_config.TextColumn("From"),
        "Track": st.column_config.LinkColumn("Track", display_text="MarineTraffic"),
    },
)

st.download_button("Download filtered CSV",
                   f[DISPLAY_COLS[:-1]].to_csv(index=False).encode("utf-8"),
                   file_name="msc_hub_arrivals_filtered.csv", mime="text/csv")

with st.expander("Arrivals by service"):
    by_svc = (f.groupby(["Service", "HubName"]).size()
              .reset_index(name="Arrivals").sort_values("Arrivals", ascending=False))
    st.dataframe(by_svc, hide_index=True, use_container_width=True)
