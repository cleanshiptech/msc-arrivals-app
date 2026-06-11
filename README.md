# MSC Hub Arrivals

A Streamlit dashboard of MSC vessels arriving at **Singapore (SGSIN)** and
**Busan (KRPUS)**, pulled from MSC's proforma `SearchSailingRoutes` schedule.

🔗 **Live app:** deploy on [Streamlit Community Cloud](https://share.streamlit.io)
pointing at `msc_arrivals_app.py`.

## How the data flows

The app never scrapes on page load. Instead:

1. A scheduled **GitHub Action** (`.github/workflows/refresh-data.yml`) runs the
   scraper (`hub_arrivals.py`) once a day.
2. It commits the resulting `hub_arrivals.csv` to a separate **`data` branch**
   (under `data/hub_arrivals.csv`).
3. The app reads that CSV via its raw GitHub URL, caches it for an hour, and
   exposes a **↻ Refresh latest** button that clears the cache.

This keeps the deploy fast and survives Streamlit Cloud's ephemeral filesystem —
the data lives in git, not on the running container.

```
main branch (code)              data branch (CI output)
├─ msc_arrivals_app.py          └─ data/
├─ hub_arrivals.py                 └─ hub_arrivals.csv   ← written daily by CI
├─ candidate_ports.csv
├─ requirements.txt
└─ .github/workflows/refresh-data.yml
```

## Deploy to Streamlit Community Cloud

1. Go to [share.streamlit.io](https://share.streamlit.io) → **New app**.
2. Repo `cleanshiptech/msc-arrivals-app`, branch `main`, main file
   `msc_arrivals_app.py`.
3. Deploy. The app loads the latest published CSV from the `data` branch.

If you fork or rename the repo, set the data URL in **App settings → Secrets**:

```toml
DATA_URL = "https://raw.githubusercontent.com/<owner>/<repo>/data/data/hub_arrivals.csv"
```

## Refreshing the data

- **Automatic:** the Action runs daily (~02:00 SGT).
- **Manual:** GitHub → **Actions** → *refresh-arrivals* → **Run workflow**.

> **Akamai note:** msc.com sits behind Akamai bot protection. The scraper
> auto-primes a session by visiting the schedule page first, which usually works
> from GitHub's runners. If a run starts getting blocked, capture a browser
> `Cookie` header from a logged-in msc.com session and add it as a repo secret
> named `MSC_COOKIE` — the workflow passes it to the scraper automatically.

## Run locally

```bash
pip install -r requirements.txt

# (optional) generate a fresh CSV — then use "Upload CSV" in the sidebar
python hub_arrivals.py --origins-file candidate_ports.csv --months 3

streamlit run msc_arrivals_app.py
```

The sidebar offers three sources: **Published data** (the `data` branch CSV),
**Upload CSV**, and **Fetch live** (best run locally, where browser cookies are
available).
