"""
PG Table Migrator
------------------
A Streamlit tool to migrate a single table between two PostgreSQL databases,
with schema validation, column mapping, pre-flight data checks, and an
optional "clean destination before load" step.

Run with:  streamlit run app.py
"""

import os
import streamlit as st
import pandas as pd
from dotenv import load_dotenv
import db_utils as du

load_dotenv()  # reads .env in the working directory if present; no-op if it doesn't exist

st.set_page_config(page_title="PG Table Migrator", layout="wide")

# ---------------------------------------------------------------- session state
for key in ("src_conn", "dst_conn", "src_cfg", "dst_cfg", "mapping", "log"):
    if key not in st.session_state:
        st.session_state[key] = None
if st.session_state["log"] is None:
    st.session_state["log"] = []


def log(msg: str):
    st.session_state["log"].append(msg)


# ---------------------------------------------------------------- connection form
def connection_form(label: str, key_prefix: str):
    """key_prefix is 'src' or 'dst' -> reads SRC_* / DST_* env vars as defaults."""
    env_key = key_prefix.upper()
    env_host = os.getenv(f"{env_key}_HOST", "")
    env_port = os.getenv(f"{env_key}_PORT", "5432")
    env_db = os.getenv(f"{env_key}_DB", "")
    env_user = os.getenv(f"{env_key}_USER", "")
    env_password = os.getenv(f"{env_key}_PASSWORD", "")

    st.subheader(label)
    if env_host or env_db or env_user:
        st.caption("Defaults loaded from .env — edit any field to override for this session.")

    host = st.text_input("Host", key=f"{key_prefix}_host", value=env_host or "localhost")
    col1, col2 = st.columns(2)
    port = col1.number_input("Port", key=f"{key_prefix}_port", value=int(env_port), step=1)
    dbname = col2.text_input("Database", key=f"{key_prefix}_db", value=env_db)
    user = st.text_input("User", key=f"{key_prefix}_user", value=env_user)
    password = st.text_input("Password", key=f"{key_prefix}_pw", type="password", value=env_password)

    if st.button(f"Connect ({label})", key=f"{key_prefix}_connect_btn"):
        cfg = du.ConnConfig(host=host, port=int(port), dbname=dbname, user=user, password=password)
        ok, msg = du.test_connection(cfg)
        if ok:
            st.session_state[f"{key_prefix}_cfg"] = cfg
            st.session_state[f"{key_prefix}_conn"] = du.get_connection(cfg)
            st.success(msg)
        else:
            st.error(f"Connection failed: {msg}")


with st.sidebar:
    st.title("Connections")

    _env_complete = all(os.getenv(f"{p}_{f}") for p in ("SRC", "DST") for f in ("HOST", "DB", "USER"))
    if _env_complete and st.button("⚡ Connect both from .env"):
        for prefix in ("src", "dst"):
            ek = prefix.upper()
            cfg = du.ConnConfig(
                host=os.getenv(f"{ek}_HOST"), port=int(os.getenv(f"{ek}_PORT", 5432)),
                dbname=os.getenv(f"{ek}_DB"), user=os.getenv(f"{ek}_USER"),
                password=os.getenv(f"{ek}_PASSWORD", ""),
            )
            ok, msg = du.test_connection(cfg)
            if ok:
                st.session_state[f"{prefix}_cfg"] = cfg
                st.session_state[f"{prefix}_conn"] = du.get_connection(cfg)
            else:
                st.error(f"{prefix.upper()} connection failed: {msg}")
        st.rerun()

    connection_form("Source DB", "src")
    st.divider()
    connection_form("Destination DB", "dst")

src_conn = st.session_state.get("src_conn")
dst_conn = st.session_state.get("dst_conn")

st.title("PostgreSQL Table Migrator")

if not (src_conn and dst_conn):
    st.info("Connect to both the source and destination database from the sidebar to begin.")
    st.stop()

# ---------------------------------------------------------------- table pickers
c1, c2 = st.columns(2)

with c1:
    st.header("Source table")
    src_schema = st.selectbox("Source schema", du.list_schemas(src_conn), key="src_schema")
    src_tables = du.list_tables(src_conn, src_schema)
    src_table = st.selectbox("Source table", src_tables, key="src_table")

with c2:
    st.header("Destination table")
    dst_schema = st.selectbox("Destination schema", du.list_schemas(dst_conn), key="dst_schema")
    dst_tables = du.list_tables(dst_conn, dst_schema)
    dst_mode = st.radio("Destination table", ["Pick existing", "Type new name"], horizontal=True)
    if dst_mode == "Pick existing":
        dst_table = st.selectbox("Existing table", dst_tables, key="dst_table_existing") if dst_tables else None
    else:
        dst_table = st.text_input("New table name", key="dst_table_new")

if not (src_table and dst_table):
    st.warning("Select a source table and a destination table (or name a new one).")
    st.stop()

src_cols_df = du.get_table_columns(src_conn, src_schema, src_table)
dest_exists = dst_table in dst_tables

st.caption(f"Source: `{src_schema}.{src_table}` ({du.get_row_count(src_conn, src_schema, src_table):,} rows) "
           f"→ Destination: `{dst_schema}.{dst_table}` "
           f"({'exists' if dest_exists else 'does not exist yet'})")

# ---------------------------------------------------------------- new-table DDL helper
if not dest_exists:
    st.warning("Destination table doesn't exist yet.")
    default_map = {c: c for c in src_cols_df["column_name"]}
    ddl = du.generate_create_table_ddl(src_cols_df, dst_schema, dst_table, default_map)
    st.code(ddl, language="sql")
    cddl1, cddl2 = st.columns([1, 3])
    if cddl1.button("Create this table on destination"):
        try:
            with dst_conn.cursor() as cur:
                cur.execute(ddl)
            dst_conn.commit()
            st.success("Table created. Refresh table lists below.")
            dest_exists = True
        except Exception as e:
            dst_conn.rollback()
            st.error(str(e))
    st.stop() if not dest_exists else None

dst_cols_df = du.get_table_columns(dst_conn, dst_schema, dst_table)

# ---------------------------------------------------------------- column mapping
st.header("1. Column mapping & schema validation")

if st.session_state["mapping"] is None or st.button("Reset mapping to auto (name match)"):
    st.session_state["mapping"] = du.auto_map_columns(src_cols_df, dst_cols_df)

map_df = pd.DataFrame([
    {"source_column": c, "destination_column": st.session_state["mapping"].get(c, "")}
    for c in src_cols_df["column_name"]
])
edited_map_df = st.data_editor(
    map_df,
    column_config={
        "destination_column": st.column_config.SelectboxColumn(
            options=[""] + list(dst_cols_df["column_name"]),
            required=False,
        )
    },
    hide_index=True,
    use_container_width=True,
    key="mapping_editor",
)
mapping = {
    r["source_column"]: r["destination_column"]
    for _, r in edited_map_df.iterrows() if r["destination_column"]
}
st.session_state["mapping"] = mapping

if not mapping:
    st.warning("Map at least one column to continue.")
    st.stop()

cmp_df = du.compare_schemas(src_cols_df, dst_cols_df, mapping)


def highlight_status(row):
    color = {
        "OK": "background-color: #1e3a2f",
        "TYPE MISMATCH": "background-color: #4a1f1f",
        "MISSING IN DEST": "background-color: #4a1f1f",
        "LENGTH RISK (src longer)": "background-color: #4a3a1f",
        "NULLABLE MISMATCH (dest is NOT NULL)": "background-color: #4a3a1f",
    }.get(row["status"], "")
    return [color] * len(row)


st.dataframe(cmp_df.style.apply(highlight_status, axis=1), use_container_width=True, hide_index=True)

blocking = cmp_df[cmp_df["status"].isin(["TYPE MISMATCH", "MISSING IN DEST"])]
if not blocking.empty:
    st.error(f"{len(blocking)} column(s) have type mismatches or are missing in the destination. "
             "Fix the mapping or destination schema before migrating.")

# ---------------------------------------------------------------- preflight checks
st.header("2. Pre-flight data checks")
st.caption("Checks the actual source data against destination constraints (NOT NULL, varchar length) "
           "before anything is written.")

if st.button("Run pre-flight checks"):
    with st.spinner("Scanning source data..."):
        issues = du.preflight_checks(src_conn, dst_conn, src_schema, src_table, dst_schema, dst_table, mapping)
    if issues:
        st.error(f"{len(issues)} issue(s) found:")
        st.dataframe(pd.DataFrame(issues), use_container_width=True, hide_index=True)
    else:
        st.success("No NOT NULL or varchar-length issues found in source data.")

# ---------------------------------------------------------------- clean destination
st.header("3. Clean destination table (optional)")
clean_before = st.checkbox("Empty the destination table before migrating", value=False)
clean_mode = None
reset_sequences = True
if clean_before:
    clean_mode = st.radio(
        "Clean method",
        options=["replica_delete", "delete", "truncate_identity", "truncate_cascade", "truncate"],
        index=0,
        format_func=lambda m: {
            "replica_delete": "DELETE with session_replication_role = replica (recommended — "
                               "bypasses triggers/FK checks for this table only, no CASCADE risk)",
            "delete": "Plain DELETE FROM (triggers fire normally — slower, but audited)",
            "truncate_identity": "TRUNCATE + RESTART IDENTITY",
            "truncate_cascade": "TRUNCATE + RESTART IDENTITY CASCADE (also empties dependent FK tables — use with care)",
            "truncate": "TRUNCATE (keeps current sequence value)",
        }[m],
    )
    if clean_mode in ("replica_delete", "delete"):
        reset_sequences = st.checkbox("Reset identity/serial sequence back to 1 after delete", value=True)

    warn = f"This will permanently remove all existing rows in `{dst_schema}.{dst_table}` before the migration runs."
    if clean_mode == "replica_delete":
        warn += (" `session_replication_role = replica` disables **all** triggers on this table for "
                  "the delete — including any audit-logging triggers (e.g. `audit_row_trigger`) — so "
                  "the delete itself won't be captured in `db_audit_log`. It reverts automatically on "
                  "commit and never affects other tables.")
    st.warning(warn)

# ---------------------------------------------------------------- run migration
st.header("4. Run migration")
batch_size = st.number_input("Batch size", min_value=100, max_value=50000, value=5000, step=100)
confirm = st.checkbox(f"I confirm I want to migrate `{src_schema}.{src_table}` → `{dst_schema}.{dst_table}`"
                       + (" and CLEAN the destination first" if clean_before else ""))

if st.button("Run pipeline", disabled=not confirm):
    try:
        if clean_before:
            with st.spinner(f"Cleaning destination ({clean_mode})..."):
                du.clean_destination(dst_conn, dst_schema, dst_table, mode=clean_mode,
                                      reset_sequences=reset_sequences)
            log(f"Cleaned {dst_schema}.{dst_table} using {clean_mode} "
                f"(reset_sequences={reset_sequences})")
            st.success("Destination cleaned.")

        progress_bar = st.progress(0.0)
        status_text = st.empty()

        def on_progress(done, total):
            frac = min(done / total, 1.0) if total else 1.0
            progress_bar.progress(frac)
            status_text.text(f"{done:,} / {total:,} rows migrated")

        with st.spinner("Migrating..."):
            total_migrated = du.migrate_data(
                src_conn, dst_conn, src_schema, src_table, dst_schema, dst_table,
                mapping, batch_size=int(batch_size), progress_callback=on_progress
            )
        log(f"Migrated {total_migrated} rows from {src_schema}.{src_table} to {dst_schema}.{dst_table}")
        st.success(f"✅ Done. {total_migrated:,} rows migrated.")
    except Exception as e:
        st.error(f"Migration failed: {e}")
        log(f"ERROR: {e}")

# ---------------------------------------------------------------- run log
if st.session_state["log"]:
    st.header("Run log")
    st.code("\n".join(st.session_state["log"]))