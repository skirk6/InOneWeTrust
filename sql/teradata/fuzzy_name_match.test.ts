/**
 * Runs fuzzy_name_match.sql on invented names in DuckDB, with stand-ins for
 * the Teradata functions DuckDB lacks. It checks the matching logic; it does
 * not prove the query runs on Teradata.
 *
 *     pip install duckdb-cli
 *     bun test ./sql
 */
import { expect, test } from "bun:test";

// SOUNDEX is the standard four-character code: vowels separate repeats, H and W do not.
const TERADATA_FUNCTIONS = String.raw`
CREATE MACRO oreplace(s, a, b) AS replace(s, a, b);
CREATE MACRO regexp_substr(s, p) AS regexp_extract(s, p);
CREATE MACRO digits(s) AS translate(regexp_replace(s, '[^A-Z]', '', 'g'), 'AEIOUYBFPVCGJKQSXZDTLMNRHW', '000000111122222222334556');
CREATE MACRO squeeze(s) AS regexp_replace(digits(s), '(0)0+|(1)1+|(2)2+|(3)3+|(4)4+|(5)5+|(6)6+', '\1\2\3\4\5\6\7', 'g');
CREATE MACRO soundex(s) AS CASE WHEN s <> '' THEN
    rpad(left(left(s, 1) || replace(substr(squeeze(s), 2), '0', ''), 4), 4, '0') END;
`;

type Case = [upstream: string, first: string, middle: string | null, last: string, score: number | null];

const CASES: Case[] = [
  ["JOHN SMITH", "John", null, "Smith", 100],
  ["SMITH, JOHN", "John", null, "Smith", 100],
  ["SMITH JR, JOHN", "John", null, "Smith", 100],
  ["JOHN SMITH JR", "John", null, "Smith", 100],
  ["JOHN SMITH, JR.", "John", null, "Smith", 100],
  ["JOHN SMITH", "John", null, "Smith Jr.", 100],
  ["Dr. JOHN SMITH", "John", null, "Smith", 100],
  ["JOHN    SMITH", "John", null, "Smith", 100],
  ["MARY JONES-SMITH", "Mary", null, "Jones-Smith", 100],
  ["MARY JONES SMITH", "Mary", null, "Jones-Smith", 100],
  ["ANA DE LA CRUZ", "Ana", null, "De La Cruz", 100],
  ["SEAN OBRIEN", "Sean", null, "O'Brien", 100],
  ["JOHN PAUL SMITH", "John", "Paul", "Smith", 100],
  ["JOHN PAUL SMITH", "John", null, "Smith", 90],
  ["JON SMITH", "John", null, "Smith", 85],
  ["JOHN SMYTH", "John", null, "Smith", 80],
  ["MARY SMITH", "John", null, "Smith", 70],
  ["JOHN SMITH", "Peter", null, "Garcia", null],
  ["", "", null, "", null],
];

const quote = (s: string | null) => (s === null ? "NULL" : `'${s.replaceAll("'", "''")}'`);
const values = (rows: string[]) => rows.map((r) => `(${r})`).join(", ");

const query = await Bun.file(`${import.meta.dir}/fuzzy_name_match.sql`).text();
const script = `${TERADATA_FUNCTIONS}
CREATE TABLE upstream_watchlist (SUBJECT_ID INTEGER, FULL_NAME VARCHAR);
INSERT INTO upstream_watchlist VALUES ${values(CASES.map((c, i) => `${i}, ${quote(c[0])}`))};
CREATE TABLE customer_table (CUSTOMER_ID INTEGER, FIRST_NAME VARCHAR, MIDDLE_NAME VARCHAR, LAST_NAME VARCHAR);
INSERT INTO customer_table VALUES ${values(CASES.map((c, i) => `${i}, ${quote(c[1])}, ${quote(c[2])}, ${quote(c[3])}`))};
${query}`;

const duckdb = Bun.which("duckdb") ? ["duckdb"] : ["uvx", "-q", "--from", "duckdb-cli", "duckdb"];
const run = Bun.spawnSync([...duckdb, "-json"], { stdin: Buffer.from(script), env: { ...process.env, AI_AGENT: undefined } });
if (run.exitCode !== 0 || run.stderr.length > 0) throw new Error(run.stderr.toString() || run.stdout.toString());
const rows: { SUBJECT_ID: number; CUSTOMER_ID: number; match_pct: number }[] = JSON.parse(run.stdout.toString());

// Every name is scored against every customer; each case reads its own pair.
CASES.forEach(([upstream, first, middle, last, score], i) => {
  test(`"${upstream}" against ${[first, middle, last].filter(Boolean).join(" ") || "a blank name"}: ${score}`, () => {
    const pair = rows.find((r) => r.SUBJECT_ID === i && r.CUSTOMER_ID === i);
    expect(pair?.match_pct ?? null).toBe(score);
  });
});
