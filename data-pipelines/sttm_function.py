#!/usr/bin/env python3
"""
Created on Tue Jul 29 06:22:00 2025

@author: skirk

Requirements:
    pip install pandas sqlglot
"""

import re

import pandas as pd
import sqlglot
from sqlglot import exp

COLUMNS = ["Database", "Table", "Column", "SQL", "Filename"]

# A name that may contain {placeholders}, such as ORDERS, {db} or STG_{env}.
_NAME = r"(?:\w|\{[^{}]*\})+"
_PLACEHOLDER = re.compile(
    rf'''"[^"\n]*"                                       # already a quoted name
    | (?P<path>{_NAME}(?:\.{_NAME})+)                    # {{db}}.ORDERS
    | (?P<lead>\b(?:FROM|JOIN)\s+)(?P<table>{_NAME})(?![\w.{{])  # FROM {{table}}
    | (?P<select>\bSELECT\s+)(?P<cols>\{{[^{{}}]*\}})(?=\s+FROM\b)
    | \{{[^{{}}]*\}} | %\(\w+\)s | %s                    # any other value
    ''',
    re.IGNORECASE | re.VERBOSE,
)


def _fill_placeholder(match: re.Match[str]) -> str:
    """Quote a placeholder that stands for a name, so it is reported; turn any other into 0."""
    text = match.group()
    if text.startswith('"') or not re.search(r"[{%]", text):
        return text
    if match["path"]:
        return ".".join(f'"{part}"' if "{" in part else part for part in re.findall(_NAME, text))
    if match["table"]:
        return f'{match["lead"]}"{match["table"]}"'
    if match["cols"]:
        return f'{match["select"]}"{match["cols"]}"'
    return "0"


def _is_source(table: exp.Table) -> bool:
    """A CTE or volatile table has no database; a {placeholder} table may well have one."""
    return bool(table.db) or "{" in table.name


def extract_sttm(script_text: str, filename: str | None = None) -> pd.DataFrame:
    """
    Scans embedded SQL in a Python script and returns a deduplicated,
    sorted DataFrame showing source-to-target lineage:
    [Database, Table, Column], optionally including SQL and filename.

    An empty DataFrame means no lineage was found. Errors are raised, so a
    failed parse is never mistaken for a script with no lineage.

    Each column is matched to its own table through the table name or alias.
    A column that could belong to more than one table (no prefix in a join) is
    listed with a blank Database and Table. A database, table or whole column
    list filled in by the script keeps its placeholder, such as {db}; other
    placeholders are treated as constants. Only columns in the SELECT list
    are reported, not ones used only in WHERE or ON.

    Args:
        script_text (str): Full Python code (as a string).
        filename (str, optional): Name of the script for reference in results.

    Returns:
        pd.DataFrame: Structured STTM mappings from all detected SQL blocks.

    Example Usage:
        >>> code = "query = 'SELECT t.ORDER_ID FROM SALES_DB.ORDERS t'"
        >>> df = extract_sttm(code, filename="report.py")
        >>> df[["Database", "Table", "Column", "Filename"]].values.tolist()
        [['SALES_DB', 'ORDERS', 'ORDER_ID', 'report.py']]

        >>> join = "'SELECT a.ID, SUM(b.AMT) AS TOTAL, NOTE FROM DB1.T1 a JOIN DB2.T2 b ON a.ID = b.ID'"
        >>> extract_sttm(join)[["Database", "Table", "Column"]].values.tolist()
        [['', '', 'NOTE'], ['DB1', 'T1', 'ID'], ['DB2', 'T2', 'AMT']]

        SQL with no database-qualified table gives an empty result:

        >>> extract_sttm("query = 'SELECT a FROM b'").shape
        (0, 5)

        Bad input raises:

        >>> extract_sttm(None)
        Traceback (most recent call last):
        ...
        TypeError: expected string or bytes-like object, got 'NoneType'
    """

    def extract_sql_blocks(script: str) -> list[str]:
        """
        Identifies SQL queries inside quoted Python strings.

        Args:
            script (str): Raw Python code.

        Returns:
            list: List of candidate SQL query strings.
        """
        # Group 1 is the Python quote. Only that is removed, so SQL ending in 'X' keeps its own quote.
        string_blocks = re.findall(r"(\"\"\"|'''|\"|')(.*?)\1", script, re.DOTALL)
        sql_candidates = []
        for _, block in string_blocks:
            stripped = block.strip()
            if re.search(r"\bSELECT\b", stripped, re.IGNORECASE) and re.search(r"\bFROM\b", stripped, re.IGNORECASE):
                sql_candidates.append(stripped)
        return sql_candidates

    def extract_select(select: exp.Select) -> list[tuple[str, str, str]]:
        """Return (database, table, column) for one SELECT, leaving nested SELECTs to their own call."""
        tables = [t for t in select.find_all(exp.Table) if t.parent_select is select]
        subqueries = [
            s for s in select.find_all(exp.Subquery)
            if s.parent_select is select and isinstance(s.parent, (exp.From, exp.Join))
        ]
        if not any(_is_source(t) for t in tables):
            return []

        by_name = {name.upper(): t for t in tables for name in (t.name, t.alias) if name}
        local_names = {s.alias.upper() for s in subqueries}
        found = []
        for item in select.expressions:
            if isinstance(item, exp.Star):
                found += [(t.db, t.name, "*") for t in tables if _is_source(t)]
                continue
            for col in item.find_all(exp.Column):
                if col.parent_select is not select or col.table.upper() in local_names:
                    continue
                if col.table:
                    table = by_name.get(col.table.upper())
                else:
                    table = tables[0] if len(tables) + len(subqueries) == 1 else None
                if table is None:
                    found.append(("", "", col.name))
                elif _is_source(table):
                    found.append((table.db, table.name, col.name))
        return found

    def extract_sttm_from_sql(sql_text: str) -> pd.DataFrame:
        """
        Parses one SQL query string for source lineage.

        Args:
            sql_text (str): SQL code.

        Returns:
            pd.DataFrame: Extracted mappings from the query.
        """
        try:
            statements = sqlglot.parse(_PLACEHOLDER.sub(_fill_placeholder, sql_text), read="teradata")
        except sqlglot.errors.SqlglotError as exc:
            # Ordinary prose can contain "select" and "from"; SQL lists a DB.TABLE after FROM.
            qualified = r'\b(?:FROM|JOIN)\s+[\w"{}]+\.["\w{]|\bFROM\b.*,\s*[\w"{}]{2,}\.["\w{}]{2,}'
            if not re.search(qualified, sql_text, re.IGNORECASE | re.DOTALL):
                return pd.DataFrame(columns=COLUMNS)
            start = " ".join(sql_text.split())[:80]
            raise ValueError(f"Could not parse SQL in {filename or 'inline'}: {start}") from exc

        data = []
        for statement in statements:
            for select in statement.find_all(exp.Select) if statement else ():
                for db, tbl, col in extract_select(select):
                    data.append({
                        "Database": db,
                        "Table": tbl,
                        "Column": col,
                        "SQL": sql_text,
                        "Filename": filename if filename else "inline"
                    })

        return pd.DataFrame(data, columns=COLUMNS)

    all_frames = [extract_sttm_from_sql(sql) for sql in extract_sql_blocks(script_text)]
    if not all_frames:
        return pd.DataFrame(columns=COLUMNS)

    return (
        pd.concat(all_frames, ignore_index=True)
        .drop_duplicates()
        .sort_values(by=["Database", "Table", "Column"])
        .reset_index(drop=True)
    )


# Extra cases for: pytest --doctest-modules
__test__ = {
    "lineage": """
    >>> def lineage(sql):
    ...     df = extract_sttm("q = '" + sql + "'", filename="job.py")
    ...     return [".".join(row) for row in df[["Database", "Table", "Column"]].values.tolist()]

    Columns inside functions, comma joins and CAST:

    >>> lineage("SELECT COALESCE(a.X, b.Y) AS Z, CAST(a.D AS DATE) FROM DB1.T1 a, DB2.T2 b")
    ['DB1.T1.D', 'DB1.T1.X', 'DB2.T2.Y']

    A column with no prefix beside a volatile table could come from either:

    >>> lineage("SELECT NOTE FROM DB1.T1 a JOIN vt_stage v ON a.ID = v.ID")
    ['..NOTE']

    CTEs, unions and subqueries trace back to the real tables:

    >>> lineage("WITH c AS (SELECT ID FROM DB1.T1) SELECT c.ID FROM c UNION ALL SELECT KEY_ID FROM DB2.T2")
    ['DB1.T1.ID', 'DB2.T2.KEY_ID']
    >>> lineage("SELECT s.ID, t.* FROM (SELECT ID FROM DB1.T1) s JOIN DB2.T2 t ON s.ID = t.ID")
    ['DB1.T1.ID', 'DB2.T2.*']

    Teradata syntax and script placeholders:

    >>> lineage("SELECT TOP 5 t.ID FROM DB1.T1 t WHERE t.D > {start} AND t.R = %s AND t.S = ? "
    ...         "QUALIFY ROW_NUMBER() OVER (PARTITION BY t.ID ORDER BY t.D) = 1")
    ['DB1.T1.ID']

    SQL that ends in a quoted value:

    >>> extract_sttm('q = "SELECT t.ID FROM DB1.T1 t WHERE t.S = \\'X\\'"')["Column"].tolist()
    ['ID']

    Names filled in by the script are reported as they are written:

    >>> lineage("SELECT t.ID FROM {db}.ORDERS t WHERE t.D > {start}")
    ['{db}.ORDERS.ID']
    >>> lineage("SELECT t.ID FROM DB1.{tbl} t JOIN STG_{env}.T2 u ON t.ID = u.ID")
    ['DB1.{tbl}.ID']
    >>> lineage("SELECT {cols} FROM {table}")
    ['.{table}.{cols}']

    Quoted names, and a comma join that starts with a volatile table:

    >>> lineage('SELECT ID FROM "DB1"."T1"')
    ['DB1.T1.ID']
    >>> lineage("SELECT v.B, t.A FROM vt_x v, DB1.T1 t")
    ['DB1.T1.A']

    Prose is ignored, and SQL that does not parse is named:

    >>> lineage("Select a file from the list, e.g. the newest (or none.")
    []

    >>> lineage("Select the rows you want from the list.")
    []
    >>> lineage("SELECT (a FROM DB1.T1 WHERE")
    Traceback (most recent call last):
    ...
    ValueError: Could not parse SQL in job.py: SELECT (a FROM DB1.T1 WHERE
    """,
}
