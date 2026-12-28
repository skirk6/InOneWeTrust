import logging
import re
from collections.abc import Callable
from datetime import time
from math import ceil

import pandas as pd

logger = logging.getLogger(__name__)

_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_MAX_VARCHAR = 32000
_VALID_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,29}$")


def _sanitize_column_name(name: str) -> str:
    """Uppercase name and replace characters invalid in Teradata identifiers with underscores."""
    sanitized = re.sub(r"[^A-Za-z0-9_]", "_", str(name))
    if not sanitized:
        raise ValueError(f"Column name {name!r} reduces to an empty string after sanitisation.")
    if sanitized[0].isdigit():
        sanitized = f"_{sanitized}"
    return sanitized.upper()


def _infer_text_type(values: pd.Series, sample_size: int) -> str:
    """
    Pick a Teradata type that holds every value of a non-empty text column.

    The first `sample_size` values rule types out cheaply; a type is used only
    if the whole column converts to it. Digits with leading zeros and dates that
    are not ISO (YYYY-MM-DD) stay VARCHAR.
    """
    text = values.astype(str)

    def converts(parse: Callable[[pd.Series], pd.Series]) -> pd.Series | None:
        if parse(values.head(sample_size)).isna().any():
            return None
        parsed = parse(values)
        return None if parsed.isna().any() else parsed

    # Leading zeros vanish in a number, and a float cannot hold 18 digits.
    if not text.str.match(r"\s*[+-]?0\d|(?=.*\.)(?:\D*\d){18}").any():
        numbers = converts(lambda s: pd.to_numeric(s, errors="coerce"))
        if numbers is not None and not numbers.isin([float("inf"), float("-inf")]).any():
            if (numbers % 1 != 0).any():
                return "FLOAT"
            low, high = int(numbers.min()), int(numbers.max())
            if low >= _INT32_MIN and high <= _INT32_MAX:
                return "INTEGER"
            # Floats stop being exact at 2**53, so a longer ID held as float stays text.
            if low >= _INT64_MIN and high <= _INT64_MAX and "int" in str(numbers.dtype).lower():
                return "BIGINT"

    # ISO dates only: 01/02/2026 could be January or February, so it stays text.
    # So does any time not written HH:MM:SS, which Teradata may not load as TIMESTAMP(0).
    if text.str.match(r"\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}:\d{2})?$").all():
        dates = converts(lambda s: pd.to_datetime(s, errors="coerce", format="ISO8601"))
        if dates is not None:
            return "DATE" if (dates.dt.time == time(0, 0)).all() else "TIMESTAMP(0)"

    # VARCHAR — max length x 1.5, floor 10, ceiling 32000
    max_len = int(text.str.len().max())
    if max_len > _MAX_VARCHAR:
        raise ValueError(f"Column {values.name!r} holds a {max_len}-character value; the limit is {_MAX_VARCHAR}.")
    return f"VARCHAR({min(max(ceil(max_len * 1.5), 10), _MAX_VARCHAR)})"


def _infer_teradata_type(series: pd.Series, sample_size: int) -> str:
    """
    Map a pandas Series to a Teradata SQL type string.

    Text columns are tested for numbers and dates before falling back to VARCHAR.
    """
    dtype_str = str(series.dtype)

    if dtype_str in ("bool", "boolean"):
        return "BYTEINT"

    if dtype_str in ("int8", "int16", "int32", "Int8", "Int16", "Int32"):
        return "INTEGER"

    if dtype_str in ("int64", "Int64"):
        non_null = series.dropna()
        if non_null.empty or (non_null.min() >= _INT32_MIN and non_null.max() <= _INT32_MAX):
            return "INTEGER"
        return "BIGINT"

    if "float" in dtype_str.lower():
        return "FLOAT"

    if "datetime" in dtype_str:
        non_null = series.dropna()
        if non_null.empty or (non_null.dt.time == time(0, 0)).all():
            return "DATE"
        return "TIMESTAMP(0)"

    if dtype_str == "category":
        # The categories are the distinct values, so the full column is never materialised
        return _infer_teradata_type(pd.Series(series.cat.categories, name=series.name), sample_size)

    # Text is object dtype in pandas 2 and str dtype in pandas 3
    if dtype_str == "object" or isinstance(series.dtype, pd.StringDtype):
        non_null = series.dropna()
        if non_null.empty:
            return "VARCHAR(100)"
        return _infer_text_type(non_null, sample_size)

    return "VARCHAR(100)"


def df2table(
    df: pd.DataFrame,
    table_name: str,
    primary_index: str | list[str] | None = None,
    sample_size: int = 100,
    verbose: bool = False,
) -> str:
    """
    Generate a Teradata CREATE MULTISET VOLATILE TABLE DDL statement from a pandas DataFrame.

    Infers a Teradata type that holds every value in each column. Text columns are
    tested for numbers and dates before defaulting to VARCHAR.
    Column names are uppercased and sanitised for Teradata compatibility.

    Args:
        df:            Source DataFrame.
        table_name:    Valid Teradata identifier for the volatile table (no database prefix).
        primary_index: Column name (str) or list of column names for the PRIMARY INDEX
                       clause. Pass None to omit the clause entirely.
        sample_size:   Number of values tried first when testing a text column, so a
                       column of names is not parsed in full as numbers and dates.
        verbose:       If True, logs the generated DDL at INFO level.

    Returns:
        A SQL string ready to execute against a Teradata session.

    Raises:
        ValueError: If `df` is empty, `table_name` is not a valid Teradata identifier,
                    or two columns end up with the same name.
        TypeError:  If `primary_index` is not a str, list, or None.

    Example:
        >>> import pandas as pd
        >>> df = pd.DataFrame({
        ...     "email":      ["user@example.com", "other@example.com"],
        ...     "account_id": [100001, 100002],
        ...     "open_date":  pd.to_datetime(["2023-01-15", "2024-06-01"]),
        ... })
        >>> print(df2table(df, "vt_accounts", primary_index="account_id"))
        CREATE MULTISET VOLATILE TABLE vt_accounts
        (
            EMAIL       VARCHAR(26),
            ACCOUNT_ID  INTEGER,
            OPEN_DATE   DATE
        ) PRIMARY INDEX (ACCOUNT_ID)
        ON COMMIT PRESERVE ROWS;
    """
    if df.empty:
        raise ValueError("DataFrame is empty — cannot infer column types.")

    if not _VALID_IDENTIFIER.match(table_name):
        raise ValueError(
            f"table_name {table_name!r} is not a valid Teradata identifier "
            "(must start with a letter, contain only letters/digits/underscores, max 30 chars)."
        )

    names = [_sanitize_column_name(col) for col in df.columns]
    if len(set(names)) < len(names):
        raise ValueError(f"Column names collide after sanitisation: {names}")
    col_types = {name: _infer_teradata_type(df.iloc[:, i], sample_size) for i, name in enumerate(names)}

    max_col_len = max(len(c) for c in col_types)
    col_lines = [
        f"    {col:<{max_col_len}}  {td_type}"
        for col, td_type in col_types.items()
    ]
    columns_block = ",\n".join(col_lines)

    if primary_index is None:
        pi_clause = ""
    elif isinstance(primary_index, str):
        pi_clause = f" PRIMARY INDEX ({_sanitize_column_name(primary_index)})"
    elif isinstance(primary_index, list):
        pi_cols = ", ".join(_sanitize_column_name(c) for c in primary_index)
        pi_clause = f" PRIMARY INDEX ({pi_cols})"
    else:
        raise TypeError(
            f"primary_index must be a str, list of str, or None — got {type(primary_index).__name__!r}."
        )

    ddl = (
        f"CREATE MULTISET VOLATILE TABLE {table_name}\n"
        "(\n"
        f"{columns_block}\n"
        f"){pi_clause}\n"
        "ON COMMIT PRESERVE ROWS;"
    )

    if verbose:
        logger.info("Generated DDL for volatile table '%s':\n%s", table_name, ddl)

    return ddl


# Extra cases for: pytest --doctest-modules
__test__ = {
    "types": """
    >>> from datetime import date
    >>> def column_type(values, **kwargs):
    ...     return _infer_teradata_type(pd.Series(values, **kwargs), sample_size=100)

    Text is sized the same whichever dtype pandas gives it, from every row:

    >>> [column_type(["a" * 200, "b"], dtype=d) for d in (object, "string", None)]
    ['VARCHAR(300)', 'VARCHAR(300)', 'VARCHAR(300)']
    >>> column_type(["a"] * 100 + ["b" * 40])
    'VARCHAR(60)'
    >>> column_type(["ab", "abcdefghij"], dtype="category")
    'VARCHAR(15)'

    A number type is used only when every value is a number and none loses digits:

    >>> [column_type(v) for v in (["1", "2"], ["1.5", "2"], ["3000000000", "1"])]
    ['INTEGER', 'FLOAT', 'BIGINT']
    >>> [column_type(v) for v in (["000121", "000122"], ["1"] * 9 + ["AB-8"], ["9" * 20, "1"])]
    ['VARCHAR(10)', 'VARCHAR(10)', 'VARCHAR(30)']

    >>> [column_type(v) for v in (["+0121", "+0122"], [" 000121", "5"], ["1234567890123.456789"])]
    ['VARCHAR(10)', 'VARCHAR(11)', 'VARCHAR(30)']

    A time zone offset stays text, including two offsets across a clock change:

    >>> column_type(["2026-01-01T10:00:00-05:00", "2026-07-01T10:00:00-04:00"])
    'VARCHAR(38)'

    Only ISO dates are read as dates, because 01/02/2026 is ambiguous:

    >>> [column_type(v) for v in (["2026-01-02", "2026-01-03"], [date(2026, 1, 2), None])]
    ['DATE', 'DATE']
    >>> column_type(["2026-01-02 10:30:00", "2026-01-03 00:00:00"])
    'TIMESTAMP(0)'
    >>> column_type(["01/02/2026", "01/03/2026"])
    'VARCHAR(15)'

    >>> df2table(pd.DataFrame({"a b": [1], "a_b": [2]}), "vt")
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

    df2table(df, "vt_accounts", primary_index="account_id", verbose=True)
