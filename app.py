import os
from urllib.parse import quote

import pandas as pd
import streamlit as st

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

        view = df.copy()
        if selected_statuses and "status" in view.columns:
            view = view[view["status"].isin(selected_statuses)]
        if hide_late and "late_stage" in view.columns:
            view = view[~view["late_stage"].fillna(False)]

        if "status" in view.columns:
            view["_status_rank"] = view["status"].map(lambda s: status_order.get(s, 9))
            sort_cols = ["_status_rank"]
            sort_asc = [True]
            if "score" in view.columns:
                view["score"] = pd.to_numeric(view["score"], errors="coerce")
                sort_cols.append("score")
                sort_asc.append(False)
            if "short_pct" in view.columns:
                view["short_pct"] = pd.to_numeric(view["short_pct"], errors="coerce")
                sort_cols.append("short_pct")
                sort_asc.append(False)
            view = view.sort_values(sort_cols, ascending=sort_asc, kind="mergesort").drop(
                columns=["_status_rank"]
            )

        if "ticker" in view.columns:
            view["yahoo_url"] = view["ticker"].apply(build_yahoo_url)
        else:
            view["yahoo_url"] = None

        if "pe_ratio" in view.columns and "pe_source" in view.columns:
            view["pe_display"] = view.apply(
                lambda r: f"{r['pe_ratio']:.1f} ({r['pe_source']})"
                if pd.notna(r["pe_ratio"]) and pd.notna(r["pe_source"])
                else (f"{r['pe_ratio']:.1f}" if pd.notna(r["pe_ratio"]) else "–"),
                axis=1,
            )
        elif "pe_ratio" in view.columns:
            view["pe_display"] = view["pe_ratio"]
        elif "forward_pe" in view.columns:
            view["pe_display"] = view["forward_pe"]

        ordered_cols = [
            c
            for c in [
                "yahoo_url",
                "status",
                "score",
                "fi_change",
                "short_pct",
                "prev_short_pct",
                "delta_1w",
                "delta_4w",
                "weeks_increasing",
                "pe_display",
                "ev_ebitda",
                "market_cap_msek",
                "free_cashflow_msek",
                "net_debt_to_ebitda",
                "pct_from_52w_high",
                "below_ma50",
                "late_stage",
            ]
            if c in view.columns
        ]

        column_config = {
            "yahoo_url": st.column_config.LinkColumn(
                "Bolag",
                help="Klicka för att öppna tickern på Yahoo Finance",
                display_text=r"https://finance\.yahoo\.com/quote/([^/?]+)",
                width=220,
            ),
            "status": st.column_config.TextColumn("Status", width=230),
            "score": st.column_config.NumberColumn("Poäng", format="%d", width=75),
            "fi_change": st.column_config.TextColumn(
                "FI-ändring",
                help="NY, UPP, NER eller KVAR sedan förra körning",
                width=105,
            ),
            "short_pct": st.column_config.NumberColumn("Blankning %", format="%.2f"),
            "prev_short_pct": st.column_config.NumberColumn("Föreg. %", format="%.2f", width=95),
            "delta_1w": st.column_config.NumberColumn("Förändring 1v (pp)", format="%+.2f"),
            "delta_4w": st.column_config.NumberColumn("Förändring 4v (pp)", format="%+.2f"),
            "weeks_increasing": st.column_config.NumberColumn("Ökningar i rad", format="%d"),
            "pe_display": st.column_config.TextColumn("P/E", help="Primärt TTM, annars FWD"),
            "ev_ebitda": st.column_config.NumberColumn("EV/EBITDA", format="%.1f"),
            "market_cap_msek": st.column_config.NumberColumn("Börsvärde (MSEK)", format="%.0f"),
            "free_cashflow_msek": st.column_config.NumberColumn("FCF (MSEK)", format="%.0f"),
            "net_debt_to_ebitda": st.column_config.NumberColumn("Nettoskuld/EBITDA", format="%.2f"),
            "pct_from_52w_high": st.column_config.NumberColumn("Från 52v-högsta %", format="%.1f"),
            "below_ma50": st.column_config.CheckboxColumn("Under MA50"),
            "late_stage": st.column_config.CheckboxColumn("Sen fas", help="≤ -22% från 52v-högsta"),
        }

        st.dataframe(
            view[ordered_cols],
            use_container_width=True,
            hide_index=True,
            height=680,
            column_config=column_config,
        )

        if not view.empty and "issuer" in view.columns:
            selected_row_issuer = st.selectbox(
                "Läs fullständigt skäl för valt bolag",
