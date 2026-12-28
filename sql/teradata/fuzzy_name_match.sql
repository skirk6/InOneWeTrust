-- =============================================================================
-- fuzzy_name_match.sql
-- Fuzzy name matching: upstream FULL_NAME vs target FIRST / MIDDLE / LAST NAME
--
-- Use case: Given a watchlist or upstream feed of full names, identify potential
-- matches in a customer table where names may differ due to misspellings,
-- nicknames, missing middle names, or data entry inconsistencies.
--
-- Matching approach (no TD_SIMILARITY license required):
--   1. Normalize both sides  -- UPPER, strip punctuation, titles and suffixes,
--                               put "LAST, FIRST" in order, collapse spaces
--   2. Token extraction      -- first / last words of each name
--   3. Score each pair       -- exact match > phonetic (SOUNDEX) fallback
--   4. Filter early          -- discard pairs below threshold inside scored CTE
--
-- Score guide:
--   100  Exact normalized full name match
--   100  First + last name exact (upstream name has no middle name)
--    90  First + last name exact (upstream has a middle name — not verified)
--    85  Last name exact  +  first name SOUNDEX (phonetic) match
--    80  Last name SOUNDEX match  +  first name exact
--    70  Last name, or its final word, exact only (weakest retained match —
--        possible name change)
--     0  No meaningful match — excluded by threshold
--
-- SOUNDEX: Teradata built-in phonetic algorithm. Converts a name to a 4-char
-- code based on sound, not spelling (e.g. SMITH and SMYTH both return S530).
-- Useful for catching misspellings and variant spellings of English names.
-- Not reliable for non-English names.
--
-- Threshold: 70 (adjust in the WHERE clause at the bottom of scored CTE)
--
-- Performance note: The CROSS JOIN in scored is intentional — every upstream
-- name must be compared to every customer. For large customer tables, run
-- EXPLAIN before production use; look for "product join" in the plan and review
-- the estimated spool row count for the scored step.
--
-- Compound surnames: hyphens become spaces on both sides, and the whole customer
-- surname is compared with the end of the upstream name, so JONES-SMITH matches
-- JONES SMITH, and DE LA CRUZ matches as one surname.
--
-- Titles and suffixes: only the ones listed in the REGEXP_REPLACE patterns are
-- removed (MR, MRS, MS, MISS, DR, PROF, REV / JR, SR, II, III, IV, ESQ). The
-- lists appear on both sides; change them together.
--
-- Known gap: a customer JONES-SMITH is not found from an upstream name that
-- keeps only the first half (MARY JONES).
--
-- Placeholder names — swap these for your environment:
--   upstream_watchlist  -- source table containing SUBJECT_ID, FULL_NAME
--   customer_table      -- target table containing CUSTOMER_ID, FIRST_NAME,
--                          MIDDLE_NAME, LAST_NAME
-- =============================================================================

WITH upstream_clean AS (

    -- Uppercase, drop periods and apostrophes, then drop a trailing suffix so
    -- the comma in "SMITH, JR" is not read as "LAST, FIRST". The CAST keeps the
    -- declared length small for the steps below; raise it if FULL_NAME is longer.
    SELECT
        SUBJECT_ID,
        FULL_NAME,
        CAST(TRIM(REGEXP_REPLACE(
            TRIM(OREPLACE(OREPLACE(UPPER(FULL_NAME), '.', ''), '''', '')),
            '[, ]+(JR|SR|II|III|IV|ESQ)$', ''
        )) AS VARCHAR(500)) AS name_clean
    FROM upstream_watchlist

),

upstream_ordered AS (

    -- "SMITH, JOHN" → "JOHN SMITH"
    SELECT
        SUBJECT_ID,
        FULL_NAME,
        CASE
            WHEN POSITION(',' IN name_clean) > 1
            THEN TRIM(SUBSTR(name_clean, POSITION(',' IN name_clean) + 1))
                 || ' ' || TRIM(SUBSTR(name_clean, 1, POSITION(',' IN name_clean) - 1))
            ELSE name_clean
        END AS name_ordered
    FROM upstream_clean

),

upstream_normalized AS (

    -- Commas and hyphens become spaces, the title goes, and the suffix goes again
    -- because "SMITH JR, JOHN" only ends in JR once it is in order. Three passes
    -- collapse runs of up to eight spaces.
    SELECT
        SUBJECT_ID,
        FULL_NAME,
        TRIM(REGEXP_REPLACE(
            REGEXP_REPLACE(
                TRIM(OREPLACE(OREPLACE(OREPLACE(
                    OREPLACE(OREPLACE(name_ordered, ',', ' '), '-', ' '),
                    '  ', ' '), '  ', ' '), '  ', ' ')),
                '^(MR|MRS|MS|MISS|DR|PROF|REV) +', ''
            ),
            ' +(JR|SR|II|III|IV|ESQ)$', ''
        )) AS name_clean
    FROM upstream_ordered

),

upstream_tokens AS (

    -- NULLIF guards against empty names, which would cause
    -- SOUNDEX('') = SOUNDEX('') false matches.
    SELECT
        SUBJECT_ID,
        FULL_NAME,
        name_clean,
        NULLIF(REGEXP_SUBSTR(name_clean, '^[^ ]+'), '')              AS first_token,
        NULLIF(REGEXP_SUBSTR(name_clean, '[^ ]+$'), '')              AS last_token
    FROM upstream_normalized

),

target_clean AS (

    -- The same cleaning as the upstream side, one column at a time.
    -- COALESCE guards against NULL names — without it, concatenation returns
    -- NULL and the customer silently drops from all results.
    -- Customers with a blank LAST_NAME can only match on the full name. To count
    -- them before running:
    --   SELECT COUNT(*) FROM customer_table WHERE TRIM(COALESCE(LAST_NAME,'')) = ''
    SELECT
        CUSTOMER_ID,
        FIRST_NAME,
        MIDDLE_NAME,
        LAST_NAME,
        TRIM(REGEXP_REPLACE(
            TRIM(OREPLACE(OREPLACE(OREPLACE(
                OREPLACE(OREPLACE(OREPLACE(OREPLACE(UPPER(COALESCE(FIRST_NAME, '')), '.', ''), '''', ''), ',', ' '), '-', ' '),
                '  ', ' '), '  ', ' '), '  ', ' ')),
            '^(MR|MRS|MS|MISS|DR|PROF|REV) +', ''
        )) AS first_clean,
        TRIM(OREPLACE(OREPLACE(OREPLACE(
            OREPLACE(OREPLACE(OREPLACE(OREPLACE(UPPER(COALESCE(MIDDLE_NAME, '')), '.', ''), '''', ''), ',', ' '), '-', ' '),
            '  ', ' '), '  ', ' '), '  ', ' ')) AS middle_clean,
        TRIM(REGEXP_REPLACE(
            TRIM(OREPLACE(OREPLACE(OREPLACE(
                OREPLACE(OREPLACE(OREPLACE(OREPLACE(UPPER(COALESCE(LAST_NAME, '')), '.', ''), '''', ''), ',', ' '), '-', ' '),
                '  ', ' '), '  ', ' '), '  ', ' ')),
            ' +(JR|SR|II|III|IV|ESQ)$', ''
        )) AS last_clean
    FROM customer_table

),

target_normalized AS (

    SELECT
        CUSTOMER_ID,
        FIRST_NAME,
        MIDDLE_NAME,
        LAST_NAME,
        first_clean,
        last_clean,
        NULLIF(REGEXP_SUBSTR(first_clean, '^[^ ]+'), '')             AS first_token,
        NULLIF(REGEXP_SUBSTR(last_clean, '[^ ]+$'), '')              AS last_token,
        -- full_no_middle: matches upstream names that omit the customer's middle
        -- name (e.g. upstream "JOHN SMITH" matching customer "JOHN PAUL SMITH")
        TRIM(first_clean || ' ' || last_clean)                       AS full_no_middle,
        CASE
            WHEN middle_clean = '' THEN TRIM(first_clean || ' ' || last_clean)
            ELSE TRIM(first_clean || ' ' || middle_clean || ' ' || last_clean)
        END                                                          AS full_with_middle
    FROM target_clean

),

scored AS (

    -- Wrap the CROSS JOIN in a subquery and filter here so the optimizer can
    -- eliminate non-matching pairs before spool materialization rather than
    -- writing all N_upstream x N_customer rows and filtering after.
    SELECT *
    FROM (
        SELECT
            u.SUBJECT_ID,
            u.FULL_NAME,
            t.CUSTOMER_ID,
            t.FIRST_NAME,
            t.MIDDLE_NAME,
            t.LAST_NAME,
            CASE
                -- Exact full name match (with or without middle name on record)
                WHEN u.name_clean <> ''
                 AND u.name_clean IN (t.full_no_middle, t.full_with_middle)
                    THEN 100

                -- First word exact and the name ends with the whole customer
                -- surname; whatever sits between them is an unverified middle name.
                WHEN u.first_token = t.first_token
                 AND t.last_clean <> ''
                 AND u.name_clean LIKE '% ' || t.last_clean
                    THEN 90

                -- Last name exact; first name sounds alike (e.g. JOHN / JON)
                WHEN t.last_clean <> ''
                 AND u.name_clean LIKE '% ' || t.last_clean
                 AND SOUNDEX(u.first_token) = SOUNDEX(t.first_token)
                    THEN 85

                -- Last name sounds alike; first name exact (e.g. SMITH / SMYTH)
                WHEN SOUNDEX(u.last_token) = SOUNDEX(t.last_token)
                 AND u.first_token = t.first_token
                    THEN 80

                -- Last word of the surname exact only; possible name change or
                -- maiden name. Sits on the default threshold boundary.
                WHEN u.last_token = t.last_token
                    THEN 70

                ELSE 0
            END AS match_score
        FROM upstream_tokens  u
        CROSS JOIN target_normalized t
    ) cross_scored
    WHERE match_score >= 70  -- threshold: 70=default; raise for fewer/stronger matches

)

-- =============================================================================
-- Final output: one row per upstream/target pair at or above the threshold.
-- Ordered by subject then descending score so the strongest match appears first.
-- =============================================================================
SELECT
    SUBJECT_ID,
    FULL_NAME                                               AS upstream_name,
    CUSTOMER_ID,
    TRIM(COALESCE(FIRST_NAME, ''))
        || CASE
               WHEN MIDDLE_NAME IS NULL OR TRIM(MIDDLE_NAME) = '' THEN ''
               ELSE ' ' || TRIM(MIDDLE_NAME)
           END
        || ' ' || TRIM(COALESCE(LAST_NAME, ''))            AS target_name,
    match_score                                             AS match_pct
FROM scored
ORDER BY SUBJECT_ID, match_score DESC;
