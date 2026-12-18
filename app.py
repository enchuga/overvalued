import os
from urllib.parse import quote

import altair as alt
import pandas as pd
import streamlit as st
import yfinance as yf

RANKING_FILE = "ranking.csv"
HISTORY_FILE = "history.csv"
REPORT_FILE = "report.md"
CHANGES_FILE = "changes.csv"

st.set_page_config(
    page_title="Blankningsagent – Sverige (FI)",
    page_icon="📉",
    layout="wide",
)

st.title("📉 Blankningsagent – Sverige (FI)")
st.caption("Övervakning av aggregerade blankningspositioner från Finansinspektionen")


@st.cache_data(ttl=60)
def load_csv(path: str) -> pd.DataFrame:
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return pd.DataFrame()
    try:
        return pd.read_csv(path)
    except Exception:
        return pd.DataFrame()


def load_report(path: str) -> str:
    if not os.path.exists(path):
        return "Ingen rapport hittades ännu."
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def build_yahoo_url(ticker) -> str | None:
    if pd.isna(ticker):
        return None
    sym = str(ticker).strip()
    if not sym:
        return None
    return f"https://finance.yahoo.com/quote/{quote(sym)}"


@st.cache_data(ttl=3600)
def load_1y_price_history(ticker: str) -> pd.DataFrame:
    sym = str(ticker).strip()
    if not sym:
        return pd.DataFrame()
    try:
        hist = yf.Ticker(sym).history(period="1y", timeout=15)
        if hist is None or hist.empty or "Close" not in hist.columns:
            return pd.DataFrame()
        closes = hist["Close"].dropna()
        if closes.empty:
            return pd.DataFrame()
        out = pd.DataFrame({"Kurs": closes})
        if len(out) >= 50:
            out["MA50"] = out["Kurs"].rolling(50).mean()
        out.index = pd.to_datetime(out.index).tz_localize(None)
        return out
    except Exception:
        return pd.DataFrame()


def build_1y_chart(price_hist: pd.DataFrame, height: int = 520) -> alt.Chart:
    plot_df = price_hist.reset_index().rename(columns={price_hist.index.name or "index": "Datum"})
    value_cols = [c for c in ["Kurs", "MA50"] if c in plot_df.columns]
    melted = plot_df.melt(
        id_vars="Datum",
        value_vars=value_cols,
        var_name="Serie",
        value_name="Värde",
    ).dropna(subset=["Värde"])

    vals = melted["Värde"]
    min_v = float(vals.min())
    max_v = float(vals.max())
    pad = max((max_v - min_v) * 0.06, 0.5)

    return (
        alt.Chart(melted)
        .mark_line()
        .encode(
            x=alt.X("Datum:T", title="Datum"),
            y=alt.Y(
                "Värde:Q",
                title="Kurs",
                scale=alt.Scale(domain=[min_v - pad, max_v + pad], zero=False),
            ),
            color=alt.Color("Serie:N", title="Serie"),
            tooltip=[
                alt.Tooltip("Datum:T", title="Datum"),
                alt.Tooltip("Serie:N", title="Serie"),
                alt.Tooltip("Värde:Q", title="Kurs", format=".2f"),
            ],
        )
        .properties(height=height)
        .interactive()
    )


ranking_df = load_csv(RANKING_FILE)
history_df = load_csv(HISTORY_FILE)
changes_df = load_csv(CHANGES_FILE)

tab1, tab2, tab3, tab4, tab5 = st.tabs(
    [
        "Rankade kandidater",
        "Veckans AI-rapport",
        "Största förändringar",
        "Bolagsgraf över tid",
        "Rådata",
    ]
)

with tab1:
    st.subheader("Rankade kandidater denna vecka")

    if ranking_df.empty:
        st.info("Inga kandidater i ranking.csv ännu.")
    else:
        df = ranking_df.copy()
        if "late_stage" not in df.columns and "pct_from_52w_high" in df.columns:
            df["late_stage"] = pd.to_numeric(df["pct_from_52w_high"], errors="coerce") <= -22.0

        col1, col2, col3, col4 = st.columns(4)
        col1.metric("Antal kandidater", len(df))
        max_short = pd.to_numeric(df.get("short_pct"), errors="coerce").max()
        col2.metric("Högsta blankning", f"{max_short:.2f} %" if pd.notna(max_short) else "–")
        max_score = pd.to_numeric(df.get("score"), errors="coerce").max()
        col3.metric("Högsta poäng", int(max_score) if pd.notna(max_score) else "–")
        late_count = int(df["late_stage"].fillna(False).sum()) if "late_stage" in df.columns else 0
        col4.metric("Sen fas (≤ -22%)", late_count)

        status_order = {
            "🟢 Stark kandidat": 0,
            "🟡 Bevaka – invänta trendbrott": 1,
            "🟠 Sen fas – nedsida delvis prisad": 2,
        }

        filter_col1, filter_col2 = st.columns([3, 1])
        available_statuses = (
            sorted(
                df["status"].dropna().unique().tolist(),
                key=lambda s: (status_order.get(s, 9), s),
            )
            if "status" in df.columns
            else []
        )
        default_statuses = [
            s
            for s in ["🟢 Stark kandidat", "🟡 Bevaka – invänta trendbrott"]
            if s in available_statuses
        ]
        selected_statuses = filter_col1.multiselect(
            "Filtrera på status (lämna tomt för alla)",
            options=available_statuses,
            default=default_statuses,
        )
        hide_late = filter_col2.checkbox("Dölj sen-fas-kandidater", value=False)

        with st.expander("ℹ️ Förklaring av statusar, poäng och kolumner", expanded=False):
            st.markdown(
                """
### Statusar & filterregler
* **🟢 Stark kandidat:** Poäng **≥ 4**, kursen ligger **under MA50** och bolaget är **inte** i sen fas.
* **🟡 Bevaka – invänta trendbrott:** Klarar tröskeln (**≥ 3 poäng**), men saknar kombinationen av ≥ 4 poäng och kurs under MA50.
* **🟠 Sen fas – nedsida delvis prisad:** Ligger **≤ -22 %** från 52-veckorshögsta (överstyr grön status och ger **-1 poäng**).
* **Utsållade i skannern:** Börsvärde `< 500 MSEK`, `< -35 %` från 52-veckorshögsta eller `< 3 poäng`.

### Poäng i korthet
* **Blankning:** ≥ 5 % (+2), 1,5–4,99 % (+1)
* **Momentum:** +0,25 pp/1v (+
