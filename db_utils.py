"""
db_utils.py
Core logic for the Postgres -> Postgres table migration pipeline.
Kept UI-free so it can be tested or reused outside Streamlit.
"""

import psycopg2
import psycopg2.extras
import pandas as pd
from dataclasses import dataclass
from typing import Optional


@dataclass
class ConnConfig:
    host: str
    port: int
    dbname: str
    user: str
    password: str

    def label(self) -> str:
        return f"{self.user}@{self.host}:{self.port}/{self.dbname}"


def get_connection(cfg: ConnConfig):
    return psycopg2.connect(
        host=cfg.host,
        port=cfg.port,
        dbname=cfg.dbname,
        user=cfg.user,
        password=cfg.password,
        connect_timeout=8,
    )


def test_connection(cfg: ConnConfig) -> tuple[bool, str]:
    try:
        conn = get_connection(cfg)
        conn.close()
        return True, "Connected successfully."
    except Exception as e:
        return False, str(e)


def list_schemas(conn) -> list[str]:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT schema_name FROM information_schema.schemata
            WHERE schema_name NOT IN ('pg_catalog', 'information_schema')
            ORDER BY 1
        """)
        return [r[0] for r in cur.fetchall()]


def list_tables(conn, schema: str = "public") -> list[str]:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = %s AND table_type = 'BASE TABLE'
            ORDER BY 1
        """, (schema,))
        return [r[0] for r in cur.fetchall()]


def get_table_columns(conn, schema: str, table: str) -> pd.DataFrame:
    """Returns column metadata ordered by physical position."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT column_name, data_type, udt_name, is_nullable,
                   character_maximum_length, numeric_precision, numeric_scale,
                   column_default, ordinal_position
            FROM information_schema.columns
            WHERE table_schema = %s AND table_name = %s
            ORDER BY ordinal_position
        """, (schema, table))
        rows = cur.fetchall()
    cols = ["column_name", "data_type", "udt_name", "is_nullable",
            "char_max_len", "numeric_precision", "numeric_scale",
            "column_default", "ordinal_position"]
    return pd.DataFrame(rows, columns=cols)


def get_row_count(conn, schema: str, table: str) -> int:
    with conn.cursor() as cur:
        cur.execute(f'SELECT COUNT(*) FROM "{schema}"."{table}"')
        return cur.fetchone()[0]


def _fmt_type(data_type, char_max_len):
    """Formats a type for display, appending (length) when applicable, e.g. 'character varying(255)'."""
    if data_type and pd.notna(char_max_len):
        return f"{data_type}({int(char_max_len)})"
    return data_type


def compare_schemas(src_df: pd.DataFrame, dst_df: pd.DataFrame,
                     mapping: dict[str, str]) -> pd.DataFrame:
    """
    mapping: {src_column: dst_column}. Only mapped source columns are checked.
    Returns a status table: match / type mismatch / missing in destination.
    """
    dst_lookup = dst_df.set_index("column_name").to_dict(orient="index")
    rows = []
    for _, s in src_df.iterrows():
        src_col = s["column_name"]
        dst_col = mapping.get(src_col)
        if not dst_col:
            continue
        if dst_col not in dst_lookup:
            rows.append({
                "src_column": src_col, "src_type": s["data_type"],
                "dst_column": dst_col, "dst_type": None,
                "status": "MISSING IN DEST"
            })
            continue
        d = dst_lookup[dst_col]
        status = "OK"
        if s["data_type"] != d["data_type"]:
            status = "TYPE MISMATCH"
        elif (s["data_type"] in ("character varying", "character")
              and s["char_max_len"] and pd.notna(d["char_max_len"])
              and s["char_max_len"] > d["char_max_len"]):
            status = "LENGTH RISK (src longer)"
        elif s["is_nullable"] == "YES" and d["is_nullable"] == "NO":
            status = "NULLABLE MISMATCH (dest is NOT NULL)"
        rows.append({
            "src_column": src_col, "src_type": _fmt_type(s["data_type"], s["char_max_len"]),
            "dst_column": dst_col, "dst_type": _fmt_type(d["data_type"], d["char_max_len"]),
            "status": status
        })
    return pd.DataFrame(rows)


def auto_map_columns(src_df: pd.DataFrame, dst_df: pd.DataFrame) -> dict[str, str]:
    """Default 1:1 mapping by exact column name match."""
    dst_names = set(dst_df["column_name"])
    return {c: c for c in src_df["column_name"] if c in dst_names}


def _reset_owned_sequences(conn, schema: str, table: str):
    """Resets any identity/serial sequences owned by this table's columns back to 1."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = %s AND table_name = %s
              AND (column_default LIKE 'nextval(%%' OR is_identity = 'YES')
        """, (schema, table))
        cols = [r[0] for r in cur.fetchall()]
        for col in cols:
            cur.execute("SELECT pg_get_serial_sequence(%s, %s)", (f'"{schema}"."{table}"', col))
            seq = cur.fetchone()[0]
            if seq:
                cur.execute("SELECT setval(%s, 1, false)", (seq,))


def clean_destination(conn, schema: str, table: str, mode: str = "replica_delete",
                       reset_sequences: bool = True):
    """
    mode:
      'replica_delete'    -> SET LOCAL session_replication_role = replica; DELETE FROM
                              Bypasses ALL triggers (FK checks, audit triggers, etc.) for this
                              transaction only, so it can never cascade into other tables and
                              never fires audit logging. Reverts automatically on commit.
      'delete'            -> plain DELETE FROM, triggers fire normally (slower, but audited)
      'truncate'           -> TRUNCATE TABLE
      'truncate_identity'  -> TRUNCATE ... RESTART IDENTITY
      'truncate_cascade'   -> TRUNCATE ... RESTART IDENTITY CASCADE (empties dependent FK tables too)

    reset_sequences: only applies to 'replica_delete' and 'delete' (truncate_identity/cascade
      already reset sequences as part of the TRUNCATE itself). Resets any identity/serial
      sequence on the table back to 1 after the delete.
    """
    fq = f'"{schema}"."{table}"'
    with conn.cursor() as cur:
        if mode == "replica_delete":
            cur.execute("SET LOCAL session_replication_role = replica")
            cur.execute(f"DELETE FROM {fq}")
            if reset_sequences:
                _reset_owned_sequences(conn, schema, table)
        elif mode == "delete":
            cur.execute(f"DELETE FROM {fq}")
            if reset_sequences:
                _reset_owned_sequences(conn, schema, table)
        elif mode == "truncate":
            cur.execute(f"TRUNCATE TABLE {fq}")
        elif mode == "truncate_identity":
            cur.execute(f"TRUNCATE TABLE {fq} RESTART IDENTITY")
        elif mode == "truncate_cascade":
            cur.execute(f"TRUNCATE TABLE {fq} RESTART IDENTITY CASCADE")
        else:
            raise ValueError(f"Unknown clean mode: {mode}")
    conn.commit()


def preflight_checks(src_conn, dst_conn, src_schema: str, src_table: str,
                      dst_schema: str, dst_table: str,
                      mapping: dict[str, str]) -> list[dict]:
    """
    Lightweight checks against the SOURCE data before touching the destination:
      - NOT NULL violations: dest column is NOT NULL but source has NULLs
      - Varchar overflow: source values longer than destination's max length
    Returns a list of issue dicts; empty list means no issues found.
    """
    issues = []
    src_cols_df = get_table_columns(src_conn, src_schema, src_table)
    dst_cols_df = get_table_columns(dst_conn, dst_schema, dst_table)
    dst_lookup = dst_cols_df.set_index("column_name").to_dict(orient="index")

    with src_conn.cursor() as cur:
        for src_col, dst_col in mapping.items():
            if dst_col not in dst_lookup:
                continue
            d = dst_lookup[dst_col]

            # NOT NULL check
            if d["is_nullable"] == "NO":
                cur.execute(
                    f'SELECT COUNT(*) FROM "{src_schema}"."{src_table}" WHERE "{src_col}" IS NULL'
                )
                null_count = cur.fetchone()[0]
                if null_count > 0:
                    issues.append({
                        "column": src_col,
                        "issue": "NOT NULL violation",
                        "detail": f"{null_count} NULL row(s) in source, destination requires NOT NULL"
                    })

            # varchar overflow check
            if pd.notna(d["char_max_len"]):
                cur.execute(
                    f'SELECT COUNT(*) FROM "{src_schema}"."{src_table}" '
                    f'WHERE LENGTH("{src_col}"::text) > %s',
                    (None if pd.isna(d["char_max_len"]) else int(d["char_max_len"]),)
                )
                overflow_count = cur.fetchone()[0]
                if overflow_count > 0:
                    issues.append({
                        "column": src_col,
                        "issue": "Varchar overflow",
                        "detail": f"{overflow_count} row(s) exceed dest max length {d['char_max_len']}"
                    })
            
    return issues


def generate_create_table_ddl(src_df: pd.DataFrame, dst_schema: str, dst_table: str,
                               mapping: dict[str, str]) -> str:
    """
    Builds a CREATE TABLE statement for the destination based on source
    column types, for cases where the destination table doesn't exist yet.
    This is a starting point (no PK/FK/index carried over) meant to be
    reviewed before running.
    """
    src_lookup = src_df.set_index("column_name").to_dict(orient="index")
    lines = []
    for src_col, dst_col in mapping.items():
        s = src_lookup[src_col]
        dtype = s["udt_name"]
        if dtype in ("varchar", "bpchar") and pd.notna(s["char_max_len"]):
            dtype = f'{"varchar" if dtype == "varchar" else "char"}({int(s["char_max_len"])})'
        elif dtype == "numeric" and pd.notna(s["numeric_precision"]):
            scale = int(s["numeric_scale"]) if pd.notna(s["numeric_scale"]) else 0
            dtype = f'numeric({int(s["numeric_precision"])},{scale})'
        nullable = "" if s["is_nullable"] == "YES" else " NOT NULL"
        lines.append(f'    "{dst_col}" {dtype}{nullable}')
    cols_sql = ",\n".join(lines)
    return f'CREATE TABLE "{dst_schema}"."{dst_table}" (\n{cols_sql}\n);'


def migrate_data(
    src_conn,
    dst_conn,
    src_schema: str,
    src_table: str,
    dst_schema: str,
    dst_table: str,
    mapping: dict[str, str],
    batch_size: int = 5000,
    progress_callback=None
) -> int:
    """
    Streams rows from source to destination in batches using a server-side
    cursor on the read side and execute_values on the write side.

    Automatically handles PostgreSQL json/jsonb columns by adapting
    Python dict/list values using psycopg2.extras.Json.

    Returns total rows migrated.
    Caller is responsible for calling clean_destination() beforehand
    if a clean load is desired.
    """

    src_cols = list(mapping.keys())
    dst_cols = list(mapping.values())

    # Get source column metadata once
    src_cols_df = get_table_columns(
        src_conn,
        src_schema,
        src_table
    )

    # Build:
    # {
    #     "id": "integer",
    #     "name": "character varying",
    #     "watermark": "json",
    #     ...
    # }
    src_type_lookup = (
        src_cols_df
        .set_index("column_name")["data_type"]
        .to_dict()
    )

    src_col_list = ", ".join(
        f'"{c}"' for c in src_cols
    )

    dst_col_list = ", ".join(
        f'"{c}"' for c in dst_cols
    )

    total_rows = get_row_count(
        src_conn,
        src_schema,
        src_table
    )

    migrated = 0

    read_cur = src_conn.cursor(
        name="migration_read_cursor"
    )

    read_cur.itersize = batch_size

    read_cur.execute(
        f'SELECT {src_col_list} '
        f'FROM "{src_schema}"."{src_table}"'
    )

    insert_sql = (
        f'INSERT INTO "{dst_schema}"."{dst_table}" '
        f'({dst_col_list}) VALUES %s'
    )

    write_cur = dst_conn.cursor()

    try:
        while True:

            rows = read_cur.fetchmany(batch_size)

            if not rows:
                break

            processed_rows = []

            for row in rows:

                new_row = []

                for src_col, value in zip(src_cols, row):

                    source_type = src_type_lookup.get(src_col)

                    # Automatically handle PostgreSQL JSON/JSONB
                    if (
                        source_type in ("json", "jsonb")
                        and value is not None
                    ):
                        value = psycopg2.extras.Json(value)

                    new_row.append(value)

                processed_rows.append(
                    tuple(new_row)
                )

            psycopg2.extras.execute_values(
                write_cur,
                insert_sql,
                processed_rows,
                page_size=batch_size
            )

            dst_conn.commit()

            migrated += len(rows)

            if progress_callback:
                progress_callback(
                    migrated,
                    total_rows
                )

    except Exception:
        dst_conn.rollback()
        raise

    finally:
        read_cur.close()
        write_cur.close()

    return migrated