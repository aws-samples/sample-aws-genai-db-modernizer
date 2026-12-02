# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
MySQL Collector Orchestrator — Checkpoint-based idempotent collection.

Each collection step saves its result to S3. On failure/retry, completed
steps are loaded from S3 and skipped. Only incomplete steps are re-executed.

Stages (LIVE mode):
  1. metadata     — version, db size
  2. schema       — tables, columns, indexes, FKs
  3. queries      — performance_schema patterns
  4. aws_metrics  — RDS metadata, CloudWatch, PI, Database Insights
  5. output       — final assembled CollectorOutputContract

Stages (DDL mode):
  1. ddl_schema   — parse DDL from S3
  2. aws_metrics  — RDS metadata, CloudWatch, PI, Database Insights
  3. output       — final assembled CollectorOutputContract
"""

import logging
import math
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from src.agents.collector.mysql_routine_create import trigger_follows
from src.agents.collector.routine_rows import (
    attach_routine_stats,
    dml_trigger,
    execution_stats,
    log_skipped_triggers,
    merge_trigger_rows,
    routine_stats_status,
    trigger_enabled,
    trigger_enabled_mode,
    trigger_for_each,
    trigger_function_name,
    trigger_mode_source,
)
from src.agents.collector.routine_sources import (
    apply_body_statuses,
    attach_to_contract,
    build_routine_sources,
    event_fields,
    mark_view_statuses,
    procedure_fields,
    routine_capture,
    routine_capture_model,
    trigger_fields,
)
from src.contracts.collector_input import CollectionMode, CollectorInput
from src.contracts.collector_output import (
    CollectorOutputContract,
    Column,
    DeploymentType,
    ForeignKey,
    Index,
    IndexType,
    Metadata,
    Metrics,
    MetricStats,
    NormalizedDataType,
    PerformanceMetrics,
    Procedure,
    ProcedureType,
    Queries,
    QueryCapture,
    QueryLogSource,
    QueryPattern,
    QueryType,
    RDSCloudWatchMetrics,
    RDSInstanceMetadata,
    ScheduledEvent,
    Schema,
    SourceDatabase,
    SourceEnumType,
    SourceExtension,
    SourceHost,
    SourceSchema,
    SourceSettings,
    Table,
    Trigger,
    TriggerEventType,
    TriggerTiming,
    View,
)
from src.contracts.routine_sources import RoutineSource
from src.shared.contract_versioning import load_contract
from src.shared.query_capture import live_query_capture, query_stage_rows, statement_query_failed
from src.shared.row_counts import (
    engine_major_version,
    read_data_size_mb,
    read_row_count,
    read_size_mb,
)
from src.shared.server_counters import live_server_counters, server_counters_model
from src.shared.source_cache import percent_or_none
from src.shared.sql_spans import span_dialect, span_settings, use_span_settings, with_span_settings
from src.tools.aws.credentials import AWSCredentialManager
from src.tools.aws.rds_tools import (
    get_cloudwatch_metrics,
    get_database_insights,
    get_enhanced_monitoring_cpu,
    get_performance_insights_queries,
    get_pi_counter_metrics,
    get_rds_instance_metadata,
)
from src.tools.aws.s3_storage import init_storage, load_json, save_json
from src.tools.aws.ssm_executor import SSMExecutor
from src.tools.database import live_sql
from src.tools.database.ddl_parser import fetch_ddl_from_s3, parse_ddl, parse_ddl_routines
from src.tools.database.migration_tool_statements import (
    merge_excluded,
    record_excluded,
    split_migration_tool_statements,
)
from src.tools.database.mysql_tools import MySQLRemoteCollector
from src.tools.database.offline_parser import offline_table_qualifier
from src.tools.sql.query_tags import QueryTags
from src.tools.sql.redact import redact_values
from src.tools.sql.view_lineage import apply_view_lineage

logger = logging.getLogger(__name__)

COLLECTOR_VERSION = "1.0.0"

# Primarily MySQL's native types, but also the one shared type map _build_columns
# (below) uses for every engine's *offline* collection (collect-oracle.sql,
# collect-postgresql.sql, collect-sqlserver.sql all feed the same generic
# builder - unlike live mode, which has one native-type map per engine:
# oracle_collector._ORACLE_TYPE_MAP, postgres_collector._PG_TYPE_MAP,
# sqlserver_collector._SQLSERVER_TYPE_MAP). The entries below marked by engine
# are native type names from those other engines that would otherwise never
# match a MySQL-flavored key and resolve to normalized_data_type=None (#156).
_TYPE_MAP: dict[str, NormalizedDataType] = {
    "int": NormalizedDataType.integer,
    "tinyint": NormalizedDataType.integer,
    "smallint": NormalizedDataType.integer,
    "mediumint": NormalizedDataType.integer,
    "bigint": NormalizedDataType.integer,
    # FLOAT/DOUBLE are approximate, not exact numerics (#156): resolving them
    # as decimal would reach a target DECIMAL(n,0) that truncates every
    # fractional value. binary_float/binary_double (Oracle) are the same.
    "float": NormalizedDataType.floating_point,
    "double": NormalizedDataType.floating_point,
    "binary_float": NormalizedDataType.floating_point,  # Oracle
    "binary_double": NormalizedDataType.floating_point,  # Oracle
    "real": NormalizedDataType.floating_point,  # SQL Server / PostgreSQL
    "float4": NormalizedDataType.floating_point,  # PostgreSQL udt_name for real
    "float8": NormalizedDataType.floating_point,  # PostgreSQL udt_name for double precision
    "decimal": NormalizedDataType.decimal,
    "numeric": NormalizedDataType.decimal,  # SQL Server / PostgreSQL
    "number": NormalizedDataType.decimal,  # Oracle
    "money": NormalizedDataType.decimal,  # SQL Server / PostgreSQL
    "smallmoney": NormalizedDataType.decimal,  # SQL Server
    "char": NormalizedDataType.string,
    "varchar": NormalizedDataType.string,
    "varchar2": NormalizedDataType.string,  # Oracle
    "nvarchar2": NormalizedDataType.string,  # Oracle
    "nchar": NormalizedDataType.string,  # Oracle / SQL Server
    "nvarchar": NormalizedDataType.string,  # SQL Server
    "text": NormalizedDataType.text,
    "tinytext": NormalizedDataType.text,
    "mediumtext": NormalizedDataType.text,
    "longtext": NormalizedDataType.text,
    "blob": NormalizedDataType.blob,
    "tinyblob": NormalizedDataType.blob,
    "mediumblob": NormalizedDataType.blob,
    "longblob": NormalizedDataType.blob,
    "binary": NormalizedDataType.binary,
    "varbinary": NormalizedDataType.binary,
    "date": NormalizedDataType.date,
    "datetime": NormalizedDataType.datetime,
    "timestamp": NormalizedDataType.timestamp,
    "json": NormalizedDataType.json,
    "boolean": NormalizedDataType.boolean,
    "bool": NormalizedDataType.boolean,
    "enum": NormalizedDataType.string,
    "set": NormalizedDataType.string,
    "bit": NormalizedDataType.integer,
    "time": NormalizedDataType.string,
    "year": NormalizedDataType.integer,
    # A PostgreSQL DDL upload's multi-word types (#2594), as ddl_parser names them; the
    # same normalization as the live PostgreSQL collector's.
    "character varying": NormalizedDataType.string,
    "character": NormalizedDataType.string,
    "double precision": NormalizedDataType.floating_point,
    "timestamp with time zone": NormalizedDataType.timestamp,
    "timestamp without time zone": NormalizedDataType.timestamp,
    "time with time zone": NormalizedDataType.string,
    "time without time zone": NormalizedDataType.string,
}


# Cross-engine normalization for index_type values received in offline JSON.
# Contract enum: ``IndexType`` in src.contracts.collector_output.
# Oracle emits 'FUNCTION-BASED NORMAL', 'BITMAP', 'IOT - TOP', 'CLUSTER',
# 'DOMAIN', 'NORMAL' via ALL_INDEXES.INDEX_TYPE — all get mapped here.
# Older Oracle collections (before the collect-oracle.sql fix) may emit
# lowercase 'functional'; keep both spellings covered.
_INDEX_TYPE_NORMALIZE = {
    "functional": "other",
    "function-based": "other",
    "bitmap": "other",
    "cluster": "other",
    "domain": "other",
    "iot": "other",
    "normal": "btree",
}
_VALID_INDEX_TYPES = frozenset(t.value for t in IndexType)

# Truthy-string variants accepted for boolean-ish fields across engines.
# MySQL/PostgreSQL emit 'YES'/'NO' for is_nullable; Oracle emits single-letter
# 'Y'/'N'. Some engines / DDL variants use 'true'/'false' or 1/0.
_TRUTHY_STRS = {"yes", "y", "true", "1"}


def _normalize_index_type(raw) -> IndexType | None:
    """Coerce a raw index_type value into the contract enum.

    None passes through (contract allows Optional[IndexType]).
    Known Oracle values map via _INDEX_TYPE_NORMALIZE. Anything else
    that isn't a valid enum falls back to 'other' rather than crashing.
    """
    if raw is None:
        return None
    lower = str(raw).lower().strip()
    if lower in _VALID_INDEX_TYPES:
        return IndexType(lower)
    for prefix, target in _INDEX_TYPE_NORMALIZE.items():
        if lower.startswith(prefix):
            return IndexType(target)
    return IndexType.other


def _is_truthy(val) -> bool:
    """Return True for Y/YES/y/yes/TRUE/true/1 across engine conventions.

    Handles Oracle single-letter 'Y'/'N', MySQL/PostgreSQL 'YES'/'NO',
    Python bool passthrough, and numeric 1/0.
    """
    if val is None:
        return False
    if isinstance(val, bool):
        return val
    return str(val).lower().strip() in _TRUTHY_STRS


def _normalize_datetime_str(val):
    """Repair malformed datetime strings from offline collection JSONs.

    SQL Server FOR JSON PATH sometimes emits datetime values with the space
    between date and time missing (e.g. '2026-06-1706:58:18.890' instead of
    '2026-06-17 06:58:18.890'). Pydantic's datetime validator rejects these,
    crashing the collector at _build_queries / _dict_to_query_pattern.

    Detection: value is a string of length 22 where character at index 10
    is a digit (not a space or 'T'). Insert a space at position 10.

    Well-formed values, ISO 8601 'T'-separated values, None, and non-strings
    all pass through unchanged.

    First hit: SQL Server offline JSON for job 5cd8d882 (2026-07-04), affecting
    2 of 1320 datetime values sourced from the customer's dmv_query_stats
    export on 2026-06-17.
    """
    if val is None or not isinstance(val, str):
        return val
    # Format check: '2026-06-1706:58:18.890' has length 22 with digit at [10]
    if len(val) == 22 and val[10].isdigit() and val[4] == "-" and val[7] == "-":
        return val[:10] + " " + val[10:]
    return val


# ---------------------------------------------------------------------------
# Checkpoint helpers
# ---------------------------------------------------------------------------


class CheckpointStore:
    """Read/write stage checkpoints to S3.

    Every stage is saved, and read back, with its literal values redacted in
    ``source_engine``'s dialect (:func:`src.tools.sql.redact.redact_values`, #1625): a
    live collector's schema, query and AWS metric stages hold the text it read, and no
    literal value may be stored, even before the contract is built.
    """

    def __init__(
        self,
        cred_mgr: AWSCredentialManager | None,
        bucket: str,
        prefix: str,
        source_engine: str | None = None,
    ):
        self._cred_mgr = cred_mgr
        self._bucket = bucket
        self._prefix = prefix  # e.g. "mydb/collector/"
        self._engine = source_engine

    def _key(self, stage: str) -> str:
        return f"{self._prefix}{stage}.json"

    def exists(self, stage: str) -> bool:
        if not self._cred_mgr:
            return False
        try:
            s3 = self._cred_mgr.client("s3")
            s3.head_object(Bucket=self._bucket, Key=self._key(stage))
            return True
        except Exception:
            return False

    def load(self, stage: str):
        assert self._cred_mgr is not None  # nosec B101 — type narrowing for mypy
        return redact_values(
            load_json(self._cred_mgr, self._bucket, self._key(stage)), self._engine
        )

    def save(self, stage: str, data):
        assert self._cred_mgr is not None  # nosec B101 — type narrowing for mypy
        save_json(self._cred_mgr, self._bucket, self._key(stage), redact_values(data, self._engine))
        logger.info("Checkpoint saved: %s", stage)

    def load_or_run(self, stage: str, fn):
        """Load from checkpoint if exists, otherwise run fn and save."""
        if self.exists(stage):
            logger.info("Resuming from checkpoint: %s", stage)
            return self.load(stage)
        result = redact_values(fn(), self._engine)
        self.save(stage, result)
        return result


class NoopCheckpointStore:
    """No-op store when S3 is unavailable (local dev)."""

    def exists(self, stage: str) -> bool:
        return False

    def load(self, stage: str):
        raise FileNotFoundError(stage)

    def save(self, stage: str, data):
        pass

    def load_or_run(self, stage: str, fn):
        return fn()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def collect(input_contract: CollectorInput) -> CollectorOutputContract:
    """Entry point — init storage, dispatch to live or ddl mode with checkpoints."""
    ckpt = _init_checkpoint_store(input_contract)

    # If final output already exists, return it directly
    if ckpt.exists("output"):
        logger.info("Job %s: final output already exists, returning cached", input_contract.job_id)
        result: CollectorOutputContract = load_contract(
            CollectorOutputContract,
            ckpt.load("output"),
            artifact=f"collector checkpoint {input_contract.job_id}/output",
        )
        return result

    if input_contract.mode == CollectionMode.live:
        result = _collect_live(input_contract, ckpt)
    elif input_contract.mode == CollectionMode.ddl:
        result = _collect_ddl(input_contract, ckpt)
    else:
        result = _collect_offline(input_contract, ckpt)

    # Save final output
    ckpt.save("output", result.model_dump(mode="json"))
    return result


def _init_checkpoint_store(inp: CollectorInput) -> CheckpointStore | NoopCheckpointStore:
    cred_mgr = _build_cred_mgr(inp)
    if not cred_mgr:
        return NoopCheckpointStore()
    try:
        storage = init_storage(cred_mgr, inp.cluster_endpoint, inp.database_name, inp.job_id)
        return CheckpointStore(
            cred_mgr, storage["bucket"], storage["collector_prefix"], inp.engine.value
        )
    except Exception:
        logger.warning("Failed to init S3 storage, running without checkpoints")
        return NoopCheckpointStore()


# ---------------------------------------------------------------------------
# LIVE mode
# ---------------------------------------------------------------------------


def _collect_live(inp: CollectorInput, ckpt) -> CollectorOutputContract:
    """The live collection, read with the source's string settings (#1482): the ones the
    metadata stage reads become the active ones for the stages after it (the query and
    definition text each one redacts), and end with the collection."""
    with with_span_settings(None):
        return _collect_live_stages(inp, ckpt)


def _collect_live_stages(inp: CollectorInput, ckpt) -> CollectorOutputContract:
    start = time.monotonic()
    cred_mgr = _build_cred_mgr(inp)
    region = inp.aws_config.region if inp.aws_config else "us-east-1"

    # SSM-based remote collector — credentials resolved ON the automation instance
    # Password never leaves the automation instance or appears in SSM command history
    assert inp.live_config is not None  # nosec B101 — type narrowing for mypy
    assert cred_mgr is not None  # nosec B101 — type narrowing for mypy
    ssm = SSMExecutor(cred_mgr, inp.live_config.automation_instance_id)
    db = MySQLRemoteCollector(
        ssm=ssm,
        host=inp.cluster_endpoint,
        port=inp.port,
        database=inp.database_name,
        secret_arn=inp.live_config.secret_arn,
        region=region,
    )

    # Stage 1: metadata
    meta_raw = ckpt.load_or_run(
        "metadata",
        lambda: {
            "version": db.get_version(),
            "db_size_gb": db.get_database_size_gb(),
            "settings": db.get_settings(),
            # #2276: the database's default character set and collation.
            "charset": db.get_database_charset(),
        },
    )
    use_span_settings(span_settings(inp.engine.value, meta_raw.get("settings")))

    # Stage 2: schema
    include = inp.collection_options.include_routine_bodies
    schema_raw = ckpt.load_or_run("schema", lambda: _collect_schema_raw(db, include_bodies=include))

    # Stage 3: queries from performance_schema
    queries_raw = ckpt.load_or_run(
        "queries", lambda: _collect_queries_raw(db, inp.collection_options)
    )
    queries_raw, query_error = query_stage_rows(queries_raw)

    # Stage 4: AWS metrics (RDS, CloudWatch, PI, DI)
    aws_raw = ckpt.load_or_run("aws_metrics", lambda: _collect_aws_raw(inp, cred_mgr))

    # Assemble. #1652: the CREATE statements, read outside every checkpoint; the
    # (checkpointed, redacted) schema rows get their body status before the builders.
    routine_sources = _live_routines(db, schema_raw, include_bodies=include)
    tables = _build_tables(
        schema_raw["tables"] if isinstance(schema_raw, dict) else schema_raw,
        inp.database_name,
        source_engine="mysql",
    )
    schema_views = (
        _build_views(schema_raw.get("views", []), "mysql") if isinstance(schema_raw, dict) else None
    )
    schema_procs = (
        _build_procedures(schema_raw.get("procedures", []))
        if isinstance(schema_raw, dict)
        else None
    )
    schema_triggers = (
        _build_triggers(schema_raw.get("triggers", [])) if isinstance(schema_raw, dict) else None
    )
    # #2375: AWS DMS's own statements are left out of the workload, and recorded.
    app_rows, excluded = split_migration_tool_statements(queries_raw, "mysql")
    aws_queries, aws_excluded = split_migration_tool_statements(
        aws_raw.get("query_patterns", []), "mysql"
    )
    live_queries = _build_queries(app_rows)
    queries = _merge_into_queries(live_queries, aws_queries, source_engine="mysql")
    record_excluded(queries, merge_excluded(excluded, aws_excluded))
    # Prefer DB-direct global_stats over PI counters (LIVE mode has DB access)
    global_stats = schema_raw.get("global_stats", {}) if isinstance(schema_raw, dict) else {}
    pi_counters = global_stats or aws_raw.get("pi_counters", {})
    cw_raw = aws_raw.get("cloudwatch", {})
    em_data = aws_raw.get("enhanced_monitoring")
    _enrich_patterns_from_pi_and_cw(queries, pi_counters, cw_raw, em_data)
    rds_meta = _build_rds_metadata(aws_raw.get("rds_metadata"))
    cw_metrics = _build_cloudwatch(cw_raw)
    metrics = _build_metrics(
        queries,
        cw_metrics,
        source_host=_build_source_host(
            {"global_stats": pi_counters, "os_stats": _live_os_stats(schema_raw)}, rds_meta
        ),
    )

    output = _build_output(
        inp,
        start,
        version=meta_raw["version"],
        db_size=meta_raw["db_size_gb"],
        tables=tables,
        queries=queries,
        metrics=metrics,
        rds_meta=rds_meta,
        views=schema_views,
        procedures=schema_procs,
        triggers=schema_triggers,
        settings=meta_raw.get("settings"),
        charset=meta_raw.get("charset"),
        query_capture=live_query_capture(len(queries_raw), inp.collection_options, query_error),
        # #1991: the server's uptime and own statement count (Questions).
        server_counters=live_server_counters(db),
        **live_routine_fields(schema_raw),
    )
    attach_to_contract(output, routine_sources)
    return output


def live_routine_fields(schema_raw: object) -> dict[str, Any]:
    """``_build_output`` keyword arguments for a live MySQL or MariaDB schema stage's
    routine sections (#1652): its events, how routine counts and bodies were read. An
    older checkpoint has none."""
    if not isinstance(schema_raw, dict):
        return {}
    return {
        "events": _build_events(schema_raw.get("events") or []),
        "routine_stats_source": schema_raw.get("routine_stats_status"),
        "routine_capture": routine_capture(
            schema_raw.get("routine_capture"),
            listed=sum(len(schema_raw.get(k) or []) for k in ("procedures", "triggers", "events")),
        ),
    }


# ---------------------------------------------------------------------------
# DDL mode
# ---------------------------------------------------------------------------


def _collect_ddl(inp: CollectorInput, ckpt) -> CollectorOutputContract:
    start = time.monotonic()
    region = inp.aws_config.region if inp.aws_config else "us-east-1"
    cred_mgr = _build_cred_mgr(inp)

    # Stage 1: DDL schema
    schema_raw = ckpt.load_or_run("ddl_schema", lambda: _parse_ddl_raw(inp, region))

    # #1652: the procedures, functions and triggers the upload defines.
    routines_raw = ddl_routines_stage(inp, ckpt, region)

    # Stage 2: AWS metrics
    aws_raw = ckpt.load_or_run("aws_metrics", lambda: _collect_aws_raw(inp, cred_mgr))

    tables = _build_tables_from_ddl(schema_raw, inp.database_name)
    aws_queries, excluded = split_migration_tool_statements(
        aws_raw.get("query_patterns", []), _engine_name(inp)
    )
    queries = _build_queries_from_aws(aws_queries, source_engine=_engine_name(inp))
    record_excluded(queries, excluded)
    pi_counters = aws_raw.get("pi_counters", {})
    cw_raw = aws_raw.get("cloudwatch", {})
    em_data = aws_raw.get("enhanced_monitoring")
    _enrich_patterns_from_pi_and_cw(queries, pi_counters, cw_raw, em_data)
    rds_meta = _build_rds_metadata(aws_raw.get("rds_metadata"))
    cw_metrics = _build_cloudwatch(cw_raw)
    metrics = _build_metrics(
        queries, cw_metrics, source_host=_build_source_host({"global_stats": pi_counters}, rds_meta)
    )

    return _build_output(
        inp,
        start,
        version=aws_raw.get("engine_version", "unknown"),
        db_size=None,
        tables=tables,
        queries=queries,
        metrics=metrics,
        rds_meta=rds_meta,
        procedures=_build_procedures(routines_raw.get("procedures") or []),
        triggers=_build_triggers(merge_trigger_rows(routines_raw.get("triggers") or [])),
        routine_stats_source=routines_raw.get("routine_stats_status"),
    )


# ---------------------------------------------------------------------------
# Offline mode
# ---------------------------------------------------------------------------


def collect_offline(inp: CollectorInput, raw: dict | None = None) -> CollectorOutputContract:
    """Offline collection for any source engine (the collector handler's offline mode).

    Every engine collector's offline mode is :func:`_collect_offline`, so the handler
    calls it here for all of them, DB2 included, which has no live collector (#1177).
    ``raw``: the collection the handler already downloaded (read once, not twice).
    """
    ckpt = _init_checkpoint_store(inp)
    if ckpt.exists("output"):
        logger.info("Job %s: final output already exists, returning cached", inp.job_id)
        cached: CollectorOutputContract = load_contract(
            CollectorOutputContract,
            ckpt.load("output"),
            artifact=f"collector checkpoint {inp.job_id}/output",
        )
        return cached
    result = _collect_offline(inp, ckpt, raw=raw)
    ckpt.save("output", result.model_dump(mode="json"))
    return result


def _collect_offline(inp: CollectorInput, ckpt, raw: dict | None = None) -> CollectorOutputContract:
    """The offline collection, built by the shared offline builder (#1177) with the AWS
    metrics this collector gathers for the instance."""
    region = inp.aws_config.region if inp.aws_config else "us-east-1"
    cred_mgr = _build_cred_mgr(inp)
    assert inp.offline_config is not None  # nosec B101 — type narrowing for mypy

    from src.agents.collector.offline_ingest import build_offline_contract
    from src.tools.database.offline_parser import fetch_offline_json, parse_offline_collection

    # Stage 1: parse offline JSON
    source = f"s3://{inp.offline_config.s3_bucket}/{inp.offline_config.s3_key}"
    parsed = ckpt.load_or_run(
        "offline_schema",
        lambda: parse_offline_collection(
            (
                raw
                if raw is not None
                else fetch_offline_json(
                    bucket=inp.offline_config.s3_bucket,
                    key=inp.offline_config.s3_key,
                    region=region,
                )
            ),
            database_name=inp.database_name,
            source=source,
        ),
    )

    # Stage 2: AWS metrics
    aws_raw = ckpt.load_or_run("aws_metrics", lambda: _collect_aws_raw(inp, cred_mgr))

    # The table ids take the database the collection holds, as its statements'
    # table references do, never inp.database_name alone (#1572).
    return build_offline_contract(parsed, inp, aws_raw=aws_raw or {})


# ---------------------------------------------------------------------------
# Raw data collectors (return serializable dicts for checkpointing)
# ---------------------------------------------------------------------------


def _collect_schema_raw(db: MySQLRemoteCollector, include_bodies: bool = True) -> dict:
    """Collect raw schema data via SSM as serializable dict. ``include_bodies`` (#1652):
    False reads no routine, trigger or event body."""
    raw_tables = db.collect_tables()
    tables = []
    for t in raw_tables:
        name = t["table_name"]
        columns = db.collect_columns(name)
        db.measure_lob_columns(name, columns)  # max_value_bytes, bounded by size (#2128)
        tables.append(
            {
                **t,
                "columns": columns,
                "indexes": db.collect_indexes(name),
                "foreign_keys": db.collect_foreign_keys(name),
                "primary_key": db.collect_primary_key(name),
            }
        )

    views = []
    procedures = []
    triggers = []
    try:
        views = db.collect_views()
    except Exception:
        logger.warning("Failed to collect views")
    try:
        procedures = db.collect_procedures(include_bodies=include_bodies)
    except Exception:
        logger.warning("Failed to collect procedures")
    try:
        triggers = db.collect_triggers(include_bodies=include_bodies)
    except Exception:
        logger.warning("Failed to collect triggers")
    # #1652: scheduled events, the counts performance_schema keeps per program, and how
    # routine bodies were read. Each read on its own, so one a server lacks costs only it.
    events: list[dict] = []
    try:
        events = db.collect_events(include_bodies=include_bodies)
    except Exception:
        logger.warning("Failed to collect events")
    routine_status: dict | None = None
    try:
        routine_stats, routine_status = db.collect_routine_stats()
        attach_routine_stats(procedures, triggers, routine_stats, source_engine="mysql")
    except Exception:
        logger.warning("Failed to collect routine stats")
    capture: dict = {"include_bodies": include_bodies}
    try:
        capture.update(db.collect_routine_capture())
    except Exception:
        logger.warning("Failed to read the routine capture")

    global_stats = {}
    try:
        global_stats = db.collect_global_stats()
    except Exception:
        logger.warning("Failed to collect global stats")

    return {
        "tables": tables,
        "views": views,
        "procedures": procedures,
        "triggers": triggers,
        "events": events,
        "routine_stats_status": routine_status,
        "routine_capture": capture,
        "global_stats": global_stats,
    }


def _collect_routine_creates_raw(db: MySQLRemoteCollector, include_bodies: bool) -> dict[str, Any]:
    """The routine rows again, bodies included, read outside every checkpoint (#1652):
    a checkpoint stage is redacted (#1625), and a CREATE must keep its literals. Each
    readable routine, trigger and event also gets the server's own text (``SHOW
    CREATE``, exact) where the user may run it; elsewhere it is rebuilt from the catalog.
    ``parameters`` stays None when they could not be read: no CREATE is then rebuilt
    from them. Nothing is read when the caller opted out."""
    out: dict[str, Any] = {
        "procedures": [], "triggers": [], "events": [], "parameters": None, "views": []
    }  # fmt: skip
    if not include_bodies:
        return out
    reads = (
        ("procedures", lambda: db.collect_procedures(include_bodies=True)),
        ("triggers", lambda: db.collect_triggers(include_bodies=True)),
        ("events", lambda: db.collect_events(include_bodies=True)),
        ("parameters", db.collect_routine_parameters),
        ("views", lambda: db.collect_views()),  # #2082: each view's CREATE, built from its pieces
    )
    for key, read in reads:
        try:
            out[key] = read()
        except Exception:
            logger.warning("Failed to read routine %s for their CREATE statements", key)
    shown = 0
    for key, name_key in (("procedures", "routine_name"), ("triggers", "trigger_name"),
                          ("events", "event_name")):  # fmt: skip
        for row in out[key] or []:
            if not isinstance(row, dict) or row.get("body_status") != "collected":
                continue
            kind = str(row.get("routine_type") or "").lower() if key == "procedures" else key[:-1]
            text = db.show_create(kind, str(row.get(name_key) or "")) if row.get(name_key) else None
            if text:
                row["show_create"] = text
                shown += 1
    logger.info("Read %d routine CREATE statements with SHOW CREATE", shown)
    return out


def _live_routines(
    db, schema_raw: object, *, include_bodies: bool, engine: str = "mysql"
) -> list[RoutineSource]:
    """The live collection's CREATE statements (#1652); marks each schema row with its
    body status first, so the builders record it. A failed read costs the sources only."""
    if not isinstance(schema_raw, dict):
        return []
    creates = _collect_routine_creates_raw(db, include_bodies)
    build = build_routine_sources(engine, **creates)
    apply_body_statuses(
        build,
        engine,
        procedures=schema_raw.get("procedures") or [],
        triggers=schema_raw.get("triggers") or [],
        events=schema_raw.get("events") or [],
    )
    mark_view_statuses(engine, schema_raw.get("views"), include_bodies=include_bodies)
    return build.sources


def _collect_queries_raw(db: MySQLRemoteCollector, opts) -> list[dict] | dict[str, str]:
    if not opts.collect_query_patterns:
        return []
    try:
        # #1908: the rates over the interval between two snapshots (0: one snapshot).
        return db.collect_query_patterns(
            min_executions=opts.min_executions,
            limit=opts.query_limit,
            rate_sample_seconds=opts.rate_sample_seconds,
        )
    except Exception as exc:
        logger.warning("Failed to collect query patterns")
        # #384: a failed query is not a complete capture of nothing.
        return statement_query_failed(exc)


def _parse_ddl_raw(inp, region) -> list[dict]:
    ddl_text = fetch_ddl_from_s3(
        bucket=inp.ddl_config.s3_bucket,
        key=inp.ddl_config.s3_key,
        region=region,
    )
    # Pass the source engine as the dialect. The parser is dialect-tolerant (MySQL
    # backticks, T-SQL brackets); an Oracle source also reads Oracle's multi-word
    # type names (LONG RAW, TIMESTAMP WITH TIME ZONE, #2231).
    return parse_ddl(ddl_text, database_name=inp.database_name, dialect=inp.engine.value)


def _parse_ddl_routines_raw(inp, region) -> dict:
    """The procedures, functions and triggers of the DDL upload (#1652): bodies, no
    counts. A file it cannot read costs the routines only."""
    try:
        ddl_text = fetch_ddl_from_s3(
            bucket=inp.ddl_config.s3_bucket, key=inp.ddl_config.s3_key, region=region
        )
        return parse_ddl_routines(ddl_text, _engine_name(inp))
    except Exception:
        logger.warning("Failed to read routines from the DDL upload")
        return {"procedures": [], "triggers": [], "routine_stats_status": None}


def ddl_routines_stage(inp, ckpt, region) -> dict:
    """The DDL path's routine stage (#1652), checkpointed like the schema stage."""
    routines = ckpt.load_or_run("ddl_routines", lambda: _parse_ddl_routines_raw(inp, region))
    return routines if isinstance(routines, dict) else {}


def _engine_name(inp) -> str:
    """The collection's source engine as a plain string (the SQL dialect key)."""
    engine = getattr(inp, "engine", "")
    return str(getattr(engine, "value", engine) or "")


def _collect_aws_raw(inp, cred_mgr) -> dict:
    """Collect all AWS data as a single serializable dict."""
    result: dict = {}
    if not inp.aws_config or not cred_mgr:
        return result

    inst_id = inp.aws_config.db_instance_identifier or inp.aws_config.db_cluster_identifier
    if not inst_id:
        return result

    # RDS metadata
    rds_raw = get_rds_instance_metadata(cred_mgr, inst_id)
    if rds_raw.get("available"):
        result["rds_metadata"] = rds_raw
        result["engine_version"] = rds_raw.get("engine_version")

    # CloudWatch
    if inp.aws_config.collect_cloudwatch_metrics:
        cw_raw = get_cloudwatch_metrics(cred_mgr, inst_id, days=inp.aws_config.cloudwatch_days)
        if cw_raw.get("available"):
            cw_raw.pop("available", None)
            cw_raw.pop("error", None)
            result["cloudwatch"] = cw_raw

    # PI queries (PRIMARY) — needs DbiResourceId, not instance identifier
    pi_queries = []
    if inp.aws_config.collect_performance_insights:
        pi_resource_id: str = (
            rds_raw.get("resource_arn", inst_id) if rds_raw.get("available") else inst_id
        )
        pi_raw = get_performance_insights_queries(
            cred_mgr,
            pi_resource_id,
            days=inp.aws_config.performance_insights_days,
            source_engine=_engine_name(inp),
        )
        if pi_raw.get("available"):
            pi_queries = pi_raw.get("query_patterns", [])

    # Database Insights (FALLBACK — only if PI returned nothing)
    if inp.aws_config.collect_database_insights and not pi_queries:
        di_raw = get_database_insights(
            cred_mgr,
            inst_id,
            days=inp.aws_config.cloudwatch_days,
            source_engine=_engine_name(inp),
        )
        if di_raw.get("available"):
            pi_queries = di_raw.get("query_patterns", [])

    if pi_queries:
        result["query_patterns"] = pi_queries

    # PI counter metrics (cache, temp tables — maps to cross-DB fields)
    pi_resource_id = rds_raw.get("resource_arn", inst_id) if rds_raw.get("available") else inst_id
    pi_counters = get_pi_counter_metrics(
        cred_mgr, pi_resource_id, days=inp.aws_config.cloudwatch_days
    )
    if pi_counters.get("available"):
        pi_counters.pop("available", None)
        pi_counters.pop("error", None)
        result["pi_counters"] = pi_counters

    # Enhanced Monitoring (CPU per query)
    em = get_enhanced_monitoring_cpu(cred_mgr, pi_resource_id)
    if em.get("available"):
        result["enhanced_monitoring"] = em

    return result


# ---------------------------------------------------------------------------
# Model builders (from raw checkpoint data)
# ---------------------------------------------------------------------------


def _text_or_none(value: Any) -> str | None:
    """``value`` as stripped text, or None when it is missing or blank."""
    text = str(value).strip() if value is not None else ""
    return text or None


def _build_tables(
    schema_raw: list[dict],
    db_name: str,
    *,
    source_engine: str = "mysql",
    source_version: str | None = None,
) -> list[Table]:
    """The collection's tables, every path's (live MySQL and MariaDB, and every offline
    collection). ``source_engine`` (and ``source_version``, where known) is the engine the
    collection was read from: each row count is read by its rule
    (``src.shared.row_counts``, #1636)."""
    engine_major = engine_major_version(source_version) if source_version else None
    tables = []
    skipped_empty = 0
    for t in schema_raw:
        name = t["table_name"]
        columns = _build_columns(t["columns"])
        # Defensive: skip tables that end up with zero columns after the
        # column-join step. This can happen with Oracle internal metadata
        # tables (SYS_IOT_OVER_*, HS_PARTITION_COL_*) which appear in
        # ALL_TABLES but have no rows in ALL_TAB_COLUMNS. The Table contract
        # requires min_length=1 on columns, so we filter them here rather
        # than propagate a validation failure.
        if not columns:
            skipped_empty += 1
            continue
        indexes = [
            Index(
                index_name=i["index_name"],
                # #2289: whether ``columns`` is in key order, as the reader knows it.
                key_order_known=i.get("key_order_known"),
                columns=i["columns"],
                is_unique=i["is_unique"],
                is_primary=i["is_primary"],
                index_type=_normalize_index_type(i.get("index_type", "btree")),
                predicate=i.get("predicate") or None,
                # #295: an expression key has no column to name, so ``columns``
                # alone is not the whole key list -- carry the flag through or
                # the draft narrows the index (and an expression-only one fails
                # the contract outright).
                has_expressions=bool(i.get("has_expressions")),
                index_expressions=i.get("index_expressions") or None,
                index_def=i.get("index_def") or None,
                prefix_lengths=i.get("prefix_lengths") or None,
                included_columns=i.get("included_columns") or None,
            )
            for i in t.get("indexes", [])
        ] or None
        fks = [
            ForeignKey(
                constraint_name=fk["constraint_name"],
                columns=fk["columns"],
                referenced_table=fk["referenced_table"],
                referenced_schema=fk.get("referenced_schema"),
                referenced_columns=fk["referenced_columns"],
                on_delete=fk.get("on_delete"),
                on_update=fk.get("on_update"),
            )
            for fk in t.get("foreign_keys", [])
        ] or None

        # #1903: a PostgreSQL table is named after its own schema (public.topics),
        # every other engine's after the database (#382 scope).
        qualifier = offline_table_qualifier(source_engine, t.get("schema_name"), db_name)
        tables.append(
            Table(
                table_id=f"{qualifier}.{name}",
                table_name=name,
                # #381: prefer the raw table's own schema_name (SQL Server/Oracle
                # collector scripts report the real per-table schema, e.g. "Sales",
                # "dbo", "HR" — see collect-sqlserver.sql/collect-oracle.sql) over the
                # database name. MySQL/MariaDB (no separate schema concept; their
                # information_schema.SCHEMA_NAME *is* the database name) and any
                # collection that reports none fall back to the id's qualifier: db_name,
                # same as before, or public for a PostgreSQL table (#1903).
                schema_name=t.get("schema_name") or qualifier,
                # #1636: None when the source has no count, never a 0 standing in for it.
                **read_row_count(t, source_engine, engine_major=engine_major).fields(),
                size_mb=read_size_mb(t, source_engine),
                data_size_mb=read_data_size_mb(t, source_engine),
                columns=columns,
                indexes=indexes,
                primary_key=t.get("primary_key") or None,
                foreign_keys=fks,
                # #471: the MySQL family reports both (information_schema.TABLES);
                # the relational-move gap check reads them.
                storage_engine=_text_or_none(t.get("engine")),
                collation=_text_or_none(t.get("table_collation")),
            )
        )
    if skipped_empty:
        logger.warning(
            "Skipped %d table(s) with zero columns after join "
            "(commonly Oracle internal metadata: SYS_IOT_OVER_*, HS_PARTITION_COL_*)",
            skipped_empty,
        )
    return tables


def _build_tables_from_ddl(raw_tables: list[dict], db_name: str) -> list[Table]:
    tables = []
    for t in raw_tables:
        columns = _build_columns(t["columns"])
        indexes = [
            Index(
                index_name=i["index_name"],
                # #2289: whether ``columns`` is in key order, as the reader knows it.
                key_order_known=i.get("key_order_known"),
                columns=i["columns"],
                is_unique=i["is_unique"],
                is_primary=i["is_primary"],
                index_type=_normalize_index_type(i.get("index_type", "btree")),
                predicate=i.get("predicate") or None,
                # #295: an expression key has no column to name, so ``columns``
                # alone is not the whole key list -- carry the flag through or
                # the draft narrows the index (and an expression-only one fails
                # the contract outright).
                has_expressions=bool(i.get("has_expressions")),
                index_expressions=i.get("index_expressions") or None,
                index_def=i.get("index_def") or None,
                prefix_lengths=i.get("prefix_lengths") or None,
            )
            for i in t.get("indexes", [])
        ] or None
        fks = [
            ForeignKey(
                constraint_name=fk["constraint_name"],
                columns=fk["columns"],
                referenced_table=fk["referenced_table"],
                referenced_schema=fk.get("referenced_schema"),
                referenced_columns=fk["referenced_columns"],
                on_delete=fk.get("on_delete"),
                on_update=fk.get("on_update"),
            )
            for fk in t.get("foreign_keys", [])
        ] or None
        tables.append(
            Table(
                table_id=t["table_id"],
                table_name=t["table_name"],
                # #381: see _build_tables above -- prefer the raw table's own
                # schema_name when the DDL source reported one.
                schema_name=t.get("schema_name") or db_name,
                # #1636: DDL holds no row counts: unknown, not an empty table (routing
                # still treats it as small: row_counts.DDL_TABLE_THRESHOLD_ROWS).
                row_count=None,
                from_ddl=True,
                size_mb=None,
                columns=columns,
                indexes=indexes,
                primary_key=t.get("primary_key") or None,
                foreign_keys=fks,
            )
        )
    return tables


# PostgreSQL information_schema types that hide the real type; the offline
# export's ``data_type`` (udt_name: ``_int4``, ``halfvec``) names it (#274).
_OPAQUE_PG_TYPES = {"ARRAY", "USER-DEFINED"}


def _native_type(c: dict) -> str:
    column_type = c.get("column_type")
    if column_type in _OPAQUE_PG_TYPES and c.get("data_type"):
        return str(c["data_type"])
    return str(column_type or c.get("data_type", ""))


def _numeric_meta(c: dict, new_key: str, old_key: str) -> Any:
    """``c[new_key]``, falling back to ``c[old_key]`` when the former is absent.

    An offline collection captured before #156 fixed the SQL scripts has
    Oracle precision/scale under the old keys (``data_precision``/
    ``data_scale`` -- Oracle's own catalog column names, read verbatim before
    the generic keys the shared builder here reads existed). Falling back
    means those files still get exact types rather than reverting to the
    pre-#156 "numeric_precision is just always missing" behavior.
    """
    v = c.get(new_key)
    return v if v is not None else c.get(old_key)


def _build_columns(raw: list[dict]) -> list[Column]:
    return [
        Column(
            column_name=c["column_name"],
            ordinal_position=c.get("ordinal_position"),
            data_type=_native_type(c),
            normalized_data_type=_TYPE_MAP.get(c.get("data_type", "")),
            max_length=c.get("max_length"),
            max_value_bytes=c.get("max_value_bytes"),
            numeric_precision=_numeric_meta(c, "numeric_precision", "data_precision"),
            numeric_scale=_numeric_meta(c, "numeric_scale", "data_scale"),
            # PostgreSQL only (#292); other engines' rows carry no such key.
            datetime_precision=c.get("datetime_precision"),
            # Cross-engine boolean coercion:
            # MySQL/PostgreSQL emit 'YES'/'NO'; Oracle emits 'Y'/'N'.
            # Previously only matched 'YES' exactly, so Oracle 'Y' columns
            # (nullable) were silently marked NOT NULL — silent data
            # corruption on ~82% of a typical Oracle schema.
            nullable=_is_truthy(c.get("is_nullable", "YES")),
            default_value=c.get("column_default"),
            # Auto-increment detection: MySQL uses `extra='auto_increment'`,
            # Oracle 12c+ emits `is_identity: YES` for IDENTITY columns.
            # Accept either source.
            is_auto_increment=(
                _is_truthy(c.get("is_identity")) or "auto_increment" in (c.get("extra") or "")
            ),
            # #2276: the MySQL family's, only where the column's collation differs from its
            # table's (the script and the live query leave them null otherwise).
            character_set=_charset_name(c.get("character_set_name")),
            collation=_charset_name(c.get("collation_name")),
        )
        for c in raw
    ]


def _charset_name(value: Any) -> str | None:
    """A character set or collation name as the server reports it, or None: missing, blank,
    the client's NULL, or longer than any name (the contract's 64), which step 1 never
    carries anyway."""
    text = _text_or_none(value)
    return text if text and text.upper() != "NULL" and len(text) <= 64 else None


def source_charset(raw: object) -> dict[str, Any]:
    """``SourceDatabase``'s default character set and collation from what a collection
    read (#2276): the offline script's metadata, a live stage's
    :meth:`~src.tools.database.mysql_tools.MySQLRemoteCollector.get_database_charset`; and
    each database's (``schemas``, #2531) when the offline script listed them."""
    if not isinstance(raw, Mapping):
        return {}
    kept: dict[str, Any] = {
        k: _charset_name(raw.get(k)) for k in ("default_character_set", "default_collation")
    }
    schemas = source_schemas(raw.get("schemas"))
    if schemas is not None:
        kept["schemas"] = schemas
    return {k: v for k, v in kept.items() if v is not None}


def source_schemas(raw: object) -> list[SourceSchema] | None:
    """Each database's default character set and collation, as the MySQL script lists them
    in ``metadata.schemas`` (#2531), sorted by name; None when the collection lists none (a
    collection written before #2531). An entry with no usable name is skipped, and a name
    listed twice keeps its first entry."""
    if not isinstance(raw, list):
        return None
    schemas: dict[str, SourceSchema] = {}
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        name = _text_or_none(entry.get("schema_name"))
        if not name or name in schemas:
            continue
        schemas[name] = SourceSchema(
            schema_name=name,
            default_character_set=_charset_name(entry.get("default_character_set")),
            default_collation=_charset_name(entry.get("default_collation")),
        )
    return [schemas[k] for k in sorted(schemas)] if schemas else None


def _offline_query_log_source(engine: str) -> QueryLogSource:
    """Map source engine to its native query stats source for offline mode."""
    return {
        "mysql": QueryLogSource.performance_schema,
        "mariadb": QueryLogSource.performance_schema,
        "postgresql": QueryLogSource.pg_stat_statements,
        "sqlserver": QueryLogSource.dmv_query_stats,
        "oracle": QueryLogSource.v_dollar_sql,
    }.get(engine, QueryLogSource.performance_schema)


def _build_queries(
    raw: list[dict], query_log_source: QueryLogSource = QueryLogSource.performance_schema
) -> Queries:
    if not raw:
        return Queries(query_patterns=[])
    patterns = [
        QueryPattern(
            query_id=p["query_id"],
            query_text=p["query_text"],
            query_type=QueryType(
                "INSERT" if p.get("query_type") == "REPLACE" else (p.get("query_type") or "SELECT")
            ),
            frequency_per_hour=p["frequency_per_hour"],
            calls_per_second=p.get("calls_per_second"),
            rate_window_seconds=p.get("rate_window_seconds"),
            rate_window_basis=p.get("rate_window_basis"),
            rate_sample=p.get("rate_sample"),
            tables_accessed=p["tables_accessed"] or ["unknown"],
            execution_time_ms_avg=p.get("execution_time_ms_avg"),
            execution_time_ms_min=p.get("execution_time_ms_min"),
            execution_time_ms_max=p.get("execution_time_ms_max"),
            execution_time_ms_p50=p.get("execution_time_ms_p50"),
            execution_time_ms_p95=p.get("execution_time_ms_p95"),
            execution_time_ms_p99=p.get("execution_time_ms_p99"),
            total_time_ms=p.get("total_time_ms"),
            rows_returned_avg=p.get("rows_returned_avg"),
            rows_returned_p95=p.get("rows_returned_p95"),
            rows_examined_avg=p.get("rows_examined_avg"),
            rows_affected_avg=p.get("rows_affected_avg"),
            full_table_scans=p.get("full_table_scans"),
            range_scans=p.get("range_scans"),
            queries_without_index=p.get("queries_without_index"),
            queries_with_bad_index=p.get("queries_with_bad_index"),
            lock_time_ms=p.get("lock_time_ms"),
            lock_time_pct=p.get("lock_time_pct"),
            filter_columns=p.get("filter_columns"),
            sort_columns=p.get("sort_columns"),
            has_joins=p.get("has_joins"),
            join_count=p.get("join_count"),
            scan_efficiency_pct=p.get("scan_efficiency_pct"),
            has_aggregations=p.get("has_aggregations"),
            has_subqueries=p.get("has_subqueries"),
            parsed_facts=p.get("parsed_facts"),
            query_tags=p.get("query_tags") or [],
            query_tags_dropped=p.get("query_tags_dropped") or 0,
            # The routines the statement ran in (#1891); None when not collected.
            parent_routine_ids=p.get("parent_routine_ids"),
            # #1652: PostgreSQL's toplevel read backwards; None when not reported.
            nested=p.get("nested"),
            has_text_search=p.get("has_text_search"),
            text_search_type=p.get("text_search_type"),
            has_time_range_filter=p.get("has_time_range_filter"),
            errors=p.get("errors"),
            warnings=p.get("warnings"),
            first_seen=_normalize_datetime_str(p.get("first_seen")),
            last_seen=_normalize_datetime_str(p.get("last_seen")),
        )
        for p in raw
    ]
    return Queries(
        query_patterns=patterns,
        total_queries_analyzed=len(patterns),
        query_log_source=query_log_source,
    )


def _build_queries_from_aws(aws_patterns: list[dict], *, source_engine: str | None) -> Queries:
    if not aws_patterns:
        return Queries(query_patterns=[])
    patterns = [_dict_to_query_pattern(p, source_engine=source_engine) for p in aws_patterns]
    return Queries(
        query_patterns=patterns,
        total_queries_analyzed=len(patterns),
        query_log_source=QueryLogSource.performance_insights,
    )


def _merge_into_queries(
    live_queries: Queries, aws_patterns: list[dict], *, source_engine: str | None
) -> Queries:
    if not aws_patterns:
        return live_queries
    existing = {p.query_id: p for p in live_queries.query_patterns}
    for aq in aws_patterns:
        qid = aq["query_id"]
        if qid in existing:
            p = existing[qid]
            # PI has full SQL text — replace truncated performance_schema text
            pi_text = aq.get("query_text", "")
            if pi_text and len(pi_text) > len(p.query_text):
                p.query_text = pi_text
                # The stored facts are the text's (#934): the new text's, read the same way.
                p.parsed_facts = aq.get("parsed_facts")
            # Both texts' leading comment tags, this pattern's first (#1180). A tag
            # both sides dropped counts twice: only whether any was dropped is exact.
            tags = QueryTags()
            tags.add(p.query_tags, p.query_tags_dropped)
            tags.add(aq.get("query_tags") or [], aq.get("query_tags_dropped") or 0)
            p.query_tags, p.query_tags_dropped = tags.tags, tags.dropped
            if p.calls_per_second is None and aq.get("calls_per_second"):
                p.calls_per_second = aq["calls_per_second"]
            if p.db_load_contribution_percent is None and aq.get("db_load_contribution_percent"):
                p.db_load_contribution_percent = aq["db_load_contribution_percent"]
        else:
            existing[qid] = _dict_to_query_pattern(aq, source_engine=source_engine)
    return Queries(
        query_patterns=list(existing.values()),
        total_queries_analyzed=len(existing),
        query_log_source=live_queries.query_log_source or QueryLogSource.performance_schema,
    )


def _dict_to_query_pattern(d: dict, *, source_engine: str | None) -> QueryPattern:
    """Convert a raw query-stats dict (DMV/V$/PI/etc.) into a QueryPattern.

    Pass-through is generous: any field present in ``d`` flows into the
    QueryPattern; absent fields stay None. Engine-specific tools populate
    different fields (e.g. SQL Server fills ``avg_logical_reads`` and
    percentiles, while AWS PI fills ``db_load_contribution_percent`` and
    ``wait_events``). Adding a new field here is non-breaking.
    """
    query_text = d.get("query_text", "")
    return QueryPattern(
        query_id=d["query_id"],
        query_text=query_text,
        query_type=d.get("query_type"),
        frequency_per_hour=d.get("frequency_per_hour", 0),
        calls_per_second=d.get("calls_per_second"),
        rate_window_seconds=d.get("rate_window_seconds"),
        rate_window_basis=d.get("rate_window_basis"),
        rate_sample=d.get("rate_sample"),
        tables_accessed=d.get("tables_accessed") or ["unknown"],
        # Latency
        execution_time_ms_avg=d.get("execution_time_ms_avg"),
        execution_time_ms_min=d.get("execution_time_ms_min"),
        execution_time_ms_max=d.get("execution_time_ms_max"),
        execution_time_ms_p50=d.get("execution_time_ms_p50"),
        execution_time_ms_p95=d.get("execution_time_ms_p95"),
        execution_time_ms_p99=d.get("execution_time_ms_p99"),
        total_time_ms=d.get("total_time_ms"),
        # Rows
        rows_affected_avg=d.get("rows_affected_avg"),
        rows_returned_avg=d.get("rows_returned_avg"),
        rows_returned_p95=d.get("rows_returned_p95"),
        rows_examined_avg=d.get("rows_examined_avg"),
        # Engine-neutral SQL Server / Oracle fields
        avg_cpu_time_ms=d.get("avg_cpu_time_ms"),
        avg_logical_reads=d.get("avg_logical_reads"),
        avg_physical_reads=d.get("avg_physical_reads"),
        cache_hit_ratio_pct=d.get("cache_hit_ratio_pct"),
        # Pattern flags
        filter_columns=d.get("filter_columns"),
        sort_columns=d.get("sort_columns"),
        has_joins=d.get("has_joins"),
        join_count=d.get("join_count"),
        has_aggregations=d.get("has_aggregations"),
        has_subqueries=d.get("has_subqueries"),
        parsed_facts=d.get("parsed_facts"),
        query_tags=d.get("query_tags") or [],
        query_tags_dropped=d.get("query_tags_dropped") or 0,
        # The routines the statement ran in (#1891); None when the collection has none.
        parent_routine_ids=d.get("parent_routine_ids"),
        nested=d.get("nested"),
        has_text_search=d.get("has_text_search"),
        text_search_type=d.get("text_search_type"),
        # A collector that read the flag keeps its answer, False included: the live
        # collectors read it with comments and literals blanked (#1420). Only a pattern
        # with no flag falls back to the text, read in the source dialect (#1743).
        has_time_range_filter=(
            d["has_time_range_filter"]
            if d.get("has_time_range_filter") is not None
            else _detect_time_range(query_text, source_engine)
        ),
        # Timestamps + counters
        first_seen=_normalize_datetime_str(d.get("first_seen")),
        last_seen=_normalize_datetime_str(d.get("last_seen")),
        errors=d.get("errors"),
        warnings=d.get("warnings"),
        # PI-only
        db_load_contribution_percent=d.get("db_load_contribution_percent"),
        wait_events=d.get("wait_events"),
    )


def _detect_time_range(sql: str, source_engine: str | None) -> bool:
    """Whether ``sql`` filters on a time range, for a pattern that carries no flag.

    The text is read as ``source_engine`` runs it (#1743, :func:`live_sql.time_range_text`):
    comments blanked, every date, time or number literal kept and every other literal
    emptied, so a time-range predicate inside a comment or a string is none. With no
    dialect known (no engine, or one the span grammar does not read) the whole text is
    read, as before.
    """
    import re

    if span_dialect(source_engine):
        sql = live_sql.time_range_text(sql, source_engine or "")
    if re.search(
        r"\b(NOW\s*\(\s*\)|CURRENT_TIMESTAMP|CURRENT_DATE|CURDATE\s*\(\s*\)|now\s*\(\s*\))\s*[-+]\s*(INTERVAL|[\?\$])",
        sql,
        re.I,
    ):
        return True
    if re.search(r"\bBETWEEN\s+'?\d{4}-\d{2}-\d{2}", sql, re.I):
        return True
    if re.search(r"[<>]=?\s+'?\d{4}-\d{2}-\d{2}", sql, re.I):
        return True
    if re.search(
        r"\b(date|time|created|updated|timestamp)\w*\b\s*(BETWEEN|[<>]=?)\s*[\?\$]", sql, re.I
    ):
        return True
    return False


def _build_rds_metadata(raw: dict | None) -> RDSInstanceMetadata | None:
    if not raw or not raw.get("available"):
        return None
    clean = {
        k: v
        for k, v in raw.items()
        if k not in ("available", "engine", "engine_version", "error", "resource_arn")
    }
    return RDSInstanceMetadata(**clean)


def _build_cloudwatch(raw: dict | None) -> RDSCloudWatchMetrics | None:
    if not raw:
        return None
    kwargs = {}
    for key, val in raw.items():
        if isinstance(val, dict):
            if key == "free_storage_space_gb":
                kwargs[key] = val.get("avg")
            else:
                kwargs[key] = MetricStats(**val)
        else:
            kwargs[key] = val
    return RDSCloudWatchMetrics(**kwargs)


def _enrich_patterns_from_pi_and_cw(
    queries: Queries, pi_counters: dict, cw_raw: dict, em_data: dict | None = None
):
    """
    Enrich query patterns with instance-level metrics from PI counters and CloudWatch.
    These are instance-wide values applied to all patterns (not per-query).
    """
    if not queries.query_patterns:
        return

    # PI counter metrics → cross-DB fields
    blks_hit = pi_counters.get("buffer_pool_hits")
    blks_read = pi_counters.get("buffer_pool_reads_from_disk")
    logical_reads = pi_counters.get("buffer_pool_read_requests")
    tmp_disk = pi_counters.get("tmp_disk_tables")
    tmp_total = pi_counters.get("tmp_tables")

    # CloudWatch → io times and read/write ratio
    read_lat = cw_raw.get("read_latency_ms", {})
    write_lat = cw_raw.get("write_latency_ms", {})
    read_iops = cw_raw.get("read_iops", {})
    write_iops = cw_raw.get("write_iops", {})

    io_read_ms = read_lat.get("avg") if isinstance(read_lat, dict) else None
    io_write_ms = write_lat.get("avg") if isinstance(write_lat, dict) else None
    r_iops = read_iops.get("avg", 0) if isinstance(read_iops, dict) else 0
    w_iops = write_iops.get("avg", 0) if isinstance(write_iops, dict) else 0
    rw_ratio = round(r_iops / (r_iops + w_iops) * 100, 1) if (r_iops + w_iops) > 0 else None

    # The instance-wide buffer-cache hit ratio is not copied onto the queries (#1197):
    # a query's ``cache_hit_ratio_pct`` is only ever its own figure, and the instance's
    # ratio travels once, unrounded, in ``metrics.source_host`` (``_build_source_host``),
    # so a cost estimate can say which of the two it used.
    for p in queries.query_patterns:
        if p.shared_blks_hit is None and blks_hit is not None:
            p.shared_blks_hit = int(blks_hit)
        if p.shared_blks_read is None and blks_read is not None:
            p.shared_blks_read = int(blks_read)
        if p.avg_logical_reads is None and logical_reads is not None:
            p.avg_logical_reads = round(logical_reads, 2)
        if p.avg_physical_reads is None and blks_read is not None:
            p.avg_physical_reads = round(blks_read, 2)
        if p.io_read_time_ms is None and io_read_ms is not None:
            p.io_read_time_ms = round(io_read_ms, 4)
        if p.io_write_time_ms is None and io_write_ms is not None:
            p.io_write_time_ms = round(io_write_ms, 4)
        if p.temp_blocks_read is None and tmp_disk is not None:
            p.temp_blocks_read = int(tmp_disk)
        if p.temp_blocks_written is None and tmp_total is not None:
            p.temp_blocks_written = int(tmp_total)
        if p.read_write_ratio_pct is None and rw_ratio is not None:
            p.read_write_ratio_pct = rw_ratio

    # Enhanced Monitoring: estimate avg_cpu_time_ms per query
    # Formula: (cpu_pct/100) * num_vcpus * 1000ms * interval / total_queries_in_interval
    if em_data and em_data.get("available"):
        avg_cpu_pct = em_data.get("avg_cpu_pct", 0)
        num_vcpus = em_data.get("num_vcpus", 1)
        total_qps = sum(p.calls_per_second or 0 for p in queries.query_patterns)
        if total_qps > 0:
            # Total CPU ms/sec used by mysqld = cpu_pct/100 * vcpus * 1000
            cpu_ms_per_sec = (avg_cpu_pct / 100) * num_vcpus * 1000
            avg_cpu_per_query = cpu_ms_per_sec / total_qps
            for p in queries.query_patterns:
                if p.avg_cpu_time_ms is None:
                    p.avg_cpu_time_ms = round(avg_cpu_per_query, 4)


def _whole(value: object) -> int | None:
    try:
        number = int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number >= 0 else None


def _gigabytes(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _live_os_stats(schema_raw: object) -> dict | None:
    """The host figures a live collector read from the database's own views (#1224)."""
    stats = schema_raw.get("os_stats") if isinstance(schema_raw, dict) else None
    return stats if isinstance(stats, dict) else None


def _build_source_host(
    parsed: dict, rds_meta: RDSInstanceMetadata | None = None
) -> SourceHost | None:
    """The instance-wide buffer-cache and host figures of a parsed collection (#1197).

    ``parsed`` is :func:`src.tools.database.offline_parser.parse_offline_collection`'s
    output, or a live collector's ``{"global_stats": pi_counters}`` (the database's own
    global stats, or the Performance Insights counters, with the same keys). The hit
    ratio is computed from the counts, not taken from a percent rounded to 2 places
    (wordpress' 99.99993% would read 100%, a read never missing). No reads, or more
    reads from disk than reads, is no ratio rather than 0%. Only when the counts are
    not reported at all is the given ``cache_hit_ratio_pct`` used (Performance
    Insights reports the rate itself). A host figure that is not a number in range is
    left out. None when nothing usable was reported.

    ``rds_meta`` (live and DDL modes, #1224): an RDS source's instance class gives the
    vCPU count and memory when the database's own views gave none (a figure the
    database reported wins). Nothing is estimated: a figure neither source has stays
    empty.
    """
    stats = parsed.get("global_stats") or {}
    os_stats = parsed.get("os_stats") or {}
    requests = _whole(stats.get("buffer_pool_read_requests"))
    from_disk = _whole(stats.get("buffer_pool_reads_from_disk"))
    ratio = None
    if requests and from_disk is not None and from_disk <= requests:
        ratio = round((requests - from_disk) / requests * 100, 6)
    else:
        if stats.get("buffer_pool_read_requests") is None:
            ratio = percent_or_none(stats.get("cache_hit_ratio_pct"))
        requests = from_disk = None
    host = SourceHost(
        buffer_cache_hit_ratio_pct=ratio,
        buffer_cache_read_requests=requests,
        buffer_cache_reads_from_disk=from_disk,
        cpu_count=_whole(os_stats.get("cpu_count")) or None,
        physical_memory_gb=_gigabytes(os_stats.get("physical_memory_gb")),
        committed_memory_gb=_gigabytes(os_stats.get("committed_memory_gb")),
    )
    if rds_meta is not None:
        if host.cpu_count is None and rds_meta.vcpu_count:
            host.cpu_count = rds_meta.vcpu_count
        if host.physical_memory_gb is None and rds_meta.memory_gb:
            host.physical_memory_gb = rds_meta.memory_gb
    if all(v is None for v in host.model_dump().values()):
        return None
    return host


def _build_metrics(
    queries: Queries,
    cw: RDSCloudWatchMetrics | None,
    source_host: SourceHost | None = None,
) -> Metrics:
    patterns = queries.query_patterns
    times = [p.execution_time_ms_avg for p in patterns if p.execution_time_ms_avg is not None]
    p95s = [p.execution_time_ms_p95 for p in patterns if p.execution_time_ms_p95 is not None]
    p99s = [p.execution_time_ms_p99 for p in patterns if p.execution_time_ms_p99 is not None]
    total_freq = sum(p.frequency_per_hour for p in patterns)

    perf = PerformanceMetrics(
        avg_query_time_ms=sum(times) / len(times) if times else None,
        p50_query_time_ms=sorted(times)[len(times) // 2] if times else None,
        p95_query_time_ms=max(p95s) if p95s else None,
        p99_query_time_ms=max(p99s) if p99s else None,
        queries_per_second=total_freq / 3600 if total_freq else None,
    )

    # Enrich from CloudWatch data
    if cw:
        if cw.database_connections:
            perf.active_connections_avg = cw.database_connections.avg
            perf.active_connections_max = cw.database_connections.max
        if cw.read_iops:
            perf.read_iops_avg = cw.read_iops.avg
        if cw.write_iops:
            perf.write_iops_avg = cw.write_iops.avg
        if cw.network_receive_throughput_mbps and cw.network_transmit_throughput_mbps:
            perf.network_throughput_mbps_avg = (cw.network_receive_throughput_mbps.avg or 0) + (
                cw.network_transmit_throughput_mbps.avg or 0
            )

    return Metrics(performance_metrics=perf, rds_cloudwatch_metrics=cw, source_host=source_host)


# ---------------------------------------------------------------------------
# View / Procedure / Trigger builders
# ---------------------------------------------------------------------------


def _build_views(raw: list[dict], engine: str | None = None) -> list[View] | None:
    if not raw:
        return None
    from src.agents.collector.view_sources import VIEW_ENGINES, view_fields, view_id

    return [
        View(
            view_id=view_id(v) if engine in VIEW_ENGINES else str(v.get("view_name", "")),
            view_name=v.get("view_name", ""),
            definition=v.get("definition") or "",
            is_updatable=v.get("is_updatable", "NO") == "YES",
            # #2082: what step 1 needs to create the view again (its CREATE is kept apart)
            **view_fields(v),
        )
        for v in raw
    ]


def _build_procedures(raw: list[dict]) -> list[Procedure] | None:
    if not raw:
        return None
    return [
        Procedure(
            procedure_id=p.get("routine_name", ""),
            procedure_name=p.get("routine_name", ""),
            procedure_type=(
                ProcedureType.FUNCTION
                if p.get("routine_type") == "FUNCTION"
                else ProcedureType.PROCEDURE
            ),
            schema_name=_text_or_none(p.get("schema_name")),
            definition=p.get("definition"),
            # #471: the collection's routine language (e.g. PLPGSQL, C, TSQL), which the
            # relational-move gap check reads.
            language=_text_or_none(p.get("language")),
            return_type=p.get("return_type"),
            # #1482: the sql_mode MySQL parses this body under (its own, not the server's).
            sql_mode=_text_or_none(p.get("sql_mode")),
            # #1652: the execution count the engine keeps, when the collection read it,
            # and the routine-migration fields (owner, dependencies, body status).
            execution_stats=execution_stats(p),
            **procedure_fields(p),
        )
        for p in raw
    ]


def _build_triggers(raw: list[dict]) -> list[Trigger] | None:
    """The offline path's (and MySQL's and MariaDB's live) triggers: every DML trigger
    with its timing and events in any source spelling (#1651); a trigger with no DML
    event (LOGON, DDL, STARTUP, TRUNCATE), no known timing or no table is skipped."""
    if not raw:
        return None

    triggers = []
    skipped: list[dict] = []
    # #1652: the MySQL trigger each one follows (its action_order predecessor).
    follows = trigger_follows([t for t in raw if isinstance(t, dict)])
    for t in raw:
        shape = dml_trigger(t)
        if shape is None:
            skipped.append(t)
            continue
        events, timing = shape
        table = str(t.get("table_name") or "")
        triggers.append(
            Trigger(
                trigger_id=t.get("trigger_name", ""),
                trigger_name=t.get("trigger_name", ""),
                schema_name=_text_or_none(t.get("schema_name")),
                table_id=table,
                event_type=TriggerEventType(events[0]),
                events=[TriggerEventType(e) for e in events],
                timing=TriggerTiming(timing),
                **trigger_shape_fields(t),
                sql_mode=_text_or_none(t.get("sql_mode")),
                **trigger_fields(
                    t,
                    follows.get(
                        (str(t.get("schema_name") or ""), table, str(t.get("trigger_name") or ""))
                    ),
                ),
            )
        )

    log_skipped_triggers(logger, skipped)
    return triggers or None


def trigger_shape_fields(t: Mapping[str, Any]) -> dict[str, Any]:
    """``Trigger`` keyword arguments every builder reads the same way from a raw row
    (#1652): its orientation (any spelling: 'ROW', 'BEFORE EACH ROW'), its body, its
    enabled flag (any spelling: 1, 'ENABLED', PostgreSQL 'O') and PostgreSQL's exact
    enable mode (#2071), the function it executes
    (PostgreSQL: from its function signature or its EXECUTE FUNCTION clause) and the
    execution count the engine keeps."""
    return {
        "for_each": trigger_for_each(t.get("for_each") or t.get("timing")),
        "definition": t.get("definition"),
        "is_enabled": trigger_enabled(t.get("is_enabled")),
        "enabled_mode": trigger_enabled_mode(trigger_mode_source(t)),
        "function_id": trigger_function_name(
            f"EXECUTE FUNCTION {t['function_signature']}"
            if t.get("function_signature")
            else t.get("definition")
        ),
        "execution_stats": execution_stats(t),
    }


def _build_events(raw: object) -> list[ScheduledEvent] | None:
    """MySQL scheduled events (#1652); None when the collection lists none."""
    events = [
        ScheduledEvent(**event_fields(e))
        for e in (raw if isinstance(raw, list) else [])
        if isinstance(e, dict) and e.get("event_name")
    ]
    return events or None


# ---------------------------------------------------------------------------
# Output builder
# ---------------------------------------------------------------------------


def source_settings(raw: object) -> SourceSettings | None:
    """The source settings a collection reported (#1482), as the contract keeps them:
    only the ones the SQL scanners read, each as the server's text; ``None`` when it
    reported none."""
    if not isinstance(raw, Mapping):
        return None
    kept = {
        key: str(raw[key])
        for key in ("sql_mode", "standard_conforming_strings")
        if raw.get(key) is not None
    }
    return SourceSettings(**kept) if kept else None


def source_extensions(raw: object) -> list[SourceExtension] | None:
    """The installed extensions a collection reported (#1078), as the contract keeps
    them: each named entry once, its name lower case, in the order given; ``None`` when
    the collection has no extension list (not read), ``[]`` when it read none. An entry
    the contract refuses (a hand-made offline file's name or version past its limit) is
    dropped with a warning naming its position, so it costs that entry only."""
    if not isinstance(raw, list):
        return None
    out: list[SourceExtension] = []
    seen: set[str] = set()
    for position, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("name") or "").strip().lower()
        if not name or name in seen:
            continue
        version = entry.get("version")
        try:
            extension = SourceExtension(
                name=name, version=str(version) if version not in (None, "") else None
            )
        except ValidationError as exc:
            logger.warning(
                "extension entry %d dropped: the contract refuses its %s",
                position,
                " and ".join(sorted({str(e["loc"][0]) for e in exc.errors()})),
            )
            continue
        seen.add(name)
        out.append(extension)
    return out


def source_enum_types(raw: object) -> list[SourceEnumType] | None:
    """The PostgreSQL enum types a collection reported (#1834), labels in the order given;
    ``None`` when the collection has no enum list (not read), ``[]`` when it read none. An
    entry with no name, a labels value that is not a list of strings, or one the contract
    refuses is dropped with a warning naming its position, never its text."""
    if not isinstance(raw, list):
        return None
    out: list[SourceEnumType] = []
    for position, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            continue
        labels = entry.get("labels")
        if not isinstance(labels, list) or not all(isinstance(x, str) for x in labels):
            logger.warning(
                "enum type entry %d dropped: its labels are not a list of strings", position
            )
            continue
        try:
            out.append(SourceEnumType(schema_name=str(entry.get("schema_name") or ""),
                                      type_name=str(entry.get("type_name") or ""), labels=labels))  # fmt: skip
        except ValidationError as exc:
            logger.warning(
                "enum type entry %d dropped: the contract refuses its %s",
                position,
                " and ".join(sorted({str(e["loc"][0]) for e in exc.errors()})),
            )
    return out


def _build_output(
    inp: CollectorInput,
    start: float,
    *,
    version,
    db_size,
    tables,
    queries,
    metrics,
    rds_meta,
    views=None,
    procedures=None,
    triggers=None,
    non_dml_triggers=None,
    engines_in_use=None,
    database_name: str | None = None,
    settings: object = None,
    query_capture: QueryCapture | None = None,
    extensions: object = None,
    enum_types: object = None,
    events: list[ScheduledEvent] | None = None,
    routine_stats_source: object = None,
    routine_capture: object = None,
    server_counters: object = None,
    charset: object = None,
) -> CollectorOutputContract:
    """``engines_in_use`` (#949): the engine ids an offline collection records as
    already running next to the source; anything but a list of strings is ignored.
    ``database_name``: the collected database's name, the table ids' qualifier
    (#1572); ``inp.database_name`` when not given. ``settings``: the source settings the
    collection read (``sql_mode``, ``standard_conforming_strings``, #1482), kept as
    :func:`source_settings` reads them. ``query_capture``: the statement cap, minimum
    execution count and count a live collection captured (#384). ``extensions``: the
    installed extensions an offline PostgreSQL collection lists (#1078), kept as
    :func:`source_extensions` reads them. ``enum_types``: an offline PostgreSQL
    collection's enum types and labels (#1834), kept as :func:`source_enum_types` reads them.
    ``events``: MySQL scheduled events; ``non_dml_triggers``: the triggers the DML list
    cannot hold (#2023);
    ``routine_stats_source``: how routine execution counts were read; ``routine_capture``:
    how routine bodies were read (#1652); ``server_counters``: the server's uptime, reset
    age and own statement count (#1991); ``charset``: the database's default character set
    and collation (#2276), kept as :func:`source_charset` reads them; each ignored when it
    is not one."""
    elapsed = time.monotonic() - start
    output = CollectorOutputContract(
        job_id=inp.job_id,
        metadata=Metadata(
            collection_timestamp=datetime.now(UTC),
            collector_version=COLLECTOR_VERSION,
            collection_duration_seconds=round(elapsed, 2),
            source_database=SourceDatabase(
                engine=inp.engine.value,  # type: ignore[arg-type]
                version=version,
                hostname=inp.cluster_endpoint,
                database_name=database_name or inp.database_name,
                database_size_gb=db_size,
                deployment_type=DeploymentType.rds_instance if inp.aws_config else None,
                rds_instance_metadata=rds_meta,
                settings=source_settings(settings),
                **source_charset(charset),
            ),
            engines_in_use=(
                [e for e in engines_in_use if isinstance(e, str)]
                if isinstance(engines_in_use, list)
                else []
            ),
            query_capture=query_capture,
            extensions=source_extensions(extensions),
            routine_stats_source=routine_stats_status(routine_stats_source),
            routine_capture=routine_capture_model(routine_capture),
            server_counters=server_counters_model(server_counters),
        ),
        database_schema=Schema(
            tables=tables,
            views=views,
            procedures=procedures,
            triggers=triggers,
            enum_types=source_enum_types(enum_types),
            events=events,
            non_dml_triggers=non_dml_triggers,
        ),
        queries=queries,
        metrics=metrics,
    )
    # #1875: a statement on a view is scored on the view's base tables.
    resolved: CollectorOutputContract = apply_view_lineage(output, inp.engine.value)
    return resolved


def _build_cred_mgr(inp: CollectorInput) -> AWSCredentialManager | None:
    if not inp.aws_config:
        return None
    return AWSCredentialManager(
        region=inp.aws_config.region,
        role_arn=inp.aws_config.assume_role_arn,
        external_id=inp.aws_config.external_id,
    )
