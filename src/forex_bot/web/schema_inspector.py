from __future__ import annotations

from pathlib import Path
import re
import sqlite3
from typing import Any

MIGRATIONS_DIR = Path(__file__).resolve().parents[3] / "infra" / "migrations"


def _strip_sql_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _split_top_level_commas(block: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    in_quote = False
    for ch in block:
        if ch == "'":
            in_quote = not in_quote
        elif not in_quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                item = "".join(cur).strip()
                if item:
                    parts.append(item)
                cur = []
                continue
        cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def parse_postgres_migrations(migrations_dir: Path = MIGRATIONS_DIR) -> dict[str, Any]:
    """Parses SQL migration files into structured tables, columns, foreign keys, enums, and indexes."""
    sql_files = sorted(migrations_dir.glob("*.sql")) if migrations_dir.exists() else []
    raw_files: list[dict[str, str]] = []
    enums: list[dict[str, Any]] = []
    tables_by_name: dict[str, dict[str, Any]] = {}
    indexes: list[dict[str, Any]] = []
    relationships: list[dict[str, str]] = []

    table_domains = {
        "users": "Identity & KYC",
        "kyc_submissions": "Identity & KYC",
        "user_sessions": "Identity & KYC",
        "wallets": "Wallets & Ledger",
        "ledger_entries": "Wallets & Ledger",
        "bot_instances": "Trading Bots & Orders",
        "trades": "Trading Bots & Orders",
        "bot_prompts": "Trading Bots & Orders",
        "decision_audit_logs": "Audit & Market Data",
        "economic_events": "Audit & Market Data",
        "market_sentiment_snapshots": "Audit & Market Data",
        "market_candles": "Audit & Market Data",
        "news_articles": "Audit & Market Data",
        "feed_sync_state": "Audit & Market Data",
    }

    for path in sql_files:
        raw_sql = path.read_text(encoding="utf-8")
        raw_files.append({"filename": path.name, "sql": raw_sql})
        clean_sql = _strip_sql_comments(raw_sql)

        # 1. CREATE TYPE ... AS ENUM (...)
        for m in re.finditer(
            r"CREATE\s+TYPE\s+(\w+)\s+AS\s+ENUM\s*\((.*?)\)\s*;",
            clean_sql,
            flags=re.IGNORECASE | re.DOTALL,
        ):
            enum_name = m.group(1)
            vals = re.findall(r"'([^']+)'", m.group(2))
            enums.append({"name": enum_name, "values": vals, "source": path.name})

        # 2. CREATE TABLE [IF NOT EXISTS] name (...)
        for m in re.finditer(
            r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\s*\((.*?)\)\s*;",
            clean_sql,
            flags=re.IGNORECASE | re.DOTALL,
        ):
            tname = m.group(1)
            body = m.group(2)
            columns: list[dict[str, Any]] = []
            constraints: list[str] = []

            for item in _split_top_level_commas(body):
                upper = item.upper()
                if upper.startswith(("PRIMARY KEY", "UNIQUE", "CONSTRAINT", "FOREIGN KEY", "CHECK")):
                    constraints.append(re.sub(r"\s+", " ", item))
                    if upper.startswith("PRIMARY KEY"):
                        pk_cols = re.findall(r"\w+", item[item.find("(") + 1 : item.rfind(")")])
                        for col in columns:
                            if col["name"] in pk_cols:
                                col["pk"] = True
                    continue

                tokens = item.split()
                if len(tokens) < 2:
                    continue
                col_name = tokens[0]
                rest = item[len(col_name) :].strip()

                # Extract type (including optional precision like NUMERIC(18, 6) or VARCHAR(7) or TEXT[])
                type_match = re.match(
                    r"^([A-Za-z_][A-Za-z0-9_ ]*(?:\([^)]+\))?(?:\[\])?)(?=\s+(?:PRIMARY|NOT|NULL|UNIQUE|DEFAULT|REFERENCES|CHECK|CONSTRAINT)\b|$)",
                    rest,
                    flags=re.IGNORECASE,
                )
                col_type = type_match.group(1).strip() if type_match else tokens[1]
                col_rest = rest[len(col_type) :].strip() if type_match else " ".join(tokens[2:])

                is_pk = "PRIMARY KEY" in col_rest.upper()
                is_not_null = "NOT NULL" in col_rest.upper() or is_pk
                is_unique = "UNIQUE" in col_rest.upper()

                fk_ref: str | None = None
                fk_match = re.search(r"REFERENCES\s+(\w+)\s*\((\w+)\)", col_rest, flags=re.IGNORECASE)
                if fk_match:
                    ref_table, ref_col = fk_match.group(1), fk_match.group(2)
                    fk_ref = f"{ref_table}.{ref_col}"
                    relationships.append(
                        {
                            "from_table": tname,
                            "from_column": col_name,
                            "to_table": ref_table,
                            "to_column": ref_col,
                        }
                    )

                default_val: str | None = None
                def_match = re.search(
                    r"DEFAULT\s+(.+?)(?=\s+(?:CHECK|REFERENCES|NOT\s+NULL|UNIQUE|PRIMARY)\b|$)",
                    col_rest,
                    flags=re.IGNORECASE,
                )
                if def_match:
                    default_val = re.sub(r"\s+", " ", def_match.group(1).strip())

                columns.append(
                    {
                        "name": col_name,
                        "type": col_type,
                        "pk": is_pk,
                        "not_null": is_not_null,
                        "unique": is_unique,
                        "fk": fk_ref,
                        "default": default_val,
                        "details": re.sub(r"\s+", " ", col_rest),
                    }
                )

            tables_by_name[tname] = {
                "name": tname,
                "domain": table_domains.get(tname, "Other"),
                "source": path.name,
                "columns": columns,
                "constraints": constraints,
                "indexes": [],
            }

        # 3. ALTER TABLE ... ADD COLUMN ...
        for m in re.finditer(
            r"ALTER\s+TABLE\s+(\w+)\s+(.*?);",
            clean_sql,
            flags=re.IGNORECASE | re.DOTALL,
        ):
            tname = m.group(1)
            if tname not in tables_by_name:
                continue
            for item in _split_top_level_commas(m.group(2)):
                add_m = re.match(
                    r"ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\s+(\S+)(.*)",
                    item,
                    flags=re.IGNORECASE | re.DOTALL,
                )
                if add_m:
                    col_name = add_m.group(1)
                    col_type = add_m.group(2)
                    col_rest = re.sub(r"\s+", " ", add_m.group(3).strip())
                    if not any(c["name"] == col_name for c in tables_by_name[tname]["columns"]):
                        tables_by_name[tname]["columns"].append(
                            {
                                "name": col_name,
                                "type": col_type,
                                "pk": False,
                                "not_null": "NOT NULL" in col_rest.upper(),
                                "unique": "UNIQUE" in col_rest.upper(),
                                "fk": None,
                                "default": None,
                                "details": col_rest,
                            }
                        )

        # 4. CREATE INDEX ...
        for m in re.finditer(
            r"CREATE\s+INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\s+ON\s+(\w+)\s*\((.*?)\)\s*;",
            clean_sql,
            flags=re.IGNORECASE | re.DOTALL,
        ):
            idx_name, tname, cols = m.group(1), m.group(2), re.sub(r"\s+", " ", m.group(3).strip())
            idx = {"name": idx_name, "table": tname, "columns": cols, "source": path.name}
            indexes.append(idx)
            if tname in tables_by_name:
                tables_by_name[tname]["indexes"].append(idx)

    return {
        "tables": list(tables_by_name.values()),
        "enums": enums,
        "indexes": indexes,
        "relationships": relationships,
        "migrations": raw_files,
    }


def inspect_sqlite_schema(conn: sqlite3.Connection | None, db_path: str = ":memory:") -> dict[str, Any]:
    """Inspects live SQLite tables, columns, and row counts from the active runtime connection."""
    if conn is None:
        return {"db_path": db_path, "tables": []}

    tables: list[dict[str, Any]] = []
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    for row in rows:
        tname = row["name"]
        col_rows = conn.execute(f'PRAGMA table_info("{tname}")').fetchall()
        count_row = conn.execute(f'SELECT COUNT(*) AS cnt FROM "{tname}"').fetchone()
        tables.append(
            {
                "name": tname,
                "row_count": int(count_row["cnt"]) if count_row else 0,
                "sql": row["sql"] or "",
                "columns": [
                    {
                        "name": c["name"],
                        "type": c["type"] or "TEXT",
                        "pk": bool(c["pk"]),
                        "not_null": bool(c["notnull"]),
                        "default": c["dflt_value"],
                    }
                    for c in col_rows
                ],
            }
        )
    return {"db_path": db_path, "tables": tables}
