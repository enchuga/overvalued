import os
import pandas as pd
import streamlit as st

st.set_page_config(
    page_title="Blankningsagent – Sverige (FI)",
    page_icon="📉",
    layout="wide",
)

HISTORY_FILE = "history.csv"
RANKING_FILE = "ranking.csv"
REPORT_FILE = "report.md"


def load_csv_safe(path: str) -> pd.DataFrame:
    """Läser en CSV-fil säkert och returnerar en tom DataFrame om filen saknas eller är tom."""
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return pd.DataFrame()
    try:
        return pd.read_csv(path)
    except pd.errors.EmptyDataError:
        return pd.DataFrame()


def compute_changes(hist_df: pd.DataFrame) -> pd.DataFrame:
    """Beräknar senaste blankningsnivå samt förändring över 1 och 4 veckor från historiken."""
    if hist_df.empty or not {"run_date", "issuer", "short_pct"}.issubset(hist_df.columns):
        return pd.DataFrame()

    df = hist_df.copy()
    df["short_pct"] = pd.to_numeric(df["short_pct"], errors="coerce")
    df = df.dropna(subset=["issuer", "short_pct"]).sort_values(["issuer", "run_date"])

    rows = []
    for issuer, grp in df.groupby("issuer"):
        vals = grp["short_pct"].tolist()
        curr = vals[-1]
        delta_1w = round(curr - vals[-2], 2) if len(vals) >= 2 else 0.0
        delta_4w = round(curr - vals[-5], 2) if len(vals) >= 5 else round(curr - vals[0], 2)
        rows.append({
            "issuer": issuer,
            "latest_date": grp["run_date"].iloc[-1],
            "short_pct": round(curr, 2),
            "delta_1w": delta_1w,
            "delta_4w": delta_4w,
        })

    return pd.DataFrame(rows)


rank_df = load_csv_safe(RANKING_FILE)
hist_df = load_csv_safe(HISTORY_FILE)

st.title("📉 Blankningsagent – Sverige (FI)")
st.caption("Övervakning av aggregerade blankningspositioner från Finansinspektionen")

tab_ranking, tab_report, tab_changes, tab_chart = st.tabs([
    "Rankade kandidater",
    "Veckans AI-rapport",
    "Största förändringar",
    "Bolagsgraf över tid",
])

with tab_ranking:
    st.subheader("Rankade kandidater denna vecka")
    if rank_df.empty:
        st.info(
            "Inga kandidater passerade filtret vid senaste körningen (`ranking.csv` är tom). "
            "Kolla gärna **Veckans AI-rapport**, **Största förändringar** eller **Bolagsgraf över tid**."
        )
    else:
        c1, c2, c3 = st.columns(3)
        c1.metric("Antal kandidater", len(rank_df))
        if "short_pct" in rank_df.columns:
            c2.metric("Högsta blankning", f"{pd.to_numeric(rank_df['short_pct'], errors='coerce').max():.2f} %")
        if "score" in rank_df.columns:
            c3.metric("Högsta poäng", int(pd.to_numeric(rank_df["score"], errors="coerce").max()))

        st.dataframe(rank_df, use_container_width=True, hide_index=True)

with tab_report:
    st.subheader("Veckans AI-rapport")
    if os.path.exists(REPORT_FILE) and os.path.getsize(REPORT_FILE) > 0:
        with open(REPORT_FILE, "r", encoding="utf-8") as f:
            st.markdown(f.read())
    else:
        st.info("Ingen rapport (`report.md`) hittades ännu.")

with tab_changes:
    st.subheader("Största blankningsförändringar")
    changes_df = compute_changes(hist_df)
    if changes_df.empty:
        st.info("Ingen historikdata (`history.csv`) tillgänglig ännu.")
    else:
        period = st.radio(
            "Visa förändring över",
            options=["1 vecka (delta_1w)", "4 veckor (delta_4w)"],
            horizontal=True,
        )
        sort_col = "delta_1w" if period.startswith("1") else "delta_4w"
        sorted_df = changes_df.sort_values(by=[sort_col, "short_pct"], ascending=[False, False]).reset_index(drop=True)
        st.dataframe(sorted_df, use_container_width=True, hide_index=True)

with tab_chart:
    st.subheader("Bolagsgraf över tid")
    if hist_df.empty or not {"run_date", "issuer", "short_pct"}.issubset(hist_df.columns):
        st.info("Ingen historikdata (`history.csv`) tillgänglig ännu.")
    else:
        clean_hist = hist_df.copy()
        clean_hist["short_pct"] = pd.to_numeric(clean_hist["short_pct"], errors="coerce")
        clean_hist = clean_hist.dropna(subset=["issuer", "short_pct"])
        issuers = sorted(clean_hist["issuer"].unique().tolist())

        selected = st.multiselect(
            "Välj bolag att visa i grafen",
            options=issuers,
            default=issuers[:3] if len(issuers) >= 3 else issuers,
        )

        if selected:
            sub = clean_hist[clean_hist["issuer"].isin(selected)].copy()
            sub["run_date"] = pd.to_datetime(sub["run_date"])
            pivot_df = sub.pivot_table(
                index="run_date",
                columns="issuer",
                values="short_pct",
                aggfunc="last",
            ).sort_index()
            st.line_chart(pivot_df)
        else:
            st.warning("Välj minst ett bolag för att visa grafen.")
            
