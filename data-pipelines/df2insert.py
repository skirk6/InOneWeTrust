import logging
import re
from datetime import date, datetime, time
from math import isinf
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

_VALID_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,29}$")


def _sanitize_column_name(name: str) -> str:
    """Uppercase name and replace characters invalid in Teradata identifiers with underscores."""
    sanitized = re.sub(r"[^A-Za-z0-9_]", "_", str(name))
    if not sanitized:
        raise ValueError(f"Column name {name!r} reduces to an empty string after sanitisation.")
    if sanitized[0].isdigit():
        sanitized = f"_{sanitized}"
    if len(sanitized) > 30:
        raise ValueError(
            f"Column name {name!r} sanitises to {sanitized!r} ({len(sanitized)} chars), "
            "exceeding Teradata's 30-character identifier limit."
        )
    return sanitized.upper()


def _sql_type(series: pd.Series) -> str:
    """Return the Teradata type for one column's literals, wide enough for every value in it."""
    dtype_str = str(series.dtype).lower()
    values = series.dropna()

    if dtype_str in ("bool", "boolean"):
        return "BYTEINT"
    if "int" in dtype_str:
        return "BIGINT"
    if "float" in dtype_str:
        return "FLOAT"
    if "datetime" in dtype_str or (len(values) and all(isinstance(v, date) for v in values)):
        # Same rule as df2table: DATE only when no value has a time part
        has_time = any(isinstance(v, datetime) and v.time() != time(0, 0) for v in values)
        return "TIMESTAMP(0)" if has_time else "DATE"
    longest = max((len(str(int(v)) if isinstance(v, bool) else str(v)) for v in values), default=1)
    return f"VARCHAR({max(longest, 1)})"


def _format_value(value: Any, dtype_str: str, sql_type: str) -> str:
    """Format a single Python/pandas value as a Teradata SQL literal."""
    if pd.isna(value):  # must come first — pd.NA raises in bool/int context
        return "NULL"

    # bool must be checked before int — bool is a subclass of int in Python
    if dtype_str in ("bool", "boolean") or isinstance(value, bool):
        return "1" if value else "0"

    if "int" in dtype_str.lower():
        return str(int(value))

    if "float" in dtype_str.lower():
        if isinf(value):
            raise ValueError("Teradata FLOAT cannot store infinity.")
        # repr() preserves the decimal point (e.g. 9800.0, not 9800)
        return repr(float(value))

    if sql_type == "DATE":
        return f"DATE '{value.strftime('%Y-%m-%d')}'"
    if sql_type == "TIMESTAMP(0)":
        # Truncates to seconds — consistent with df2table's TIMESTAMP(0) output
        return f"TIMESTAMP '{value.strftime('%Y-%m-%d %H:%M:%S')}'"

    # Default: string — escape embedded single quotes
    return f"'{str(value).replace(chr(39), chr(39) * 2)}'"


def df2insert(
    df: pd.DataFrame,
    table_name: str,
    batch: bool = True,
    verbose: bool = False,
) -> str:
    """
    Generate Teradata INSERT statements from a pandas DataFrame.

    Produces either a single batched INSERT ... SELECT ... UNION ALL statement
    (batch=True) or individual INSERT INTO ... VALUES (...) statements per row
    (batch=False).

    Each batched SELECT reads from a derived table, because Teradata rejects a
    UNION of SELECTs that name no table (error 3888). The first row is CAST,
    because a UNION takes its column types from the first SELECT and would
    otherwise cut later strings to the length of the first one. Every NULL is
    CAST too, because a bare NULL is an INTEGER and will not fit a TIMESTAMP.

    Intended as a companion to df2table — generate the CREATE DDL with df2table,
    populate the table with df2insert.

    Args:
        df:         Source DataFrame. Column names are uppercased and sanitised.
        table_name: Name of the target volatile table (no database prefix).
        batch:      If True (default), emit a single INSERT ... SELECT ... UNION ALL
                    statement. If False, emit one INSERT ... VALUES (...) per row.
        verbose:    If True, logs the generated SQL at INFO level.

    Returns:
        A SQL string ready to execute against a Teradata session. Float values
        use repr() to preserve the decimal point (e.g. 9800.0, not 9800).
        Timestamps are truncated to second precision, consistent with df2table's
        TIMESTAMP(0) output.

    Raises:
        ValueError: If df is empty, table_name is not a valid Teradata identifier,
                    two columns end up with the same name, or a float is infinite.

    Example:
        >>> import pandas as pd
        >>> df = pd.DataFrame({
        ...     "account_id": [100001, 100002],
        ...     "open_date":  pd.to_datetime(["2023-01-15", "2024-06-01"]),
        ...     "balance":    [1250.75, 9800.00],
        ... })
        >>> print(df2insert(df, "vt_accounts"))
        INSERT INTO vt_accounts
            (ACCOUNT_ID, OPEN_DATE, BALANCE)
        SELECT * FROM (SELECT CAST(100001 AS BIGINT) AS ACCOUNT_ID, CAST(DATE '2023-01-15' AS DATE) AS OPEN_DATE, CAST(1250.75 AS FLOAT) AS BALANCE) r
        UNION ALL SELECT * FROM (SELECT 100002 AS ACCOUNT_ID, DATE '2024-06-01' AS OPEN_DATE, 9800.0 AS BALANCE) r;
    """
    if df.empty:
        raise ValueError("DataFrame is empty — nothing to insert.")

    if not _VALID_IDENTIFIER.match(table_name):
        raise ValueError(
            f"table_name {table_name!r} is not a valid Teradata identifier "
            "(must start with a letter, contain only letters/digits/underscores, max 30 chars)."
        )

    columns = [_sanitize_column_name(col) for col in df.columns]
    col_list = ", ".join(columns)
    if len(set(columns)) < len(columns):
        raise ValueError(f"Column names collide after sanitisation: {columns}")

    # Format column by column: df.values would turn integers into floats when
    # the frame mixes both, which corrupts IDs above 2**53.
    sql_types = [_sql_type(df.iloc[:, i]) for i in range(len(columns))]
    literals = [
        [_format_value(value, str(df.iloc[:, i].dtype), sql_type) for value in df.iloc[:, i]]
        for i, sql_type in enumerate(sql_types)
    ]
    rows = list(zip(*literals, strict=True))

    if batch:
        body = "\nUNION ALL ".join(
            "SELECT * FROM (SELECT "
            + ", ".join(
                f"CAST({value} AS {sql_type}) AS {name}" if i == 0 or value == "NULL" else f"{value} AS {name}"
                for value, sql_type, name in zip(row, sql_types, columns, strict=True)
            )
            + ") r"
            for i, row in enumerate(rows)
        )
        sql = f"INSERT INTO {table_name}\n    ({col_list})\n{body};"
    else:
        header = f"INSERT INTO {table_name} ({col_list}) VALUES"
        sql = "\n".join(f"{header} ({', '.join(row)});" for row in rows)

    if verbose:
        logger.info(
            "Generated INSERT SQL for '%s' (%d row%s):\n%s",
            table_name,
            len(df),
            "s" if len(df) != 1 else "",
            sql,
        )

    return sql


# Extra cases for: pytest --doctest-modules
__test__ = {
    "values": """
    The first row is typed for the longest value, even when it is empty itself:

    >>> print(df2insert(pd.DataFrame({"NAME": [None, "Al", "O'Neil-Smith"]}), "vt"))
    INSERT INTO vt
        (NAME)
    SELECT * FROM (SELECT CAST(NULL AS VARCHAR(12)) AS NAME) r
    UNION ALL SELECT * FROM (SELECT 'Al' AS NAME) r
    UNION ALL SELECT * FROM (SELECT 'O''Neil-Smith' AS NAME) r;

    A missing value keeps the type of its column:

    >>> print(df2insert(pd.DataFrame({"D": pd.to_datetime(["2026-01-02 10:30", None])}), "vt"))
    INSERT INTO vt
        (D)
    SELECT * FROM (SELECT CAST(TIMESTAMP '2026-01-02 10:30:00' AS TIMESTAMP(0)) AS D) r
    UNION ALL SELECT * FROM (SELECT CAST(NULL AS TIMESTAMP(0)) AS D) r;

    A large ID beside a float keeps every digit:

    >>> df2insert(pd.DataFrame({"ID": [9007199254740993], "RATE": [0.5]}), "vt", batch=False)
    'INSERT INTO vt (ID, RATE) VALUES (9007199254740993, 0.5);'

    One time of day makes the whole column a timestamp:

    >>> opened = pd.to_datetime(["2026-01-02 00:00", "2026-01-03 10:30"])
    >>> print(df2insert(pd.DataFrame({"D": opened}), "vt", batch=False))
    INSERT INTO vt (D) VALUES (TIMESTAMP '2026-01-02 00:00:00');
    INSERT INTO vt (D) VALUES (TIMESTAMP '2026-01-03 10:30:00');

    >>> df2insert(pd.DataFrame({"X": [float("inf")]}), "vt")
    Traceback (most recent call last):
    ...
    ValueError: Teradata FLOAT cannot store infinity.
    >>> df2insert(pd.DataFrame({"a b": [1], "a_b": [2]}), "vt")
    Traceback (most recent call last):
    ...
    ValueError: Column names collide after sanitisation: ['A_B', 'A_B']
    """,
}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    # fmt: off
    df = pd.DataFrame({
        "email_encrt_txt": ["A1B2C3D4E5F6", "B2C3D4E5F6A1"],
        "account_id":      [100001, 100002],
        "open_date":       pd.to_datetime(["2023-01-15", "2024-06-01"]),
        "balance":         [1250.75, 9800.00],
        "is_active":       [True, False],
    })
    # fmt: on

    logger.info("-- Batch (UNION ALL SELECT):")
    sql_batch = df2insert(df, "vt_accounts", batch=True, verbose=True)

    logger.info("\n-- Individual INSERTs:")
    sql_individual = df2insert(df, "vt_accounts", batch=False, verbose=True)
