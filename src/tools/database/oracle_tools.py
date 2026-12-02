# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Oracle Collector Tools — SSM-based.

All queries execute on a remote automation instance via SSM Run Command.
Uses V$SQLSTATS for query patterns (no AWR/Diagnostic Pack dependency).
Uses ALL_* catalog views filtered by OWNER for schema extraction.

Oracle uppercases unquoted identifiers — all output from this module is
lowercased for downstream consistency.
"""

import functools
import hashlib
import logging
import re

from src.agents.collector.routine_rows import trigger_timing
from src.shared.query_capture import DEFAULT_MIN_EXECUTIONS, capture_settings
from src.shared.rate_window import (
    ServerWindow,
    first_row_figure,
    rate_sample_setting,
    sample_arguments,
    server_window,
    statement_rate_fields,
    take_live_sample,
)
from src.tools.aws.ssm_executor import SSMExecutor
from src.tools.database import live_sql
from src.tools.database.foreign_key_schema import referenced_schema
from src.tools.database.index_keys import add_index_key, in_key_order
from src.tools.database.live_sql import LiveQueryReader
from src.tools.database.routine_links import routine_id
from src.tools.sql.query_type import statement_query_type

logger = logging.getLogger(__name__)

# Oracle internal schemas to exclude from collection.
# The statement-shape key of a V$SQL row (#412): FORCE_MATCHING_SIGNATURE is the same for
# literal variants of one statement, 0 when a statement has none (then its SQL_ID is the key).
_ORACLE_QUERY_KEY = (
    "CASE WHEN NVL(FORCE_MATCHING_SIGNATURE, 0) <> 0 "
    "THEN 'fms_' || TO_CHAR(FORCE_MATCHING_SIGNATURE) ELSE SQL_ID END"
)

_SYSTEM_OWNERS = (
    "'SYS'",
    "'SYSTEM'",
    "'XDB'",
    "'CTXSYS'",
    "'MDSYS'",
    "'OUTLN'",
    "'DBSNMP'",
    "'AUDSYS'",
    "'GSMADMIN_INTERNAL'",
    "'ORDSYS'",
    "'WMSYS'",
    "'APPQOSSYS'",
    "'DBSFWUSER'",
    "'OJVMSYS'",
    "'GSMUSER'",
    "'DVSYS'",
    "'LBACSYS'",
    "'OLAPSYS'",
    "'ORDDATA'",
    "'SI_INFORMTN_SCHEMA'",
    "'EXFSYS'",
    "'ANONYMOUS'",
    "'RDSADMIN'",
    "'RDSSEC'",
)
_SYSTEM_OWNERS_FILTER = f"OWNER NOT IN ({', '.join(_SYSTEM_OWNERS)})"


class OracleRemoteCollector:
    """Collects Oracle metadata via SSM Run Command."""

    def __init__(
        self,
        ssm: SSMExecutor,
        host: str,
        port: int,
        database: str,
        secret_arn: str,
        region: str = "us-east-1",
    ):
        self.ssm = ssm
        self.host = host
        self.port = port
        self.database = database  # SERVICE_NAME (PDB name for CDB architecture)
        self.secret_arn = secret_arn
        self.region = region

    def _query(self, sql: str) -> list[dict]:
        # Oracle sqlplus requires ; to execute a statement
        if not sql.rstrip().endswith(";"):
            sql = sql.rstrip() + ";"
        return self.ssm.run_sql_json(
            engine="oracle",
            host=self.host,
            port=self.port,
            database=self.database,
            secret_arn=self.secret_arn,
            sql=sql,
            region=self.region,
        )

    def _query_raw(self, sql: str) -> str:
        if not sql.rstrip().endswith(";"):
            sql = sql.rstrip() + ";"
        return self.ssm.run_sql(
            engine="oracle",
            host=self.host,
            port=self.port,
            database=self.database,
            secret_arn=self.secret_arn,
            sql=sql,
            region=self.region,
        )

    @staticmethod
    def _split_qualified(table_name: str) -> tuple[str, str]:
        """Split ``"owner.table"`` into ``(owner, table)``."""
        if "." in table_name:
            owner, table = table_name.split(".", 1)
            return owner.upper(), table.upper()
        return "", table_name.upper()

    # -------------------------------------------------------------------
    # Metadata
    # -------------------------------------------------------------------

    def get_version(self) -> str:
        rows = self._query("SELECT BANNER AS version FROM V$VERSION WHERE ROWNUM = 1")
        return str(rows[0]["version"]).strip() if rows else "unknown"

    def get_database_size_gb(self) -> float:
        rows = self._query(
            "SELECT ROUND(SUM(bytes)/1024/1024/1024, 3) AS size_gb FROM DBA_SEGMENTS"
        )
        return float(rows[0]["size_gb"] or 0) if rows else 0

    def get_current_schema(self) -> str:
        """Return the effective schema (OWNER) to filter on."""
        rows = self._query("SELECT USER AS s FROM DUAL")
        return str(rows[0]["s"]).upper() if rows else ""

    # -------------------------------------------------------------------
    # Schema
    # -------------------------------------------------------------------

    def collect_tables(self, owner: str | None = None) -> list[dict]:
        owner = owner or self.get_current_schema()
        rows = self._query(f"""
            SELECT
                t.OWNER AS schema_name,
                t.TABLE_NAME AS table_name,
                t.NUM_ROWS AS row_count,
                'estimate' AS row_count_basis,
                TO_CHAR(t.LAST_ANALYZED, 'YYYY-MM-DD"T"HH24:MI:SS') AS stats_analyzed_at,
                CASE WHEN t.SEGMENT_CREATED = 'NO' THEN 0
                     ELSE ROUND(s.bytes/1024/1024, 2) END AS data_size_mb
            FROM ALL_TABLES t
            LEFT JOIN (
                SELECT OWNER, SEGMENT_NAME, SUM(BYTES) AS bytes
                FROM DBA_SEGMENTS
                WHERE SEGMENT_TYPE IN ('TABLE', 'TABLE PARTITION', 'TABLE SUBPARTITION')
                GROUP BY OWNER, SEGMENT_NAME
            ) s ON s.OWNER = t.OWNER AND s.SEGMENT_NAME = t.TABLE_NAME
            WHERE t.OWNER = '{owner}'
            ORDER BY t.TABLE_NAME
        """)  # nosec B608 — owner from sys catalog
        # Lowercase all identifiers for downstream consistency
        for r in rows:
            r["schema_name"] = str(r.get("schema_name") or "").lower()
            r["table_name"] = str(r.get("table_name") or "").lower()
        return rows

    def collect_columns(self, table_name: str, owner: str | None = None) -> list[dict]:
        own, tbl = self._split_qualified(table_name)
        own = own or (owner or self.get_current_schema())
        rows = self._query(f"""
            SELECT
                COLUMN_NAME AS column_name,
                COLUMN_ID AS ordinal_position,
                DATA_TYPE AS data_type,
                DATA_LENGTH AS max_length,
                CHAR_LENGTH AS char_length,
                CHAR_USED AS char_used,
                NULLABLE AS is_nullable,
                DATA_DEFAULT AS column_default,
                DATA_PRECISION AS data_precision,
                DATA_SCALE AS data_scale,
                IDENTITY_COLUMN AS is_identity
            FROM ALL_TAB_COLUMNS
            WHERE OWNER = '{own}' AND TABLE_NAME = '{tbl}'
            ORDER BY COLUMN_ID
        """)  # nosec B608 — owner/table from sys catalog
        for r in rows:
            r["column_name"] = str(r.get("column_name") or "").lower()
            r["data_type"] = str(r.get("data_type") or "").lower()
        return rows

    def collect_indexes(self, table_name: str, owner: str | None = None) -> list[dict]:
        own, tbl = self._split_qualified(table_name)
        own = own or (owner or self.get_current_schema())
        raw = self._query(f"""
            SELECT
                i.INDEX_NAME AS index_name,
                ic.COLUMN_NAME AS column_name,
                ic.COLUMN_POSITION AS key_ordinal,
                i.UNIQUENESS AS uniqueness,
                i.INDEX_TYPE AS index_type,
                CASE WHEN c.CONSTRAINT_TYPE = 'P' THEN 'YES' ELSE 'NO' END AS is_primary
            FROM ALL_INDEXES i
            JOIN ALL_IND_COLUMNS ic
                ON i.OWNER = ic.INDEX_OWNER AND i.INDEX_NAME = ic.INDEX_NAME
            LEFT JOIN ALL_CONSTRAINTS c
                ON c.OWNER = i.OWNER AND c.INDEX_NAME = i.INDEX_NAME
                AND c.CONSTRAINT_TYPE = 'P'
            WHERE i.TABLE_OWNER = '{own}' AND i.TABLE_NAME = '{tbl}'
            ORDER BY i.INDEX_NAME, ic.COLUMN_POSITION
        """)  # nosec B608 — owner/table from sys catalog

        indexes: dict[str, dict] = {}
        # #2289, #2627: sorted on key_ordinal (COLUMN_POSITION) here too, so the order is
        # the key's.
        for r in in_key_order(raw):
            name = str(r.get("index_name") or "").lower()
            if not name:
                continue
            if name not in indexes:
                indexes[name] = {
                    "index_name": name,
                    "key_order_known": True,
                    "columns": [],
                    "is_unique": str(r.get("uniqueness") or "").upper() == "UNIQUE",
                    "is_primary": str(r.get("is_primary") or "").upper() == "YES",
                    "index_type": _normalize_index_type(r.get("index_type")),
                    "has_expressions": False,
                    "index_expressions": None,
                }
            # A function-based key is reported as its hidden SYS_NCnnnnn$ column (#295):
            # flag the index instead of keying it on a column the table does not show.
            column = str(r.get("column_name") or "").lower()
            add_index_key(indexes[name], {"column_name": column}, "oracle")
        return list(indexes.values())

    def collect_foreign_keys(self, table_name: str, owner: str | None = None) -> list[dict]:
        own, tbl = self._split_qualified(table_name)
        own = own or (owner or self.get_current_schema())
        raw = self._query(f"""
            SELECT
                a.CONSTRAINT_NAME AS constraint_name,
                ac.COLUMN_NAME AS column_name,
                ac.POSITION AS ordinal,
                a.R_OWNER AS referenced_schema_name,
                rc.TABLE_NAME AS referenced_table_name,
                rcc.COLUMN_NAME AS referenced_column_name,
                a.DELETE_RULE AS on_delete
            FROM ALL_CONSTRAINTS a
            JOIN ALL_CONS_COLUMNS ac
                ON a.OWNER = ac.OWNER AND a.CONSTRAINT_NAME = ac.CONSTRAINT_NAME
            JOIN ALL_CONSTRAINTS rc
                ON a.R_OWNER = rc.OWNER AND a.R_CONSTRAINT_NAME = rc.CONSTRAINT_NAME
            JOIN ALL_CONS_COLUMNS rcc
                ON rc.OWNER = rcc.OWNER AND rc.CONSTRAINT_NAME = rcc.CONSTRAINT_NAME
                AND ac.POSITION = rcc.POSITION
            WHERE a.CONSTRAINT_TYPE = 'R'
              AND a.OWNER = '{own}' AND a.TABLE_NAME = '{tbl}'
            ORDER BY a.CONSTRAINT_NAME, ac.POSITION
        """)  # nosec B608 — owner/table from sys catalog

        fks: dict[str, dict] = {}
        for r in raw:
            name = str(r.get("constraint_name") or "").lower()
            if name not in fks:
                fks[name] = {
                    "constraint_name": name,
                    "columns": [],
                    "referenced_table": str(r.get("referenced_table_name") or "").lower(),
                    **referenced_schema(r, lower=True),
                    "referenced_columns": [],
                    "on_delete": _normalize_fk_action(r.get("on_delete")),
                    "on_update": "NO ACTION",  # Oracle doesn't support ON UPDATE
                }
            fks[name]["columns"].append(str(r.get("column_name") or "").lower())
            fks[name]["referenced_columns"].append(
                str(r.get("referenced_column_name") or "").lower()
            )
        return list(fks.values())

    def collect_primary_key(self, table_name: str, owner: str | None = None) -> list[str]:
        own, tbl = self._split_qualified(table_name)
        own = own or (owner or self.get_current_schema())
        rows = self._query(f"""
            SELECT cc.COLUMN_NAME AS column_name
            FROM ALL_CONSTRAINTS c
            JOIN ALL_CONS_COLUMNS cc
                ON c.OWNER = cc.OWNER AND c.CONSTRAINT_NAME = cc.CONSTRAINT_NAME
            WHERE c.CONSTRAINT_TYPE = 'P'
              AND c.OWNER = '{own}' AND c.TABLE_NAME = '{tbl}'
            ORDER BY cc.POSITION
        """)  # nosec B608 — owner/table from sys catalog
        return [str(r["column_name"]).lower() for r in rows]

    # -------------------------------------------------------------------
    # Views, procedures, triggers
    # -------------------------------------------------------------------

    def collect_views(self, owner: str | None = None) -> list[dict]:
        owner = owner or self.get_current_schema()
        rows = self._query(f"""
            SELECT
                VIEW_NAME AS view_name,
                OWNER AS schema_name,
                TEXT_LENGTH AS text_length
            FROM ALL_VIEWS
            WHERE OWNER = '{owner}'
            ORDER BY VIEW_NAME
        """)  # nosec B608 — owner from sys catalog
        for r in rows:
            r["view_name"] = str(r.get("view_name") or "").lower()
            r["schema_name"] = str(r.get("schema_name") or "").lower()
        return rows

    def collect_procedures(self, owner: str | None = None) -> list[dict]:
        owner = owner or self.get_current_schema()
        rows = self._query(f"""
            SELECT
                o.OBJECT_NAME AS routine_name,
                o.OWNER AS schema_name,
                o.OBJECT_TYPE AS routine_type,
                -- #1933: its size, as the script reads it
                z.SRC_CHARS AS body_chars
            FROM ALL_OBJECTS o
            LEFT JOIN (
                SELECT NAME AS SRC_NAME, CASE WHEN TYPE = 'PACKAGE BODY' THEN 'PACKAGE' ELSE TYPE END AS SRC_TYPE, SUM(LENGTH(TEXT)) AS SRC_CHARS
                FROM ALL_SOURCE WHERE OWNER = '{owner}'
                GROUP BY NAME, CASE WHEN TYPE = 'PACKAGE BODY' THEN 'PACKAGE' ELSE TYPE END
            ) z ON z.SRC_NAME = o.OBJECT_NAME AND z.SRC_TYPE = o.OBJECT_TYPE
            WHERE o.OWNER = '{owner}'
              AND o.OBJECT_TYPE IN ('PROCEDURE', 'FUNCTION', 'PACKAGE')
            ORDER BY OBJECT_TYPE, OBJECT_NAME
        """)  # nosec B608 — owner from sys catalog
        for r in rows:
            r["routine_name"] = str(r.get("routine_name") or "").lower()
            r["schema_name"] = str(r.get("schema_name") or "").lower()
            r["routine_type"] = str(r.get("routine_type") or "").upper()
            r["language"] = "PL/SQL"
        return rows

    def collect_triggers(self, owner: str | None = None) -> list[dict]:
        owner = owner or self.get_current_schema()
        rows = self._query(f"""
            SELECT
                TRIGGER_NAME AS trigger_name,
                TABLE_NAME AS table_name,
                TABLE_OWNER AS schema_name,
                TRIGGER_TYPE AS timing,
                TRIGGERING_EVENT AS event_type,
                -- #1652: the raw orientation ('BEFORE EACH ROW') and state ('ENABLED')
                TRIGGER_TYPE AS for_each,
                STATUS AS is_enabled,
                -- #2023: TABLE, VIEW, SCHEMA or DATABASE: where a DDL, LOGON or STARTUP
                -- trigger is attached
                BASE_OBJECT_TYPE AS base_object_type,
                -- #1933: its size, as the script reads it
                z.SRC_CHARS AS body_chars
            FROM ALL_TRIGGERS
            LEFT JOIN (
                SELECT NAME AS SRC_NAME, SUM(LENGTH(TEXT)) AS SRC_CHARS
                FROM ALL_SOURCE WHERE OWNER = '{owner}' AND TYPE = 'TRIGGER'
                GROUP BY NAME
            ) z ON z.SRC_NAME = TRIGGER_NAME
            WHERE OWNER = '{owner}'
            ORDER BY TABLE_NAME, TRIGGER_NAME
        """)  # nosec B608 — owner from sys catalog
        for r in rows:
            r["trigger_name"] = str(r.get("trigger_name") or "").lower()
            r["table_name"] = str(r.get("table_name") or "").lower()
            r["schema_name"] = str(r.get("schema_name") or "").lower()
            # The contract's timing ("BEFORE EACH ROW" -> "BEFORE", "INSTEAD OF", #1651);
            # an unknown one is kept for the builder to skip.
            r["timing"] = trigger_timing(r.get("timing")) or r.get("timing")
        return rows

    def collect_routine_sources(self, owner: str | None = None) -> list[dict]:
        """Every procedure, function, package and trigger body line of ``owner`` (#1652),
        one ``ALL_SOURCE`` line per row (``owner``, ``name``, ``type``, ``line``,
        ``text``), as the offline script's ``routine_sources`` section writes them."""
        owner = owner or self.get_current_schema()
        rows = self._query(f"""
            SELECT LOWER(OWNER) AS owner, LOWER(NAME) AS name, TYPE AS type,
                   LINE AS line, TEXT AS text
            FROM ALL_SOURCE
            WHERE OWNER = '{owner}'
              AND TYPE IN ('PROCEDURE', 'FUNCTION', 'PACKAGE', 'PACKAGE BODY', 'TRIGGER')
            ORDER BY TYPE, NAME, LINE
        """)  # nosec B608 — owner from sys catalog
        return rows

    def collect_query_routines(self, owner: str | None = None) -> dict[str, list[str]] | None:
        """``{query key: [routine_id, ...]}``: the PL/SQL units each statement shape ran
        in (#1652), from ``V$SQL.PROGRAM_ID``, as ``<owner>.<name>`` in lower case, sorted;
        the offline script's ``query_routines`` section. None when the read fails: the
        collection then records no links rather than an empty one."""
        try:
            owner = owner or self.get_current_schema()
            rows = self._query(f"""
                SELECT DISTINCT
                    CASE WHEN NVL(s.FORCE_MATCHING_SIGNATURE, 0) <> 0
                         THEN 'fms_' || TO_CHAR(s.FORCE_MATCHING_SIGNATURE)
                         ELSE s.SQL_ID END AS query_id,
                    LOWER(o.OWNER) AS routine_schema,
                    LOWER(o.OBJECT_NAME) AS routine_name
                FROM V$SQL s
                JOIN ALL_OBJECTS o ON o.OBJECT_ID = s.PROGRAM_ID
                WHERE s.PARSING_SCHEMA_NAME = '{owner}' AND s.PROGRAM_ID <> 0
            """)  # nosec B608 — owner from sys catalog
        except Exception as exc:  # noqa: BLE001 - the links are optional, the shapes are not
            logger.warning("oracle_tools: statement routines not read: %s", exc)
            return None
        out: dict[str, set[str]] = {}
        for r in rows or []:
            rid = routine_id(r.get("routine_schema"), r.get("routine_name"))
            if r.get("query_id") and rid:
                out.setdefault(str(r["query_id"]), set()).add(rid)
        return {qid: sorted(ids) for qid, ids in out.items()}

    # -------------------------------------------------------------------
    # Query patterns (V$SQLSTATS-based)
    # -------------------------------------------------------------------

    def rate_sample_snapshot_sql(self, owner: str) -> str:
        """One snapshot of ``V$SQL``'s counters (#1908): first a row with the server's
        clock (``SYSTIMESTAMP`` in UTC) and how many cursors the snapshot holds, then each
        child cursor's ``EXECUTIONS`` and age (since its statement's ``FIRST_LOAD_TIME``,
        so a child loaded later reads older than it is, never newer) under its statement
        shape (the query key the statement query groups by). An entry is its ``SQL_ID``,
        child number and child address, so a cursor aged out and loaded again in between
        is a new entry, never a lower count."""
        return f"""
            WITH e AS (
                SELECT {_ORACLE_QUERY_KEY} AS group_key,
                       SQL_ID || '/' || CHILD_NUMBER || '/' || RAWTOHEX(CHILD_ADDRESS)
                           AS entry_key,
                       EXECUTIONS AS execution_count,
                       (SYSDATE - TO_DATE(FIRST_LOAD_TIME, 'YYYY-MM-DD/HH24:MI:SS')) * 86400
                           AS entry_age_seconds
                FROM V$SQL
                WHERE PARSING_SCHEMA_NAME = '{owner}'
            )
            SELECT 0 AS row_kind, CAST(NULL AS VARCHAR2(80)) AS group_key,
                   CAST(NULL AS VARCHAR2(200)) AS entry_key, CAST(NULL AS NUMBER) AS execution_count,
                   CAST(NULL AS NUMBER) AS entry_age_seconds,
                   TO_CHAR(SYS_EXTRACT_UTC(SYSTIMESTAMP), 'YYYY-MM-DD"T"HH24:MI:SS.FF6')
                       AS sampled_at,
                   (SELECT COUNT(*) FROM e) AS entry_count
            FROM dual
            UNION ALL
            SELECT 1, group_key, entry_key, execution_count, entry_age_seconds, NULL, NULL
            FROM e
            ORDER BY 1
        """  # nosec B608 -- owner from the catalog

    def collect_query_patterns(
        self,
        min_executions: int = DEFAULT_MIN_EXECUTIONS,
        limit: int | None = None,
        owner: str | None = None,
        rate_sample_seconds: int = 0,
    ) -> list[dict]:
        """Collect query stats from V$SQL, one row per statement shape.

        With ``rate_sample_seconds`` above 0 (#1908, the collector passes
        ``CollectionOptions.rate_sample_seconds``), each statement's rate is the change in
        its count between two snapshots of ``V$SQL`` that far apart
        (:meth:`rate_sample_snapshot_sql`).

        No AWR/Diagnostic Pack dependency. Only totals available — no min/max
        per-execution, so percentile estimation is not possible (left as None).
        CLOB sql_fulltext is truncated to at most 4000 chars and 4000 bytes via
        DBMS_LOB.SUBSTR (#1909: 4000 less the extra bytes of its first 4000 characters, measured
        on four VARCHAR2 pieces of 1000 characters, never under 1000, so a character of any
        width fits SQL's VARCHAR2), and the
        text sent back, with its line breaks escaped, to at most 4000 bytes (#1880).

        Note: V$SQLSTATS lacks PARSING_SCHEMA_NAME, so we query V$SQL which
        has the same metrics plus schema filtering capability.

        V$SQL keeps one row per distinct SQL text (per SQL_ID), so a
        non-parameterized query gets a row per literal value (#412). SQL_ID
        hashes the exact text; FORCE_MATCHING_SIGNATURE is the signature Oracle
        computes with literals replaced by binds, so literal variants share it
        (Oracle Database Reference, V$SQL; 0 means the statement has none). We
        group by it, falling back to the SQL_ID when it is 0, SUM the counters,
        take MIN/MAX of the timestamps, and keep the text of the variant with
        the highest ELAPSED_TIME (SQL_ID breaks ties). ``min_executions`` and
        ``limit`` apply after grouping, so they cap query shapes rather than
        literal-variant rows. This is the same grouping as
        ``scripts/collect-oracle.sql``. It has not been run against an Oracle
        database; the tests check the generated SQL and the row handling.
        """
        # sqlplus prints one row per line, in fixed-width columns, so the query text is
        # sent with its backslashes, CR, LF and tabs written as \\, \r, \n and \t
        # (CHR(92) is the backslash: printf, which pipes the SQL to sqlplus, would read a
        # literal one), and live_sql.decode_query_text restores them: a line break that
        # ends a -- comment stays one (#1880). The escapes are written on a CLOB, which has
        # no length limit, and the result is cut back to a VARCHAR2, which SQL caps at 4000
        # bytes (DBMS_LOB.SUBSTR counts characters; past the cap it raises ORA-06502). The
        # escapes are ASCII, so the encoded text has as many extra bytes per character as
        # the statement: cutting at 4000 less those (LENGTHB - LENGTH) keeps it within
        # 4000 bytes, and an ASCII statement keeps 4000 characters. Each escaped character
        # (backslash, CR, LF, tab) takes two of them, so a statement with any keeps fewer
        # of its own.
        limit, min_executions = capture_settings(limit, min_executions)
        rate_sample_seconds = rate_sample_setting(rate_sample_seconds)
        # No cap (the default, #384): every statement that ran often enough.
        rownum_clause = f"WHERE ROWNUM <= {limit}" if limit is not None else ""
        owner = owner or self.get_current_schema()
        statements_sql = f"""
            SELECT *
            FROM (
                SELECT
                    g.query_key AS query_id,
                    DBMS_LOB.SUBSTR(
                        REPLACE(REPLACE(REPLACE(REPLACE(TO_CLOB(g.query_text),
                            CHR(92), CHR(92) || CHR(92)), CHR(13), CHR(92) || 'r'),
                            CHR(10), CHR(92) || 'n'), CHR(9), CHR(92) || 't'),
                        4000 - (LENGTHB(g.query_text) - LENGTH(g.query_text)), 1)
                        AS query_text,
                    g.executions AS execution_count,
                    g.elapsed_time AS total_elapsed_us,
                    g.cpu_time AS total_cpu_us,
                    g.buffer_gets AS total_logical_reads,
                    g.disk_reads AS total_physical_reads,
                    g.rows_processed AS total_rows,
                    g.first_load_time AS first_seen,
                    TO_CHAR(g.last_active_time, 'YYYY-MM-DD HH24:MI:SS') AS last_seen
                FROM (
                    SELECT v.query_key,
                           SUM(v.executions) AS executions,
                           SUM(v.elapsed_time) AS elapsed_time,
                           SUM(v.cpu_time) AS cpu_time,
                           SUM(v.buffer_gets) AS buffer_gets,
                           SUM(v.disk_reads) AS disk_reads,
                           SUM(v.rows_processed) AS rows_processed,
                           MIN(v.first_load_time) AS first_load_time,
                           MAX(v.last_active_time) AS last_active_time,
                           MAX(CASE WHEN v.variant_rank = 1 THEN v.query_text END) AS query_text
                    FROM (
                        SELECT p.*,
                               ROW_NUMBER() OVER (
                                   PARTITION BY query_key
                                   ORDER BY ELAPSED_TIME DESC, SQL_ID
                               ) AS variant_rank
                        FROM (
                            SELECT
                                SQL_ID,
                                {_ORACLE_QUERY_KEY} AS query_key,
                                -- LENGTHB only sees VARCHAR2 pieces of 1000 characters (#1909)
                                DBMS_LOB.SUBSTR(SQL_FULLTEXT,
                                    GREATEST(4000 - (
                                      NVL(LENGTHB(DBMS_LOB.SUBSTR(SQL_FULLTEXT, 1000, 1))
                                        - LENGTH(DBMS_LOB.SUBSTR(SQL_FULLTEXT, 1000, 1)), 0)
                                    + NVL(LENGTHB(DBMS_LOB.SUBSTR(SQL_FULLTEXT, 1000, 1001))
                                        - LENGTH(DBMS_LOB.SUBSTR(SQL_FULLTEXT, 1000, 1001)), 0)
                                    + NVL(LENGTHB(DBMS_LOB.SUBSTR(SQL_FULLTEXT, 1000, 2001))
                                        - LENGTH(DBMS_LOB.SUBSTR(SQL_FULLTEXT, 1000, 2001)), 0)
                                    + NVL(LENGTHB(DBMS_LOB.SUBSTR(SQL_FULLTEXT, 1000, 3001))
                                        - LENGTH(DBMS_LOB.SUBSTR(SQL_FULLTEXT, 1000, 3001)), 0)), 1000), 1)
                                    AS query_text,
                                EXECUTIONS AS executions,
                                ELAPSED_TIME AS elapsed_time,
                                CPU_TIME AS cpu_time,
                                BUFFER_GETS AS buffer_gets,
                                DISK_READS AS disk_reads,
                                ROWS_PROCESSED AS rows_processed,
                                FIRST_LOAD_TIME AS first_load_time,
                                LAST_ACTIVE_TIME AS last_active_time
                            FROM V$SQL
                            WHERE PARSING_SCHEMA_NAME = '{owner}'
                        ) p
                    ) v
                    GROUP BY v.query_key
                ) g
                WHERE g.executions >= {min_executions}
                ORDER BY g.elapsed_time DESC, g.query_key
            )
            {rownum_clause}
        """  # nosec B608 — min_executions/limit are checked positive ints; owner from catalog
        snapshot_sql = self.rate_sample_snapshot_sql(owner)
        raw, live = take_live_sample(
            lambda: self._query(snapshot_sql),
            rate_sample_seconds,
            lambda: self._query(statements_sql),
        )

        patterns = []
        reader = LiveQueryReader("oracle", "oracle_tools", empty=())
        # #1893: read once, and only if a statement has no usable window of its own (or
        # to check a sample's interval against it, #1908).
        counters_window = functools.cache(self.stats_window)
        sample = live.sample(counters_window) if live is not None else None
        for r in raw:
            query_text = live_sql.decode_query_text(str(r.get("query_text") or "")).strip()
            calls = int(r.get("execution_count") or 1)
            # The text-hash fallback hashes the text with its line breaks and tabs as
            # spaces. For CR and LF that is the text hashed before #1880, so a statement
            # whose escaped text fits the cut keeps its id; a tab used to shift sqlplus's
            # columns, so its old id hashed a misread text. query_key falls back to the
            # SQL_ID, which is never null, so a real row never reaches this fallback.
            query_id = str(r.get("query_id") or _hash(live_sql.flattened(query_text)))
            shape = reader.fields(query_id, query_text)

            total_elapsed_us = float(r.get("total_elapsed_us") or 0)
            total_cpu_us = float(r.get("total_cpu_us") or 0)
            total_rows = int(r.get("total_rows") or 0)
            total_logical = int(r.get("total_logical_reads") or 0)
            total_physical = int(r.get("total_physical_reads") or 0)

            avg_ms = total_elapsed_us / 1000.0 / max(calls, 1)
            avg_cpu_ms = total_cpu_us / 1000.0 / max(calls, 1)
            avg_logical = total_logical / max(calls, 1)
            avg_physical = total_physical / max(calls, 1)
            avg_rows = total_rows / max(calls, 1)
            cache_hit_ratio = (
                (total_logical - total_physical) / total_logical * 100
                if total_logical > 0
                else None
            )

            patterns.append(
                {
                    "query_id": query_id,
                    "query_text": query_text,
                    "query_type": statement_query_type(query_text, "oracle"),
                    "execution_count": calls,
                    # #1893: over the cursor's FIRST_LOAD_TIME to LAST_ACTIVE_TIME, else
                    # the instance's uptime.
                    **statement_rate_fields(
                        calls,
                        r.get("first_seen"),
                        r.get("last_seen"),
                        counters_window,
                        # #1908: over the interval between two snapshots, when sampled.
                        **sample_arguments(live, sample, r.get("query_id")),
                    ),
                    "execution_time_ms_avg": round(avg_ms, 3),
                    "execution_time_ms_min": None,  # V$SQLSTATS has no per-exec min
                    "execution_time_ms_max": None,  # V$SQLSTATS has no per-exec max
                    "execution_time_ms_p50": None,  # Not estimable without min/max
                    "execution_time_ms_p95": None,
                    "execution_time_ms_p99": None,
                    "total_time_ms": round(total_elapsed_us / 1000.0, 3),
                    "rows_returned_avg": round(avg_rows, 2),
                    "rows_returned_p95": None,
                    "rows_affected_avg": 0,
                    "rows_examined_avg": round(avg_logical, 2),
                    "tables_accessed": shape["tables_accessed"],
                    "filter_columns": _extract_filter_columns(query_text),
                    "sort_columns": _extract_sort_columns(query_text),
                    "has_joins": shape["has_joins"],
                    "join_count": shape["join_count"],
                    "has_aggregations": shape["has_aggregations"],
                    "has_subqueries": shape["has_subqueries"],
                    "has_text_search": shape["has_text_search"],
                    "text_search_type": shape["text_search_type"],
                    "parsed_facts": shape["parsed_facts"],
                    "query_tags": shape["query_tags"],
                    "query_tags_dropped": shape["query_tags_dropped"],
                    "has_time_range_filter": _has_time_range_filter(query_text),
                    "avg_logical_reads": round(avg_logical, 2),
                    "avg_physical_reads": round(avg_physical, 2),
                    "avg_cpu_time_ms": round(avg_cpu_ms, 3),
                    "cache_hit_ratio_pct": (
                        round(cache_hit_ratio, 2) if cache_hit_ratio is not None else None
                    ),
                    "first_seen": str(r.get("first_seen") or "").replace("/", " ").strip() or None,
                    "last_seen": str(r.get("last_seen") or "").strip() or None,
                }
            )
        reader.log_fallbacks()
        if patterns:
            # #1652: the PL/SQL unit each shape ran in (V$SQL.PROGRAM_ID); None when the
            # read fails, so the collection records no links rather than empty ones.
            routines = self.collect_query_routines(owner)
            for p in patterns:
                p["parent_routine_ids"] = (
                    None if routines is None else routines.get(str(p["query_id"]), [])
                )
        return patterns

    def stats_window(self) -> ServerWindow | None:
        """The window ``V$SQL``'s counters can cover (#1893): the instance's uptime
        (``V$INSTANCE.STARTUP_TIME``). None when it can't be read."""
        try:
            rows = self._query(
                "SELECT ROUND((SYSDATE - STARTUP_TIME) * 86400) AS uptime_seconds "
                "FROM V$INSTANCE"
            )
        except Exception:  # noqa: BLE001 -- no uptime: the rates fall back to 24 hours
            return None
        return server_window(uptime_seconds=first_row_figure(rows, "uptime_seconds"))

    # -------------------------------------------------------------------
    # Global stats
    # -------------------------------------------------------------------

    def collect_global_stats(self) -> dict:
        rows = self._query("""
            SELECT
                (SELECT COUNT(*) FROM V$SESSION WHERE TYPE = 'USER') AS active_connections,
                (SELECT VALUE FROM V$SYSSTAT WHERE NAME = 'db block gets') AS db_block_gets,
                (SELECT VALUE FROM V$SYSSTAT WHERE NAME = 'consistent gets') AS consistent_gets,
                (SELECT VALUE FROM V$SYSSTAT WHERE NAME = 'physical reads') AS physical_reads,
                (SELECT VALUE FROM V$SYSSTAT WHERE NAME = 'user commits') AS user_commits
            FROM DUAL
        """)
        if not rows:
            return {}
        r = rows[0]
        block_gets = float(r.get("db_block_gets") or 0)
        consistent = float(r.get("consistent_gets") or 0)
        physical = float(r.get("physical_reads") or 0)
        total_logical = block_gets + consistent
        ratio = ((total_logical - physical) / total_logical * 100) if total_logical > 0 else 0.0
        return {
            "cache_hit_ratio_pct": round(ratio, 2),
            "active_connections": int(r.get("active_connections") or 0),
            "total_transactions": int(r.get("user_commits") or 0),
        }

    def collect_os_stats(self) -> dict:
        """Host CPU and memory from ``V$OSSTAT`` (NUM_CPUS, PHYSICAL_MEMORY_BYTES) (#1224).

        Reads two statistic rows, the same ones the offline script reads. Oracle's
        view has no committed-memory figure, so that one stays empty.
        """
        rows = self._query("""
            SELECT STAT_NAME AS stat_name, VALUE AS value
            FROM V$OSSTAT
            WHERE STAT_NAME IN ('NUM_CPUS', 'PHYSICAL_MEMORY_BYTES')
        """)
        stats = {str(r.get("stat_name") or r.get("STAT_NAME")).upper(): r for r in rows}
        cpus = _num((stats.get("NUM_CPUS") or {}).get("value"))
        mem = _num((stats.get("PHYSICAL_MEMORY_BYTES") or {}).get("value"))
        return {
            "cpu_count": int(cpus) if cpus is not None else None,
            "physical_memory_gb": round(mem / 1024**3, 2) if mem is not None else None,
        }


# -----------------------------------------------------------------------
# Module-level helpers
# -----------------------------------------------------------------------


def _num(value: object) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _normalize_index_type(raw: object) -> str:
    val = str(raw or "").upper()
    if "NORMAL" in val and "FUNCTION" not in val:
        return "btree"
    if "FUNCTION" in val or "DOMAIN" in val:
        return "functional"
    if "BITMAP" in val:
        return "bitmap"
    if "LOB" in val:
        return "other"
    if "NORMAL" in val:
        return "btree"
    return "btree"


def _normalize_fk_action(raw: object) -> str:
    val = str(raw or "").upper().replace(" ", "_")
    mapping = {
        "CASCADE": "CASCADE",
        "SET_NULL": "SET NULL",
        "SET_DEFAULT": "SET DEFAULT",
        "NO_ACTION": "NO ACTION",
    }
    return mapping.get(val, "NO ACTION")


def _extract_tables(sql: str) -> list[str]:
    """The live ``tables_accessed`` for ``sql``, read through the SQL facade (#795):
    lower-case, schema-qualified as written, ``DUAL`` skipped, ``[]`` for none."""
    return live_sql.extract_tables(sql, "oracle", empty=())


def _extract_filter_columns(sql: str) -> list[str] | None:
    # Comments and literals are not SQL (#1420); a quoted name is one name (#1737). Every
    # name is lower-cased, quoted or not, as the rest of the Oracle collection writes its
    # names (catalog columns, tables_accessed): "STATUS" and status are one column.
    text = live_sql.column_text(sql, "oracle")
    # Match columns in comparisons (col = val, col > val, col != val, etc.): a column is a
    # whole word (``JOIN`` is no ``JO`` before ``IN``), and so is an operator.
    matches = re.findall(
        r"\b(\w+)\b\s*(?:[=<>!]+|(?:NOT\s+)?IN\b|(?:NOT\s+)?LIKE\b|IS\b)", text.text, re.I
    )
    # Filter out SQL keywords that regex might capture (a quoted keyword is a name)
    keywords = {"where", "and", "or", "not", "between", "case", "when", "then", "else", "end"}
    result = list(
        dict.fromkeys(
            text.name(m).lower() for m in matches if text.is_quoted(m) or m.lower() not in keywords
        )
    )
    return result or None


def _extract_sort_columns(sql: str) -> list[str] | None:
    # Comments and literals are not SQL (#1420); a quoted name is one name, lower-cased as
    # every Oracle name in the collection is (#1737).
    text = live_sql.column_text(sql, "oracle")
    m = re.search(r"order\s+by\s+(.+?)(?:;|\)|$)", text.text, re.I)
    if not m:
        return None
    words = [c.split() for c in m.group(1).split(",")]
    cols = [w[0] for w in words if w]
    # A literal (a placeholder once blanked) sorts by a constant: it names no column.
    return [
        text.name(c).lower() for c in cols if c != "?" and c.lower() not in ("asc", "desc")
    ] or None


def _has_time_range_filter(query_text: str) -> bool:
    query_text = live_sql.time_range_text(query_text, "oracle")  # (#1420)
    lower = query_text.lower()
    return bool(
        re.search(r"(sysdate|systimestamp|current_date|current_timestamp)", lower)
        or re.search(r"between\s+.*?(date|timestamp|to_date)", lower)
        or re.search(r"interval\s+'", lower)
        # A date or timestamp literal after BETWEEN or a comparison (#1420).
        or re.search(r"(?:\bbetween\s+|[<>]=?\s*)'\d{4}-\d{2}-\d{2}", lower)
    )
