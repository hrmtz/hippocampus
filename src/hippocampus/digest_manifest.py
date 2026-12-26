#!/usr/bin/env python3
"""Generate and verify the temporal-facts digest functions.

``digest_manifest.json`` is the authority for both the covered schema and the
payload emitted by each function.  Verification compares the live schema against
the manifest and the live ``prosrc`` against the body this module generates,
byte for byte, so a function whose payload drifted cannot pass by keeping its
comments intact.  ``--emit-sql`` is used to regenerate the migration fragment.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import psycopg2

DEFAULT_MANIFEST = Path(__file__).resolve().parent / "digest_manifest.json"
ALGO = "chunkfold-md5-v4"
VERIFIER_VERSION = "temporal-facts-digest-manifest-v2"
DOLLAR_TAG = "$fn$"
EXPECTED_IDENTITY_ARGS = "chunk_rows integer, deadline timestamp with time zone"


def load_manifest(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("digest_algo") != ALGO:
        raise ValueError(f"digest_algo must be {ALGO!r}")
    if data.get("verifier_identity") != VERIFIER_VERSION:
        raise ValueError(f"verifier_identity must be {VERIFIER_VERSION!r}")
    seen: set[tuple[str, str]] = set()
    for table in data["tables"]:
        ident = (table["schema"], table["table"])
        if ident in seen:
            raise ValueError(f"duplicate table in manifest: {ident}")
        seen.add(ident)
        columns = table["columns"]
        if not columns or len(columns) != len(set(columns)):
            raise ValueError(f"empty/duplicate columns for {ident}")
        if not set(table["key"]) <= set(columns):
            raise ValueError(f"key is not covered for {ident}")
        if not set(table["hash_columns"]) <= set(columns):
            raise ValueError(f"hash_columns is not covered for {ident}")
    return data


def manifest_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def qident(value: str) -> str:
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", value):
        raise ValueError(f"unsafe SQL identifier: {value!r}")
    return value


def payload_expression(table: dict[str, Any], alias: str = "p") -> str:
    hashed = set(table["hash_columns"])
    fields = []
    for column in table["columns"]:
        col = f"{alias}.{qident(column)}"
        value = f"md5({col}::text)" if column in hashed else f"{col}::text"
        # v4 is injective over the serialized values: NULL has its own tag and
        # every non-NULL value is byte-length framed. Delimiter bytes embedded
        # in a value therefore cannot shift a later field boundary.
        if column in hashed:
            # PostgreSQL md5(text) is exactly 32 ASCII bytes. Keep the same v4
            # frame while avoiding a second full-value hash for its length.
            fields.append(
                f"(CASE WHEN {col} IS NULL THEN 'N' "
                f"ELSE 'V32:' || {value} END)"
            )
        else:
            fields.append(
                f"(CASE WHEN {col} IS NULL THEN 'N' "
                f"ELSE 'V' || octet_length({value})::text || ':' || {value} END)"
            )
    return " || ".join(fields)


def generate_function(table: dict[str, Any], source_sha: str) -> str:
    schema = qident(table["schema"])
    relation = qident(table["table"])
    function = qident(table["function"])
    keys = [qident(k) for k in table["key"]]
    cursors = [f"cur_{i}" for i in range(len(keys))]
    decls = "\n".join(
        f"        {cursor} {schema}.{relation}.{key}%TYPE := NULL;"
        for cursor, key in zip(cursors, keys)
    )
    if len(keys) == 1:
        predicate = f"{cursors[0]} IS NULL OR p.{keys[0]} > {cursors[0]}"
        cursor_select = f"(array_agg({keys[0]} ORDER BY {keys[0]} DESC))[1]"
        cursor_into = f"last_{keys[0]}"
        last_decls = f"        last_{keys[0]} {schema}.{relation}.{keys[0]}%TYPE;"
        advances = f"        {cursors[0]} := last_{keys[0]};"
    else:
        predicate = (
            f"{cursors[0]} IS NULL OR ROW("
            + ", ".join(f"p.{key}" for key in keys)
            + ") > ROW("
            + ", ".join(cursors)
            + ")"
        )
        descending = ", ".join(f"{key} DESC" for key in keys)
        cursor_select = ", ".join(
            f"(array_agg({key} ORDER BY {descending}))[1]" for key in keys
        )
        cursor_into = ", ".join(f"last_{key}" for key in keys)
        last_decls = "\n".join(
            f"        last_{key} {schema}.{relation}.{key}%TYPE;" for key in keys
        )
        advances = "\n".join(
            f"        {cursor} := last_{key};" for cursor, key in zip(cursors, keys)
        )
    order = ", ".join(keys)
    columns_marker = ",".join(table["columns"])
    payload = payload_expression(table)
    return f"""-- generated from digest_manifest.json sha256={source_sha}
CREATE OR REPLACE FUNCTION {schema}.{function}(
        chunk_rows INT DEFAULT 50000,
        deadline TIMESTAMPTZ DEFAULT NULL)
RETURNS TEXT LANGUAGE plpgsql STABLE AS $fn$
DECLARE
{decls}
{last_decls}
        acc TEXT := '';
        part TEXT;
        n INT;
        pages BIGINT := 0;
        rows_seen BIGINT := 0;
        rs CONSTANT TEXT := chr(30);
        gs CONSTANT TEXT := chr(29);
BEGIN
    -- digest_manifest_sha256: {source_sha}
    -- digest_manifest_columns: {columns_marker}
    IF chunk_rows IS NULL OR chunk_rows <= 0 THEN
        RAISE EXCEPTION 'chunk_rows must be a positive integer, got %', chunk_rows
          USING ERRCODE = 'invalid_parameter_value';
    END IF;
    LOOP
        IF deadline IS NOT NULL AND clock_timestamp() > deadline THEN
            RAISE EXCEPTION
              '{function} exceeded its absolute deadline % after % pages / % rows',
              deadline, pages, rows_seen
              USING ERRCODE = 'query_canceled';
        END IF;
        WITH page AS (
            SELECT p.* FROM {schema}.{relation} p
             WHERE {predicate}
             ORDER BY {order}
             LIMIT chunk_rows
        )
        SELECT count(*), {cursor_select},
               COALESCE(md5(string_agg({payload}, rs ORDER BY {order})), '')
          INTO n, {cursor_into}, part
          FROM page p;
        EXIT WHEN n = 0;
        acc := md5(acc || gs || part);
{advances}
        pages := pages + 1;
        rows_seen := rows_seen + n;
    END LOOP;
    RETURN acc;
END $fn$;
"""


def expected_prosrc(table: dict[str, Any], source_sha: str) -> str:
    """Return the exact plpgsql body the manifest generates for ``table``.

    ``prosrc`` is stored verbatim as the text between the dollar-quote tags, so
    the generator output is directly comparable to what PostgreSQL holds. This
    is what binds a live function to the manifest: the payload expression is
    inside this body, whereas the ``digest_manifest_*`` comments a caller might
    forge are not load-bearing on their own.
    """
    parts = generate_function(table, source_sha).split(DOLLAR_TAG)
    if len(parts) != 3:
        raise RuntimeError(
            f"generated function for {table['table']} is not singly dollar-quoted"
        )
    return parts[1]


def generate_sql(data: dict[str, Any], path: Path) -> str:
    source_sha = manifest_sha(path)
    header = (
        "-- BEGIN GENERATED TEMPORAL FACT DIGEST FUNCTIONS\n"
        f"-- digest_algo={ALGO} verifier={VERIFIER_VERSION} manifest_sha256={source_sha}\n"
    )
    body = "\n".join(generate_function(table, source_sha) for table in data["tables"])
    return header + body + "-- END GENERATED TEMPORAL FACT DIGEST FUNCTIONS\n"


def live_columns(cur: Any, schema: str, table: str) -> list[str]:
    cur.execute(
        """
        SELECT column_name
          FROM information_schema.columns
         WHERE table_schema = %s AND table_name = %s
           AND is_generated = 'NEVER'
         ORDER BY ordinal_position
        """,
        (schema, table),
    )
    return [row[0] for row in cur.fetchall()]


def verify_database(conn: Any, data: dict[str, Any], path: Path) -> None:
    expected_sha = manifest_sha(path)
    with conn.cursor() as cur:
        for table in data["tables"]:
            schema, relation = table["schema"], table["table"]
            actual = live_columns(cur, schema, relation)
            expected = table["columns"]
            if actual != expected:
                raise RuntimeError(
                    f"{schema}.{relation}: live non-generated columns {actual!r} "
                    f"!= manifest {expected!r}"
                )
            cur.execute(
                """
                SELECT p.prosrc, p.provolatile, p.prosecdef, p.proconfig,
                       l.lanname, pg_get_function_result(p.oid)
                  FROM pg_proc p
                  JOIN pg_namespace n ON n.oid = p.pronamespace
                  JOIN pg_language l ON l.oid = p.prolang
                 WHERE n.nspname = %s AND p.proname = %s
                   AND pg_get_function_identity_arguments(p.oid) = %s
                """,
                (schema, table["function"], EXPECTED_IDENTITY_ARGS),
            )
            rows = cur.fetchall()
            if len(rows) != 1:
                raise RuntimeError(
                    f"{schema}.{table['function']}: expected exactly one function "
                    f"with identity arguments {EXPECTED_IDENTITY_ARGS!r}, got {len(rows)}"
                )
            prosrc, volatility, secdef, config, language, result_type = rows[0]
            # Execution context first: a body that matches byte-for-byte still
            # lies if it runs as a different role or under a planted search_path.
            if language != "plpgsql":
                raise RuntimeError(
                    f"{schema}.{table['function']}: language is {language!r}, not plpgsql"
                )
            if volatility != "s":
                raise RuntimeError(
                    f"{schema}.{table['function']}: volatility is {volatility!r}, not STABLE"
                )
            if secdef:
                raise RuntimeError(
                    f"{schema}.{table['function']}: is SECURITY DEFINER"
                )
            if config is not None:
                raise RuntimeError(
                    f"{schema}.{table['function']}: carries a SET clause {config!r}"
                )
            if result_type != "text":
                raise RuntimeError(
                    f"{schema}.{table['function']}: returns {result_type!r}, not text"
                )
            # The payload itself. Comparing the generated body byte-for-byte is
            # what makes a dropped or reordered column frame fail verification;
            # the embedded manifest sha and column marker are covered because
            # they live inside this same body.
            wanted = expected_prosrc(table, expected_sha)
            if prosrc != wanted:
                raise RuntimeError(
                    f"{schema}.{table['function']}: live body does not match the "
                    f"definition generated from {path.name} "
                    f"(sha256={expected_sha})"
                )


def verify_mutation_vectors(data: dict[str, Any]) -> int:
    """Prove every manifest position affects its serialized row payload.

    These deterministic vectors are constraint-independent, so archive
    verification never mutates canonical tables. Live function bodies are bound
    separately by ``verify_database``.
    """
    def frame(value: str | None) -> bytes:
        if value is None:
            return b"N"
        encoded = value.encode()
        return b"V" + str(len(encoded)).encode("ascii") + b":" + encoded

    count = 0
    for table in data["tables"]:
        baseline: list[str | None] = [""] * len(table["columns"])
        before = hashlib.md5(b"".join(frame(v) for v in baseline)).hexdigest()
        for index, column in enumerate(table["columns"]):
            mutated = baseline.copy()
            mutated[index] = f"mutation:{table['table']}:{column}"
            after = hashlib.md5(b"".join(frame(v) for v in mutated)).hexdigest()
            if after == before:
                raise RuntimeError(
                    f"mutation vector did not affect {table['table']}.{column}"
                )
            count += 1
        for label, left, right in (
            ("NULL-vs-empty", [None, ""], ["", ""]),
            (
                "embedded-separators",
                [f"left{chr(31)}middle", f"right{chr(30)}{chr(29)}"],
                ["left", f"middle{chr(31)}right{chr(30)}{chr(29)}"],
            ),
        ):
            left_payload = b"".join(frame(v) for v in left)
            right_payload = b"".join(frame(v) for v in right)
            if left_payload == right_payload:
                raise RuntimeError(f"{label} vector is not injective")
    return count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--emit-sql", action="store_true")
    parser.add_argument("--db-url", default=os.environ.get("PG_URL"))
    parser.add_argument("--identity", action="store_true")
    args = parser.parse_args(argv)
    try:
        data = load_manifest(args.manifest)
        mutation_count = verify_mutation_vectors(data)
        if args.emit_sql:
            sys.stdout.write(generate_sql(data, args.manifest))
            return 0
        if not args.db_url:
            parser.error("--db-url or PG_URL is required unless --emit-sql is used")
        conn = psycopg2.connect(args.db_url, connect_timeout=10)
        try:
            verify_database(conn, data, args.manifest)
        finally:
            conn.close()
        identity = (
            f"{VERIFIER_VERSION}:{ALGO}:{manifest_sha(args.manifest)}"
        )
        print(
            identity
            if args.identity
            else f"PASS {identity} mutation_vectors={mutation_count}"
        )
        return 0
    except (ValueError, RuntimeError, OSError, psycopg2.Error) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
