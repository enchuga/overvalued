import os
import pandas as pd
import streamlit as st

st.set_page_config(page_title="Blankningsagent (FI)", layout="wide")
st.title("📉 Blankningsagent – Sverige (FI)")

tab_rank, tab_rep, tab_chg, tab_chart = st.tabs([
    "Rankade kandidater",
    "Veckans AI-rapport",
    "Största förändringar",
    "Bolagsgraf över tid",
])

# --- FLIK 1: RANKADE KANDIDATER (TRAFIKLJUS) ---
with tab_rank:
    st.subheader("Rankade kandidater denna vecka")
    if os.path.exists("ranking.csv") and os.path.getsize("ranking.csv") > 0:
        rank_df = pd.read_csv("ranking.csv")
        if not rank_df.empty:
            status_filter = st.multiselect(
                "Filtrera på status:",
                options=rank_df["status"].unique().tolist(),
                default=rank_df["status"].unique().tolist(),
            )
            filtered_rank = rank_df[rank_df["status"].isin(status_filter)]
            st.dataframe(filtered_rank, use_container_width=True, hide_index=True)
        else:
            st.info("Inga bolag klarade grundfiltret denna körning.")
    else:
        st.info("Ingen `ranking.csv` hittades ännu. Kör arbetsflödet i GitHub Actions först.")

# --- FLIK 2: GEMINI-RAPPORTEN ---
with tab_rep:
    if os.path.exists("report.md"):
        with open("report.md", "r", encoding="utf-8") as f:
            st.markdown(f.read())
    else:
        st.info("Ingen rapport har genererats ännu. Kör arbetsflödet i GitHub Actions först.")

# --- LÄS IN HISTORIKDATA ---
if os.path.exists("history.csv"):
    df = pd.read_csv("history.csv")
    df["run_date"] = pd.to_datetime(df["run_date"])
    df = df.sort_values(["issuer", "run_date"])

    summary_rows = []
    for issuer, grp in df.groupby("issuer"):
        vals = grp["short_pct"].tolist()
        curr = vals[-1]
        delta_1w = round(curr - vals[-2], 2) if len(vals) >= 2 else 0.0
        delta_4w = round(curr - vals[-5], 2) if len(vals) >= 5 else round(curr - vals[0], 2)
        summary_rows.append({
            "Bolag": issuer,
            "Blankning (%)": curr,
            "Förändring 1v (%-enh)": delta_1w,
            "Förändring 4v (%-enh)": delta_4w,
            "Senast uppdaterad": grp["run_date"].iloc[-1].strftime("%Y-%m-%d"),
        })
    summary_df = pd.DataFrame(summary_rows)

    # --- FLIK 3: SORTERBAR TABELL ---
    with tab_chg:
        st.subheader("Aktuell blankning & förändringstakt")
        search = st.text_input("Sök bolag:", "")
        filtered_df = summary_df[summary_df["Bolag"].str.contains(search, case=False, na=False)]
        st.dataframe(
            filtered_df.sort_values("Förändring 1v (%-enh)", ascending=False),
            use_container_width=True,
            hide_index=True,
        )

    # --- FLIK 4: INTERAKTIV GRAF ---
    with tab_chart:
        st.subheader("Utveckling över tid")
        selected = st.selectbox("Välj bolag:", sorted(df["issuer"].unique()))
        company_df = df[df["issuer"] == selected].set_index("run_date")[["short_pct"]]
        company_df.columns = ["Blankning (%)"]
        st.line_chart(company_df)
        st.dataframe(company_df.sort_index(ascending=False), use_container_width=True)
else:
    with tab_chg:
        st.info("Ingen historikfil (`history.csv`) hittades ännu.")
    with tab_chart:
        st.info("Ingen historikfil (`history.csv`) hittades ännu.")
