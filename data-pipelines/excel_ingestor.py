"""
excel_ingestor.py
-----------------
Loads an Excel sheet into a pandas DataFrame with automatic column-name
sanitisation and optional numeric cleaning — strips currency symbols,
thousand-separator commas, accounting-style negatives, percentage signs,
and Excel blanks in one pass.

Requirements
------------
    pip install pandas openpyxl

Logging
-------
This module uses Python's standard logging system under the logger name
``excel_ingestor``. The load summary (verbose=True) is emitted at INFO
level; warnings are emitted at WARNING level.

By default (no logging configured by the caller) these messages are
silently absorbed — standard library behaviour for a module logger.
Configure logging in your application to see them:

    import logging
    logging.basicConfig(level=logging.INFO)   # see full summary + warnings
    logging.getLogger("excel_ingestor").setLevel(logging.WARNING)  # warnings only

The CLI entry point configures its own minimal handler automatically.

Quick Start
-----------
Simplest use — first sheet, all defaults on:

    from excel_ingestor import ingest_excel

    df = ingest_excel("data.xlsx")

Load a named sheet, suppress the summary log:

    df = ingest_excel("report.xlsx", sheet_name="Summary", verbose=False)

Clean only specific numeric columns (skip auto-detection):

    df = ingest_excel(
        "transactions.xlsx",
        sheet_name="Q1",
        numeric_cols=["amount", "balance", "fee"],
    )

Header is on row 3 (0-indexed = 2) with a subtitle row right below it:

    df = ingest_excel("export.xlsx", header_row=2, skip_rows=[3])

Force certain columns to a specific dtype before any cleaning runs:

    df = ingest_excel(
        "accounts.xlsx",
        dtype_map={"account_id": str, "zip_code": str},
    )

List all sheets in a workbook before deciding which to load:

    import pandas as pd
    print(pd.ExcelFile("data.xlsx").sheet_names)

Run from the command line (prints first 10 rows):

    python excel_ingestor.py data.xlsx
    python excel_ingestor.py data.xlsx "Sheet2"
    python excel_ingestor.py --help

Author : In One We Trust (https://www.inonewetrust.com)
GitHub : https://github.com/skirk6/InOneWeTrust
"""

import logging
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, NoReturn

import numpy as np
import pandas as pd

# Module-level logger — callers configure handlers and level; this module
# never touches the root logger or calls basicConfig itself.
logger = logging.getLogger(__name__)

# Public API surface — internal helpers are excluded from wildcard imports.
__all__ = ["ingest_excel"]


# ──────────────────────────────────────────────
# Core Ingestion Function
# ──────────────────────────────────────────────

def ingest_excel(
    file_path: str,
    sheet_name: str | int = 0,
    header_row: int = 0,
    numeric_cols: list[str] | None = None,
    strip_currency: bool = True,
    strip_commas: bool = True,
    coerce_numeric: bool = True,
    dtype_map: dict[str, Any] | None = None,
    skip_rows: int | list[int] | None = None,
    verbose: bool = True,
) -> pd.DataFrame:
    """
    Load an Excel sheet into a cleaned pandas DataFrame.

    Parameters
    ----------
    file_path : str
        Absolute or relative path to the Excel file (.xlsx / .xls / .xlsm / .xlsb).
    sheet_name : str or int, optional
        Sheet name or zero-based index to load. Default: first sheet (0).
    header_row : int, optional
        Row index (0-based) to use as column headers. Default: 0.
    numeric_cols : list of str, optional
        Specific columns to clean as numbers; values that will not convert
        become NaN and are counted in a warning. None = auto-detect: a text
        column is converted only when every value in it is a number, so codes
        and IDs (leading zeros, 16+ digits) stay as text.
    strip_currency : bool, optional
        Remove $, £, €, ¥ before numeric conversion. Default: True.
    strip_commas : bool, optional
        Remove thousand-separator commas (e.g. 1,234 → 1234). Default: True.
    coerce_numeric : bool, optional
        Convert the numeric columns (see numeric_cols). Default: True.
    dtype_map : dict of {str: Any}, optional
        Column-to-dtype map forwarded directly to pd.read_excel (e.g. ``{"id": str}``).
        Auto-detection never changes a column listed here.
    skip_rows : int or list of int, optional
        Row(s) to skip after the header row (forwarded to pd.read_excel skiprows).
    verbose : bool, optional
        Emit a load-summary report via logger.info(). Default: True.

    Returns
    -------
    pd.DataFrame
        Cleaned DataFrame ready for analysis or export.

    Raises
    ------
    FileNotFoundError
        file_path does not exist on disk.
    ValueError
        File extension is not a recognised Excel format.
    KeyError
        sheet_name is not found in the workbook.
    RuntimeError
        Unexpected error from pandas or openpyxl.

    Examples
    --------
    # 1 — Simplest use: load the first sheet with all defaults
    df = ingest_excel("sales_data.xlsx")

    # 2 — Named sheet, only clean specific columns, suppress the summary
    df = ingest_excel(
        "q1_report.xlsx",
        sheet_name="March",
        numeric_cols=["revenue", "expenses", "net"],
        verbose=False,
    )

    # 3 — Header on row 3, skip the subtitle row beneath it, force ID to string
    df = ingest_excel(
        "bank_export.xlsx",
        header_row=2,
        skip_rows=[3],
        dtype_map={"account_id": str},
    )

    # 4 — Turn off all automatic cleaning and handle types yourself
    df = ingest_excel(
        "raw_data.xlsx",
        coerce_numeric=False,
        verbose=False,
    )
    """

    path = Path(file_path)

    # ── 1. Validate file path ──────────────────
    if not path.exists():
        raise FileNotFoundError(
            f"[ingest_excel] File not found: '{file_path}'\n"
            "Check the path and try again."
        )

    if path.suffix.lower() not in (".xlsx", ".xls", ".xlsm", ".xlsb"):
        raise ValueError(
            f"[ingest_excel] Unsupported file type: '{path.suffix}'. "
            "Expected .xlsx, .xls, .xlsm, or .xlsb."
        )

    # ── 2. Load workbook ───────────────────────
    try:
        df = pd.read_excel(
            file_path,
            sheet_name=sheet_name,
            header=header_row,
            skiprows=skip_rows,
            # Read cells as they are; by default pandas turns the text "000121" into 121.
            dtype=defaultdict(lambda: object, dtype_map or {}),
        ).infer_objects()
    except Exception as exc:  # noqa: BLE001 -- _handle_read_error always re-raises
        _handle_read_error(exc, path, sheet_name)

    if df.empty:
        logger.warning("Sheet '%s' loaded but contains no data.", sheet_name)
        return df

    # ── 3. Sanitise column names ───────────────
    clean_names = _clean_column_names(df.columns)
    typed_cols = {clean for raw, clean in zip(df.columns, clean_names, strict=True) if raw in (dtype_map or {})}
    df.columns = clean_names

    # ── 4. Number cleaning ─────────────────────
    if coerce_numeric:
        target_cols = _resolve_target_cols(df, numeric_cols, typed_cols, strip_currency, strip_commas)
        for col in target_cols:
            text = _strip_number_formatting(df[col], strip_currency, strip_commas)
            numbers = pd.to_numeric(text, errors="coerce")
            lost = int((text.notna() & numbers.isna()).sum())
            if lost:
                logger.warning("Column '%s': %d value(s) are not numbers and became NaN.", col, lost)
            df[col] = numbers

    # ── 5. Verbose summary ─────────────────────
    if verbose:
        _log_summary(df, path, sheet_name)

    return df


# ──────────────────────────────────────────────
# Helper: Column Name Sanitiser
# ──────────────────────────────────────────────

def _clean_column_names(columns: pd.Index) -> list[str]:
    """Lowercase, strip whitespace, replace special characters with underscores, and deduplicate collisions.

    First occurrence keeps its name; collisions are suffixed _1, _2, …
    """
    seen: dict[str, int] = {}
    result: list[str] = []
    for col in columns:
        name = str(col).strip().lower()
        name = re.sub(r"[^\w]+", "_", name).strip("_") or "unnamed"
        base = name
        while name in seen:
            seen[base] += 1
            name = f"{base}_{seen[base]}"
        seen[name] = 0
        result.append(name)
    return result


# ──────────────────────────────────────────────
# Helper: Resolve Which Columns to Clean
# ──────────────────────────────────────────────

def _resolve_target_cols(
    df: pd.DataFrame,
    numeric_cols: list[str] | None,
    typed_cols: set[str],
    strip_currency: bool,
    strip_commas: bool,
) -> list[str]:
    """Return the caller-supplied column list (validated) or auto-detect the numeric text columns.

    Auto-detection strips number formatting first, so accounting negatives, percentages, and
    mixed-currency values are caught — not just bare digits. A column qualifies only when every
    value converts and none looks like an identifier, so converting it cannot lose data.
    """
    if numeric_cols is not None:
        missing = [c for c in numeric_cols if c not in df.columns]
        if missing:
            logger.warning(
                "numeric_cols references columns not in sheet: %s. Available: %s",
                ", ".join(missing),
                ", ".join(df.columns),
            )
        return [c for c in numeric_cols if c in df.columns]

    candidates = []
    for col in df.columns:
        # Text is object dtype in pandas 2 and str dtype in pandas 3.
        is_text = df[col].dtype == object or isinstance(df[col].dtype, pd.StringDtype)
        if not is_text or col in typed_cols:
            continue
        text = _strip_number_formatting(df[col], strip_currency, strip_commas).dropna()
        if text.empty or text.str.match(_IDENTIFIER).any():
            continue
        converts = pd.to_numeric(text, errors="coerce").notna()
        if converts.all():
            candidates.append(col)
        elif converts.mean() > 0.5:
            logger.warning(
                "Column '%s' left as text: %d of %d values are not numbers. List it in numeric_cols to convert it.",
                col, int((~converts).sum()), len(text),
            )
    return candidates


# ──────────────────────────────────────────────
# Helper: Strip Number Formatting
# ──────────────────────────────────────────────

# Leading zeros vanish in a number, a float cannot hold every 16+ digit value, and 12E4 may be a code.
_IDENTIFIER = re.compile(r"[+-]?0\d|(?:\D*\d){16}|.*\de", re.IGNORECASE)
_BLANKS = ("", "-", "nan", "none", "n/a", "<na>")


def _strip_number_formatting(
    series: pd.Series,
    strip_currency: bool,
    strip_commas: bool,
) -> pd.Series:
    """Return the values as bare number text, blanks as NaN. Handles accounting negatives: (1,234) → -1234."""
    s = series.astype(str).str.strip()

    # Accounting-style negatives: (1,234.56) → -1234.56
    s = s.str.replace(r"^\((.+)\)$", r"-\1", regex=True)

    if strip_currency:
        s = s.str.replace(r"[$£€¥]", "", regex=True)

    # Drop a trailing percent sign and the space after a sign or currency symbol.
    # A space between digits stays, so "10 20" is not read as 1020.
    s = s.str.replace(r"\s*%$", "", regex=True).str.strip()
    s = s.str.replace(r"^([+-])\s+", r"\1", regex=True)

    # Commas go only when they group thousands, so "1,5" is not read as 15.
    if strip_commas:
        grouped = s.str.match(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d*)?$")
        s = s.mask(grouped, s.str.replace(",", "", regex=False))

    # Normalise Excel-style blank representations to NaN
    return s.mask(s.str.lower().isin(_BLANKS), np.nan)


# ──────────────────────────────────────────────
# Helper: Load Summary Logger
# ──────────────────────────────────────────────

def _log_summary(df: pd.DataFrame, path: Path, sheet_name: str | int) -> None:
    """Build the full load-summary report as a single string and emit it at INFO level."""
    total_nulls = int(df.isnull().sum().sum())
    null_cols = df.columns[df.isnull().any()].tolist()

    lines = [
        "=" * 56,
        "  Excel Ingestor — Load Summary",
        "=" * 56,
        f"  File    : {path.name}",
        f"  Sheet   : {sheet_name}",
        f"  Rows    : {len(df):,}",
        f"  Columns : {len(df.columns):,}",
    ]

    null_line = f"  Nulls   : {total_nulls:,} total"
    if null_cols:
        null_line += f"  →  {null_cols}"
    lines.append(null_line)

    lines.append("-" * 56)
    lines.append("  Column dtypes:")
    for col, dtype in df.dtypes.items():
        null_count = int(df[col].isnull().sum())
        flag = f"  ⚠ {null_count} null(s)" if null_count else ""
        # Truncate long column names to keep the summary table readable
        col_display = col if len(col) <= 30 else col[:27] + "..."
        lines.append(f"    {col_display:<30} {dtype!s:<10}{flag}")
    lines.append("=" * 56)

    logger.info("\n".join(lines))


# ──────────────────────────────────────────────
# Helper: Error Handler
# ──────────────────────────────────────────────

def _handle_read_error(exc: Exception, path: Path, sheet_name: str | int) -> NoReturn:
    """Translate pandas / openpyxl exceptions into more actionable errors and always re-raise."""
    msg = str(exc)
    if "Worksheet" in msg or "sheet" in msg.lower():
        raise KeyError(
            f"[ingest_excel] Sheet '{sheet_name}' not found in '{path.name}'.\n"
            "Tip: use pd.ExcelFile(path).sheet_names to list all available sheets."
        ) from exc
    raise RuntimeError(
        f"[ingest_excel] Failed to read '{path.name}': {msg}"
    ) from exc


# ──────────────────────────────────────────────
# CLI Entry Point
# ──────────────────────────────────────────────

_HELP = """
excel_ingestor.py — Command-line usage
---------------------------------------
Load an Excel file and preview the first 10 rows.

Usage:
    python excel_ingestor.py <file>                  Load first sheet
    python excel_ingestor.py <file> <sheet>          Load a named sheet or index
    python excel_ingestor.py --help                  Show this message

Arguments:
    file    Path to the Excel file (.xlsx, .xls, .xlsm, .xlsb)
    sheet   Sheet name (e.g. "Summary") or zero-based index (e.g. 2)
            Defaults to the first sheet if omitted.

Examples:
    python excel_ingestor.py data.xlsx
    python excel_ingestor.py report.xlsx "Q1 Results"
    python excel_ingestor.py export.xlsx 2

Notes:
    - All numeric cleaning options are ON by default (currency, commas, etc.)
    - Column names are auto-sanitised to lowercase with underscores
    - The load summary (shape, dtypes, nulls) prints before the preview
    - To use as a module instead:  from excel_ingestor import ingest_excel
""".strip()


# Extra cases for: pytest --doctest-modules
__test__ = {
    "cleaning": r"""
    >>> import tempfile
    >>> handler = logging.StreamHandler(sys.stdout)
    >>> logger.addHandler(handler)
    >>> folder = tempfile.TemporaryDirectory()
    >>> def load(columns, **kwargs):
    ...     path = Path(folder.name) / "sheet.xlsx"
    ...     pd.DataFrame(columns).to_excel(path, index=False)
    ...     return ingest_excel(str(path), verbose=False, **kwargs)

    Leading zeros and 16-digit numbers are identifiers, so they stay text:

    >>> df = load({"Account ID": ["000121", "000122"], "Card": ["4000000000000001", "4000000000000002"]})
    >>> df.values.tolist()
    [['000121', '4000000000000001'], ['000122', '4000000000000002']]

    So do decimal commas, lists, signed codes and long decimals:

    >>> odd = {"A": ["1,5", "2,25"], "B": ["10 20", "30 40"], "C": ["+0121", "+0122"], "D": ["12E4", "13E4"]}
    >>> load({**odd, "E": ["12345678901234567.89", "1"]}).iloc[0].tolist()
    ['1,5', '10 20', '+0121', '12E4', '12345678901234567.89']

    Repeated headers never end up sharing a name:

    >>> _clean_column_names(["ID", "id", "id_1"])
    ['id', 'id_1', 'id_1_1']

    One code among numbers keeps the whole column as text:

    >>> load({"Ref Code": ["10", "20", "30", "AB-8"]})["ref_code"].tolist()
    Column 'ref_code' left as text: 1 of 4 values are not numbers. List it in numeric_cols to convert it.
    ['10', '20', '30', 'AB-8']

    Asking for the conversion says how many values it cost:

    >>> load({"Ref Code": ["10", "AB-8"]}, numeric_cols=["ref_code"])["ref_code"].tolist()
    Column 'ref_code': 1 value(s) are not numbers and became NaN.
    [10.0, nan]

    A column named in dtype_map is never converted:

    >>> load({"Branch No": ["12", "34"]}, dtype_map={"Branch No": str})["branch_no"].tolist()
    ['12', '34']

    Number, date and part-empty cells keep the types Excel gave them:

    >>> cells = {"N": [1, 2], "X": [1.5, None], "D": pd.to_datetime(["2026-01-02", "2026-01-03"])}
    >>> [dtype.kind for dtype in load(cells).dtypes]
    ['i', 'f', 'M']

    Formatted numbers still become numbers, and blanks become NaN:

    >>> load({"Amount": ["($1,001.50)", "$ 2,002", "-", "0.5", "- 7", "5 %"]})["amount"].tolist()
    [-1001.5, 2002.0, nan, 0.5, -7.0, 5.0]

    >>> folder.cleanup()
    >>> logger.removeHandler(handler)
    """,
}


if __name__ == "__main__":
    # Configure a clean handler for CLI use — no timestamp or level prefix,
    # just the message. Only affects runs via `python excel_ingestor.py`;
    # does not interfere with library callers' logging configuration.
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    args = sys.argv[1:]

    if not args or args[0] in ("--help", "-h", "help"):
        print(_HELP)
        sys.exit(0)

    path_arg = args[0]
    # sys.argv values are always str; convert digit strings to int sheet indices.
    sheet_arg: str | int = args[1] if len(args) > 1 else 0
    if isinstance(sheet_arg, str) and sheet_arg.isdigit():
        sheet_arg = int(sheet_arg)

    result = ingest_excel(path_arg, sheet_name=sheet_arg)
    print("\nFirst 10 rows:")
    print(result.head(10).to_string(index=False))
