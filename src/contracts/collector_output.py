# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
CollectorOutputContract Pydantic Models
Version: 3.4
Last Modified: 2026-10-18
Description: Output contract for all Collector agents with RDS-specific enhancements

Version History:
- 3.0: Prior version.
- 3.1 (#156): Added Column.numeric_precision/numeric_scale (optional) and the
  NormalizedDataType.floating_point enum value - both backward-compatible
  additions (MINOR per docs/contracts/agent-contracts-spec.md: new optional
  field, new enum value).
- 3.2 (2026-10-16, #949): Added optional ``Metadata.engines_in_use``: the AWS
  database engines (engine ids such as ``elasticache``) the application already
  runs today next to its source. Only these, and the source engine itself, can be
  retired for a saving; an engine the plan analysed and dropped never is.
  Backward compatible: defaults to empty (the source is the only engine running).
- 3.3 (2026-10-17, #934): Added optional ``QueryPattern.parsed_facts``.
- 3.4 (2026-10-18, #471): Added optional ``Table.storage_engine`` and
  ``Table.collation`` (the MySQL family reports both), read by the relational-move gap
  check. Backward compatible: both default to None (not reported), and a rule that
  needs them then finds nothing.
- 3.5 (2026-10-21, #1180): Added optional ``QueryPattern.query_tags`` (each distinct
  leading-comment text of every row merged into the shape, in first-seen order) and
  ``QueryPattern.query_tags_dropped`` (how many tags the count and length caps dropped),
  so a caller can join a statement to its own code. Backward compatible: both default to
  empty (no tags).
- 3.6 (2026-10-24, #1197): Added optional ``Metrics.source_host``: the instance-wide
  buffer-cache hit ratio (and the counts it comes from) and the host CPU count and
  memory the collection script reported. Backward compatible: defaults to None (not
  reported), and a cost estimate then has no collection-wide hit ratio to fall back on.
- 4.0 (2026-10-25, #387): Removed Table.sample_data: no collector reads table rows;
  older collector outputs load through a MAJOR 3 adapter that drops their rows.
  Descriptions no longer claim an anonymization nothing performs.
- 4.1 (2026-10-25, #293): Added IndexType members spgist and brin, PostgreSQL access
  methods the collectors already capture; they used to be coerced to other offline and
  rejected live.
- 4.2 (2026-10-27, #295): Added optional ``has_expressions``, ``index_expressions`` and
  ``index_def`` to ``Index``; ``columns`` may now be empty, for an index whose every key
  is an expression (PostgreSQL expression keys, MySQL 8 functional key parts, Oracle
  function-based keys).
- 4.3 (2026-10-27, #1625): QueryPattern.query_text, query_tags and the view, procedure
  and trigger definitions hold no literal value: each is redacted in the source dialect
  when built, ingested or read (#1625). No field is added or removed; an older output
  loads with its text redacted.
- 4.4 (2026-10-28, #1623): Added optional Index.prefix_lengths, the per-column key
  prefix length (MySQL SUB_PART).
- 5.0 (2026-10-28, #1636): Table.row_count may be None: the source has no count for the
  table (#1636); a 0 is an empty table. Added optional Table.row_count_basis (exact or
  estimate) and Table.stats_analyzed_at (when the source last refreshed the statistics).
  Older outputs load through a MAJOR 4 adapter that reads each count again by the
  per-engine rule (src.shared.row_counts): a 0 from a source that cannot tell empty from
  unknown becomes None, SQL Server's stays 0.
- 5.1 (2026-10-28, #1482): Added optional SourceDatabase.settings (sql_mode,
  standard_conforming_strings) and Procedure.sql_mode / Trigger.sql_mode: the source's
  string settings the SQL facts read (redaction masks both readings). Backward
  compatible: all default to None (each engine's defaults).
- 5.2 (2026-11-02, #292): Added optional ``Column.datetime_precision``:
  fractional-seconds digits of a PostgreSQL time type (#292). Backward compatible:
  defaults to None (not reported).
- 5.3 (2026-11-03, #384): Added optional ``Metadata.query_capture`` (``QueryCapture``):
  the statement cap (None: no cap), the minimum execution count, how many statements the
  collection captured and chose from, whether a cap cut it, a failed statement query's
  error, and the writes a cap dropped per table (#384). Backward compatible: defaults to
  None (the collection does not record them).
- 5.4 (2026-11-04, #1078): Added optional ``Metadata.extensions`` (``SourceExtension``:
  name, version): the extensions installed in the source database, PostgreSQL's
  pg_extension, read by the relational-move gap check. Backward compatible: defaults to
  None (not collected), and the extension gap rules then find nothing.
- 5.5 (2026-11-05, #1875): Added optional ``View.referenced_views``,
  ``View.lineage_status``, ``View.lineage_reason``, ``QueryPattern.views_read`` (new
  ``ViewRead``), ``QueryPattern.view_resolved_text``, ``QueryPattern.view_text_form``
  and ``QueryPattern.view_text_fallback``; the collector now fills
  ``View.referenced_tables`` and resolves a statement on a view to its base tables.
  Backward compatible: every new field defaults to None.
- 5.6 (2026-11-05, #1651): Optional Trigger.events: every DML event a trigger fires on
- 5.7 (2026-11-06, #1893): Added optional ``QueryPattern.rate_window_seconds`` and
  ``QueryPattern.rate_window_basis`` (observed, uptime, stats_reset or assumed_24h): the
  window each statement's execution count was divided by for its rates, and how it was
  chosen. Backward compatible: both default to None (not recorded).
- 5.8 (2026-11-06, #1908): Added "sampled" to ``QueryPattern.rate_window_basis`` and
  optional ``QueryPattern.rate_sample`` (``StatementRateSample``: status, first_count,
  second_count, elapsed_seconds): a statement's rate over the time between two snapshots
  of the counters, and why it kept the single-snapshot rate when it did. Backward
  compatible: rate_sample defaults to None (one snapshot).
- 5.9 (2026-11-06, #1891): Added optional ``QueryPattern.parent_routine_ids``: the
  procedures, functions or triggers whose body a statement ran in (SQL Server's
  ``sys.dm_exec_sql_text(sql_handle).objectid``, in the offline script and the live
  collector), so routing can place a statement on temporary objects with its procedure
  (#1891). Backward compatible: defaults to None (not recorded).
- 5.10 (2026-11-07, #1918): Added optional ``Column.max_value_bytes``: the longest
  stored value of a LOB column in bytes, measured by the PostgreSQL collection script,
  which sizes the step 1 DMS LobMaxSize. Since #2128 the MySQL and MariaDB script and
  live collector measure it too (``MAX(LENGTH(column))``); the shape is unchanged.
- 5.11 (2026-11-07, #1834): Added optional ``Schema.enum_types`` (``SourceEnumType``:
  schema_name, type_name, labels): PostgreSQL's enum types with their labels in sort
  order (pg_enum), so a same-engine step 1 keeps enum columns. Backward compatible:
  defaults to None (not collected), and step 1 then keeps TEXT for them.
- 5.12 (2026-11-08, #1652): Optional routine fields: Metadata.routine_stats_source
  (RoutineStatsSource) and Metadata.routine_capture (RoutineCapture, with
  parameters_counted); Trigger.function_id, owner, action_order, depends_on;
  Procedure.specific_name, owner, security_definer, depends_on; on procedures, triggers
  and Schema.events (ScheduledEvent, EventStatus): body_status (RoutineBodyStatus),
  body_status_reason, body_chars and body_exact (False: a MySQL CREATE rebuilt around a
  literal may not be exact); QueryPattern.nested. A PostgreSQL trigger's definition is
  now its whole CREATE TRIGGER (#1651's was the EXECUTE FUNCTION clause). Backward
  compatible: every new field defaults to None or empty
- 5.13 (2026-11-08, #1990): Added optional RDSCloudWatchMetrics.period_seconds and
  window_days, and MetricStats.datapoints and max_period_avg: the CloudWatch period, the
  window asked for, how many periods each metric's figures cover and the busiest
  period's Average, so a peak-to-average ratio and the days it is observed over are
  known. Backward compatible: all default to None.
- 5.14 (2026-11-08, #1991): Added optional ``Metadata.server_counters``
  (``ServerCounters``: uptime_seconds, stats_reset_seconds, read_at,
  statements_since_start): the server's uptime, statistics reset age and own statement
  count, which the rate window's representativeness check reads. Backward compatible:
  defaults to None (not read).
- 5.15 (2026-11-09, #2023): Optional Schema.non_dml_triggers (NonDmlTrigger,
  NonDmlTriggerScope): the triggers on no INSERT, UPDATE or DELETE that the DML list
  cannot hold, PostgreSQL's TRUNCATE-only and event triggers and a live Oracle
  collector's DDL, LOGON and STARTUP triggers, each with its scope, events, command
  tags, state, function and body status. Routing never reads them. Backward compatible:
  defaults to None (none collected)
- 5.16 (2026-11-09, #1933): RoutineCapture.privileges_not_seen also names SQL Server's
  VIEW_DEFINITION; the SQL Server and Oracle collections record routine_capture, and
  each routine's body_status, body_status_reason and body_chars. Backward compatible: no
  field added or removed
- 5.17 (2026-11-10, #2071): Trigger and NonDmlTrigger gain optional enabled_mode:
  PostgreSQL's exact tgenabled / evtenabled letter (O, D, R, A), next to is_enabled,
  which keeps its meaning; None for a collection that predates it and for engines with
  no such mode (#2071)
- 5.18 (2026-11-11, #2145): Added optional ``QueryCapture.query_shapes``: the query
  shapes held after literal variants merged; ``captured`` keeps the script's row count
  (additive, defaults to None).
- 5.19 (2026-11-18, #2082, #2227, #2276): Added optional ``Index.included_columns``: the
  columns a SQL Server index stores but does not key (``sys.index_columns.key_ordinal``
  0 on both the live and the offline path: INCLUDE columns, and the partitioning column
  SQL Server adds), kept out of ``columns`` so no key length counts them; and the
  ``IndexType`` value ``columnstore`` (SQL Server clustered and nonclustered
  columnstore, sys.indexes.type 5 and 6), which was read as btree. Backward compatible:
  included_columns defaults to None, and a collection saved before listed those columns
  in ``columns``; release notes: re-ingest the raw collection to split them. Added
  optional ``View.columns`` (``ViewColumn``: name and source type, in order),
  ``View.body_status`` (whether the view's CREATE went to the routine sources) and
  ``View.extension_owned`` and ``View.security_type`` (MySQL), read by the offline
  scripts and the live collectors alike, which step 1 reads to create the views again on
  Aurora (#2082). Backward compatible: all default to None (not read), and step 1 then
  creates no view. Added optional ``SourceDatabase.default_character_set`` and
  ``default_collation`` (MySQL family: the collected database's defaults,
  information_schema.SCHEMATA) and ``Column.character_set`` and ``Column.collation``
  (recorded only where a column's collation differs from its table's), in the offline
  script and the live collector alike, which step 1 carries into Aurora MySQL (#2276).
  Backward compatible: all default to None (not read), and step 1 then keeps the server
  defaults.
"""

import re
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    PrivateAttr,
    field_validator,
    model_validator,
)


class DatabaseEngine(str, Enum):
    mysql = "mysql"
    postgresql = "postgresql"
    mariadb = "mariadb"
    sqlserver = "sqlserver"
    oracle = "oracle"
    db2 = "db2"


class DeploymentType(str, Enum):
    rds_instance = "rds_instance"
    on_premises = "on_premises"
    ec2_self_managed = "ec2_self_managed"


class StorageType(str, Enum):
    gp2 = "gp2"
    gp3 = "gp3"
    io1 = "io1"
    io2 = "io2"
    magnetic = "magnetic"


class QueryLogSource(str, Enum):
    performance_insights = "performance_insights"
    performance_schema = "performance_schema"
    pg_stat_statements = "pg_stat_statements"
    slow_query_log = "slow_query_log"
    general_log = "general_log"
    query_store = "query_store"
    dmv_query_stats = "dmv_query_stats"
    v_dollar_sql = "v_dollar_sql"


class NormalizedDataType(str, Enum):
    """``decimal`` is exact (DECIMAL/NUMERIC/MONEY, Oracle NUMBER): precision and
    scale are significant and are carried in the column's own fields.
    ``floating_point`` is approximate (FLOAT/REAL/DOUBLE, Oracle BINARY_FLOAT /
    BINARY_DOUBLE): it never resolves to a constrained NUMERIC/DECIMAL target
    type, because that would misstate a float as exact (#156)."""

    string = "string"
    integer = "integer"
    decimal = "decimal"
    floating_point = "floating_point"
    boolean = "boolean"
    date = "date"
    datetime = "datetime"
    timestamp = "timestamp"
    binary = "binary"
    json = "json"
    xml = "xml"
    uuid = "uuid"
    text = "text"
    blob = "blob"


class IndexType(str, Enum):
    btree = "btree"
    hash = "hash"
    gist = "gist"
    gin = "gin"
    spgist = "spgist"
    brin = "brin"
    fulltext = "fulltext"
    spatial = "spatial"
    # SQL Server clustered and nonclustered columnstore (sys.indexes.type 5 and 6, #2227):
    # column-oriented storage with no key order; no Aurora engine has one.
    columnstore = "columnstore"
    other = "other"


class ForeignKeyAction(str, Enum):
    CASCADE = "CASCADE"
    SET_NULL = "SET NULL"
    NO_ACTION = "NO ACTION"
    RESTRICT = "RESTRICT"
    SET_DEFAULT = "SET DEFAULT"


class QueryType(str, Enum):
    SELECT = "SELECT"
    INSERT = "INSERT"
    UPDATE = "UPDATE"
    DELETE = "DELETE"
    MERGE = "MERGE"
    OTHER = "OTHER"


class ProcedureType(str, Enum):
    PROCEDURE = "PROCEDURE"
    FUNCTION = "FUNCTION"
    TRIGGER_FUNCTION = "TRIGGER_FUNCTION"


class ParameterMode(str, Enum):
    IN = "IN"
    OUT = "OUT"
    INOUT = "INOUT"


class TriggerEventType(str, Enum):
    INSERT = "INSERT"
    UPDATE = "UPDATE"
    DELETE = "DELETE"


class TriggerTiming(str, Enum):
    BEFORE = "BEFORE"
    AFTER = "AFTER"
    INSTEAD_OF = "INSTEAD OF"


class TriggerForEach(str, Enum):
    ROW = "ROW"
    STATEMENT = "STATEMENT"


class RoutineStatsStatus(str, Enum):
    """How a collection read procedure and trigger execution counts (#1652)."""

    tracked = "tracked"  # the engine keeps them and the collection read them
    not_tracked = "not_tracked"  # tracking is off, not permitted, or the engine keeps none
    offline = "offline"  # read from DDL alone: bodies, no counts


class RoutineStatsSource(BaseModel):
    status: RoutineStatsStatus = Field(..., description="How routine execution counts were read")
    reason: str | None = Field(
        None,
        max_length=500,
        description="Why, in one sentence (e.g. 'track_functions is none'); None when tracked",
    )


class RoutineBodyStatus(str, Enum):
    """Whether a routine's CREATE statement was collected (#1652). The statement
    itself is kept apart from this contract, in the job's routine sources."""

    collected = "collected"
    not_readable = "not_readable"  # the collection user may not read the body
    opted_out = "opted_out"  # the collection ran with include_routine_bodies = 0
    not_supported = "not_supported"  # no loadable CREATE can be made from the catalog


class RoutineDependency(BaseModel):
    kind: Literal["table", "view", "sequence", "function", "type", "trigger"] = Field(
        ..., description="What the routine depends on"
    )
    name: str = Field(
        ...,
        min_length=1,
        max_length=1024,
        description=(
            "The object's name as the source prints it: PostgreSQL regclass, regprocedure "
            "or regtype text; MySQL the trigger a trigger follows"
        ),
    )


class RoutineCapture(BaseModel):
    """How a collection read routine bodies (#1652)."""

    include_bodies: bool = Field(
        True, description="False: the collection ran with include_routine_bodies = 0"
    )
    routines_counted: int | None = Field(
        None,
        ge=0,
        description=(
            "Routines, triggers and events the server counts (MySQL); None when not "
            "reported. More than routines_listed means a list came back cut"
        ),
    )
    routines_listed: int | None = Field(
        None, ge=0, description="Routines, triggers and events the collection lists"
    )
    parameters_counted: int | None = Field(
        None,
        ge=0,
        description=(
            "MySQL: the routine parameters the server counts; None when not reported. "
            "Parameters it counts but the collection lacks mean the list came back cut, "
            "and no routine's CREATE is rebuilt from it"
        ),
    )
    privileges_not_seen: list[str] = Field(
        default_factory=list,
        description=(
            "Privileges that decide what is visible, not granted to the collection user "
            "directly (a role may still grant one): MySQL's SHOW_ROUTINE, TRIGGER and "
            "EVENT; SQL Server's VIEW_DEFINITION (#1933)"
        ),
    )

    @field_validator("privileges_not_seen")
    @classmethod
    def _privilege_names(cls, v: list[str]) -> list[str]:
        out = sorted({p.strip().upper() for p in v})
        for p in out:
            if not re.fullmatch(r"[A-Z_]+", p):
                raise ValueError(f"privileges_not_seen holds privilege names, got {p!r}")
        return out


class EventStatus(str, Enum):
    enabled = "enabled"
    disabled = "disabled"


class RDSInstanceMetadata(BaseModel):
    db_instance_identifier: str | None = Field(None, description="RDS instance identifier")
    instance_class: str | None = Field(
        None, description="Instance type (e.g., db.r5.xlarge, db.t3.medium)"
    )
    vcpu_count: int | None = Field(None, ge=1, description="Number of vCPUs")
    memory_gb: float | None = Field(None, ge=0, description="Memory in gigabytes")
    storage_type: StorageType | None = Field(None, description="EBS storage type")
    storage_size_gb: int | None = Field(None, ge=0, description="Allocated storage in GB")
    storage_iops: int | None = Field(
        None, ge=0, description="Provisioned IOPS (for io1/io2 storage)"
    )
    storage_throughput_mbps: int | None = Field(
        None, ge=0, description="Storage throughput in MB/s (for gp3)"
    )
    multi_az: bool | None = Field(None, description="Whether Multi-AZ is enabled")
    region: str | None = Field(None, description="AWS region")
    availability_zone: str | None = Field(None, description="Primary availability zone")
    read_replica_count: int | None = Field(None, ge=0, description="Number of read replicas")
    backup_retention_days: int | None = Field(
        None, ge=0, le=35, description="Backup retention period in days"
    )
    performance_insights_enabled: bool | None = Field(
        None, description="Whether Performance Insights is enabled"
    )
    enhanced_monitoring_interval: int | None = Field(
        None, description="Enhanced Monitoring interval in seconds (0 = disabled)"
    )

    @field_validator("enhanced_monitoring_interval")
    @classmethod
    def validate_monitoring_interval(cls, v):
        if v is not None and v not in [0, 1, 5, 10, 15, 30, 60]:
            raise ValueError("Enhanced monitoring interval must be one of: 0, 1, 5, 10, 15, 30, 60")
        return v


class SourceSettings(BaseModel):
    """The source settings a collection reports as the server returns them (#1482).
    Read by ``src.shared.sql_spans.span_settings`` for the source's own dialect only, for
    facts and parsing; redaction masks both readings whatever they say. ``sql_mode`` is
    the server's default (a session can set its own), ``standard_conforming_strings``
    the collecting session's (another role's override is not seen)."""

    sql_mode: str | None = Field(
        None,
        max_length=4096,
        description="MySQL / MariaDB @@sql_mode (NO_BACKSLASH_ESCAPES gives a backslash no meaning)",
    )
    standard_conforming_strings: str | None = Field(
        None,
        max_length=16,
        description=(
            "PostgreSQL current_setting('standard_conforming_strings'): 'on' or 'off' "
            "('off' makes a backslash an escape in a plain string)"
        ),
    )


class SourceSchema(BaseModel):
    """One schema (MySQL family: one database) of the source and its defaults (#2531)."""

    schema_name: str = Field(
        ..., min_length=1, description="The schema's name, as the source spells it"
    )
    default_character_set: str | None = Field(
        None,
        max_length=64,
        description=(
            "MySQL family: the schema's default character set "
            "(information_schema.SCHEMATA.DEFAULT_CHARACTER_SET_NAME); None when not read"
        ),
    )
    default_collation: str | None = Field(
        None,
        max_length=64,
        description=(
            "MySQL family: the schema's default collation "
            "(information_schema.SCHEMATA.DEFAULT_COLLATION_NAME), which step 1 gives that "
            "database on Aurora MySQL; None when not read"
        ),
    )


class SourceDatabase(BaseModel):
    engine: DatabaseEngine = Field(..., description="Database engine type")
    version: str = Field(..., description="Database engine version (e.g., '8.0.32', '14.7')")
    hostname: str = Field(..., description="Database hostname, as the collection reports it")
    database_name: str | None = Field(None, description="Database/schema name")
    database_size_gb: float | None = Field(
        None, ge=0, description="Total database size in gigabytes"
    )
    deployment_type: DeploymentType | None = Field(
        None, description="Database deployment type (Aurora is a target database, not a source)"
    )
    rds_instance_metadata: RDSInstanceMetadata | None = Field(
        None, description="RDS instance metadata (only present if deployment_type is rds_instance)"
    )
    settings: SourceSettings | None = Field(
        None,
        description=(
            "The source's settings that change how SQL text is read (#1482): MySQL's and "
            "MariaDB's sql_mode, PostgreSQL's standard_conforming_strings. None: not "
            "reported, and each engine's defaults are read."
        ),
    )
    default_character_set: str | None = Field(
        None,
        max_length=64,
        description=(
            "MySQL family: the collected database's default character set "
            "(information_schema.SCHEMATA.DEFAULT_CHARACTER_SET_NAME, #2276); None when not read"
        ),
    )
    default_collation: str | None = Field(
        None,
        max_length=64,
        description=(
            "MySQL family: the collected database's default collation "
            "(information_schema.SCHEMATA.DEFAULT_COLLATION_NAME, #2276), which step 1 gives the "
            "Aurora MySQL databases it creates; None when not read"
        ),
    )
    # Left out of the dump when None, so a collection written before #2531 keeps its bytes.
    schemas: list[SourceSchema] | None = Field(
        None,
        exclude_if=lambda value: value is None,
        description=(
            "MySQL family: each database the collection names (the collected one and every "
            "one its foreign keys reference) with its default character set and collation "
            "(#2531). Step 1 gives each Aurora MySQL database of a step of several databases "
            "its own; None when not read, and every database gets default_collation"
        ),
    )


class QueryCapture(BaseModel):
    """How many statements the collection captured, and under which settings (#384).

    A live collector keeps every statement that ran at least ``min_executions`` times;
    with a cap (``query_limit``, off by default) it keeps the costliest of them, by
    total time, up to the cap. An ingest cuts a collection only to an explicit cap, and
    then keeps every write and locking read before any read. ``truncated`` is true
    when a cap was reached, so the source may hold statements the collection does not;
    ``available`` is how many statements the cap chose from, when known.
    """

    query_limit: PositiveInt | None = Field(
        None,
        description=(
            "The smallest statement cap known to have applied to the capture; None when "
            "no cap applied"
        ),
    )
    min_executions: PositiveInt | None = Field(
        None,
        description=(
            "Minimum execution count a statement needed to be captured; None when the "
            "collection does not say"
        ),
    )
    captured: int = Field(
        ...,
        ge=0,
        description=(
            "Statements the collection holds: the rows its script wrote for this database, "
            "before literal variants of one statement were merged into a query shape and "
            "before any cap cut it (#2145)"
        ),
    )
    query_shapes: int | None = Field(
        None,
        ge=0,
        description=(
            "Query shapes kept after literal variants merged and any cap cut (#2145): the "
            "unit routing counts, and the only one a cap cuts; None when the collection "
            "does not say"
        ),
    )
    available: int | None = Field(
        None, ge=0, description="Query shapes the cap chose from, when known"
    )
    truncated: bool | None = Field(
        None,
        description=(
            "True when a cap was reached, so the source may hold more statements; None "
            "when the collection does not say"
        ),
    )
    error: str | None = Field(
        None,
        description=(
            "Why the statement query failed, when it did: the collection then holds no "
            "statement from it, which is not a complete capture"
        ),
    )
    writes_dropped_by_table: dict[str, int] = Field(
        default_factory=dict,
        description=(
            "Per table, the writes and locking reads a cap dropped because the writes "
            "alone exceeded it; empty when none was dropped"
        ),
    )


class SourceExtension(BaseModel):
    """One extension installed in the source database (#1078): PostgreSQL's
    ``pg_extension``, as the server names it. The relational-move gap check compares it
    with the extensions the Aurora target offers."""

    name: str = Field(
        ..., min_length=1, max_length=128, description="The extension's name (extname)"
    )
    version: str | None = Field(
        None,
        max_length=64,
        description="The installed version (extversion); None when not reported",
    )


class ServerCounters(BaseModel):
    """What the source server reported about its own counters (#1991): how long they can
    cover and its own statement count, so the rate window can be checked against them."""

    uptime_seconds: float | None = Field(
        None, gt=0, description="The server's uptime when the collection read its counters"
    )
    stats_reset_seconds: float | None = Field(
        None,
        gt=0,
        description=(
            "The time since the statement statistics were reset (PostgreSQL's "
            "pg_stat_statements_info.stats_reset), when the server reports it"
        ),
    )
    read_at: datetime | None = Field(
        None, description="When the collection read the counters (the script's collected_at)"
    )
    statements_since_start: int | None = Field(
        None,
        ge=0,
        description=(
            "The server's own count of client statements since it started (MySQL and "
            "MariaDB Questions), independent of the statement digests; None when not read"
        ),
    )
    oldest_entry_age_seconds: float | None = Field(
        None,
        gt=0,
        description=(
            "PostgreSQL 17+: the age of the database's oldest pg_stat_statements entry "
            "(stats_since), which bounds the window every count covers (#2389); None "
            "before 17 or when not read"
        ),
    )
    scoped_reset_calls: int | None = Field(
        None,
        ge=0,
        description=(
            "PostgreSQL: the calls of pg_stat_statements_reset with arguments among the "
            "server's statements, every database's, all since the last full reset: a "
            "reset scoped to a database, user or statement, which stats_reset does not "
            "record (#2389); None when not read"
        ),
    )


class Metadata(BaseModel):
    collection_timestamp: datetime = Field(
        ..., description="ISO 8601 timestamp when collection completed"
    )
    collector_version: str = Field(
        ..., pattern=r"^\d+\.\d+\.\d+$", description="Semantic version of collector agent"
    )
    collection_duration_seconds: float | None = Field(
        None, ge=0, description="Time taken to collect data"
    )
    source_database: SourceDatabase = Field(..., description="Source database information")
    engines_in_use: list[str] = Field(
        default_factory=list,
        description=(
            "Engine ids (e.g. elasticache, documentdb) of the AWS databases the application "
            "already runs today next to the source. Only these and the source engine can be "
            "retired for a saving (#949)."
        ),
    )
    query_capture: QueryCapture | None = Field(
        None,
        description=(
            "The statement cap, minimum execution count and coverage of the capture "
            "(#384); None for a collection that does not record them"
        ),
    )
    extensions: list[SourceExtension] | None = Field(
        None,
        description=(
            "The extensions installed in the source database, with their versions "
            "(PostgreSQL's pg_extension, #1078); None when the collection did not read them"
        ),
    )
    routine_stats_source: RoutineStatsSource | None = Field(
        None,
        description=(
            "How procedure and trigger execution counts were read (#1652); None for a "
            "collection that predates the field"
        ),
    )
    routine_capture: RoutineCapture | None = Field(
        None,
        description=(
            "How the collection read routine bodies (#1652); None for a collection that "
            "predates the field"
        ),
    )
    server_counters: ServerCounters | None = Field(
        None,
        description=(
            "The server's uptime, statistics reset age and own statement count (#1991); "
            "None for a collection that did not read them"
        ),
    )

    @field_validator("engines_in_use")
    @classmethod
    def validate_engines_in_use(cls, v: list[str]) -> list[str]:
        out = [e.strip().lower() for e in v]
        for e in out:
            if not re.fullmatch(r"[a-z][a-z0-9_]*", e):
                raise ValueError(f"engines_in_use holds engine ids, got {e!r}")
        return out


class Parameter(BaseModel):
    parameter_name: str | None = Field(None, description="Parameter name")
    data_type: str | None = Field(None, description="Parameter data type")
    parameter_mode: ParameterMode | None = Field(None, description="Parameter mode")


def _try_parse_int(v: object) -> int | None:
    """Parse ``v`` to ``int`` with no range check, or ``None`` if blank or
    unparseable. ``bool`` is excluded even though it is an ``int`` subclass,
    because a boolean here means the payload is wrong, not that the value is 1.

    Collectors shell out to database CLIs and parse the output, so numeric
    metadata arrives as a string -- and as an empty string for types that
    have neither.
    """
    if v is None or v == "" or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str | float | Decimal):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None
    return None


def _coerce_optional_int(v: object, *, min_value: int) -> int | None:
    """``_try_parse_int(v)``, dropping anything below ``min_value``.

    A value below ``min_value`` is dropped rather than clamped: it means the
    source was misparsed, and ``None`` ("unknown") is honest where clamping
    would fabricate a constraint.
    """
    parsed = _try_parse_int(v)
    return parsed if parsed is not None and parsed >= min_value else None


class ExecutionStats(BaseModel):
    total_executions: int | None = Field(None, ge=0, description="Total number of executions")
    avg_execution_time_ms: float | None = Field(
        None, ge=0, description="Average execution time in milliseconds"
    )
    last_executed: datetime | None = Field(None, description="Last execution timestamp")


class Column(BaseModel):
    column_name: str = Field(..., description="Column name")
    ordinal_position: int | None = Field(None, ge=1, description="Column position in table")
    data_type: str = Field(..., description="Native database data type")
    normalized_data_type: NormalizedDataType | None = Field(
        None, description="Normalized data type for cross-database comparison"
    )
    max_length: int | None = Field(None, ge=0, description="Maximum length for string types")
    max_value_bytes: int | None = Field(
        None,
        ge=0,
        description=(
            "The longest stored value in bytes (UTF-8 octets; a bytea's raw length), measured "
            "by the collection for a LOB column (PostgreSQL #1918, MySQL and MariaDB #2128); None "
            "when not measured, 0 for an empty column"
        ),
    )
    numeric_precision: int | None = Field(
        None,
        ge=0,
        description=(
            "Total significant digits for exact-numeric types, e.g. 10 in DECIMAL(10,2). "
            "Distinct from max_length, which is a character count for string types."
        ),
    )
    numeric_scale: int | None = Field(
        None,
        ge=-84,
        description=(
            "Digits right of the decimal point, e.g. 2 in DECIMAL(10,2). Can be "
            "negative: Oracle's NUMBER(p, s) rounds to the left of the decimal "
            "point when s < 0 (NUMBER(5,-2) holds multiples of 100, up to "
            "9,999,900) -- -84 is Oracle's own documented floor for s."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _unusable_scale_marks_precision_unusable(cls, data: object) -> object:
        """A present, parseable scale below Oracle's floor (-84) means the
        whole numeric metadata is unusable, not "scale unknown, precision
        still known".

        ``_coerce_numeric_scale`` already drops a value that far out of range
        to ``None``, which on its own would read as "no scale given" -- and
        the type map treats an absent scale as a bare ``DECIMAL(p)`` (scale
        0). That is a narrower claim than a real ``NUMBER(p, s)`` with ``s``
        this far negative actually holds, so it would fabricate a constraint
        from a value that was never trustworthy. With no usable scale to
        fold into it, precision is unusable too, so this flags the column
        (via precision/scale both ``None``) instead.
        """
        if not isinstance(data, dict):
            return data
        scale = _try_parse_int(data.get("numeric_scale"))
        if scale is not None and scale < -84:
            data = {**data, "numeric_precision": None}
        return data

    @field_validator("numeric_precision", mode="before")
    @classmethod
    def _coerce_numeric_precision(cls, v: object) -> int | None:
        """Precision is always a positive digit count; see ``_coerce_optional_int``."""
        return _coerce_optional_int(v, min_value=0)

    @field_validator("numeric_scale", mode="before")
    @classmethod
    def _coerce_numeric_scale(cls, v: object) -> int | None:
        """Unlike precision, scale can be legitimately negative (see the field's
        own description) -- a value is only dropped once it is below Oracle's
        documented floor, not merely for being negative. See ``_coerce_optional_int``.
        """
        return _coerce_optional_int(v, min_value=-84)

    datetime_precision: int | None = Field(
        None,
        ge=0,
        description=(
            "Fractional-seconds digits for time-of-day types, e.g. 3 in timestamp(3). "
            "PostgreSQL reports 6 (its default) for a bare timestamp, so 6 is not "
            "evidence of an explicit precision. None when the source did not say."
        ),
    )

    @field_validator("datetime_precision", mode="before")
    @classmethod
    def _coerce_datetime_precision(cls, v: object) -> int | None:
        """A digit count is never negative; see ``_coerce_optional_int``."""
        return _coerce_optional_int(v, min_value=0)

    nullable: bool = Field(..., description="Whether column allows NULL values")
    default_value: str | int | float | bool | None = Field(None, description="Default value")
    is_auto_increment: bool | None = Field(False, description="Whether column is auto-incrementing")
    cardinality: int | None = Field(None, ge=0, description="Approximate number of distinct values")
    character_set: str | None = Field(
        None,
        max_length=64,
        description=(
            "MySQL family: the column's character set, recorded only where its collation "
            "differs from its table's (information_schema.COLUMNS.CHARACTER_SET_NAME, #2276)"
        ),
    )
    collation: str | None = Field(
        None,
        max_length=64,
        description=(
            "MySQL family: the column's collation, recorded only where it differs from its "
            "table's (information_schema.COLUMNS.COLLATION_NAME, #2276)"
        ),
    )


class Index(BaseModel):
    index_name: str = Field(..., description="Index name")
    columns: list[str] = Field(
        ...,
        description="Plain column keys of the index; empty when every key is an expression",
    )
    key_order_known: bool | None = Field(
        None,
        description=(
            "Whether columns is in key order: true when every collected row gave its key "
            "position (#1927); false for a collection without positions; None when the "
            "collector did not say (#2289)"
        ),
    )
    is_unique: bool = Field(..., description="Whether index enforces uniqueness")
    is_primary: bool | None = Field(False, description="Whether this is the primary key index")
    index_type: IndexType | None = Field(None, description="Index type")
    predicate: str | None = Field(
        None, description="Partial-index predicate (PostgreSQL WHERE clause), if any"
    )
    prefix_lengths: list[PositiveInt | None] | None = Field(
        None,
        description=(
            "Per-column key prefix length, aligned with ``columns`` (MySQL SUB_PART, #1623): "
            "``CREATE INDEX ix ON t (body(100))`` is [100]; null for a column indexed whole. "
            "Absent when no column has a prefix or the source does not record one."
        ),
    )

    included_columns: list[str] | None = Field(
        None,
        description=(
            "Non-key columns the index stores (SQL Server INCLUDE, "
            "sys.index_columns.is_included_column, #2227); never part of ``columns`` or the "
            "key. None when there are none or the collection did not record them: a "
            "collection saved before #2227 listed them in ``columns``"
        ),
    )
    has_expressions: bool = Field(
        False,
        description="Index has expression keys, so ``columns`` is not the whole key list",
    )
    index_expressions: str | None = Field(
        None,
        description=(
            "The expression keys alone, when the source reports them (PostgreSQL "
            "pg_get_expr of pg_index.indexprs, MySQL statistics.EXPRESSION); set only "
            "when ``has_expressions``"
        ),
    )
    index_def: str | None = Field(
        None,
        description=(
            "Source CREATE INDEX text (PostgreSQL pg_get_indexdef); set only when "
            "``has_expressions``, since every other index is fully described by "
            "``columns``"
        ),
    )

    @model_validator(mode="after")
    def _named_columns_or_expression_keys(self) -> "Index":
        """An empty ``columns`` is only meaningful for an expression index.

        The field used to carry ``min_length=1``. Expression keys have no
        column to name (#295), so that floor had to go -- but without this an
        index collected with no keys at all still validates, and the draft
        renders it as ``CREATE INDEX ... ON "t" ()``.
        """
        if not self.columns and not self.has_expressions:
            raise ValueError("an index with no expression keys must name at least one column")
        return self


class ForeignKey(BaseModel):
    constraint_name: str = Field(..., description="Foreign key constraint name")
    columns: list[str] = Field(..., description="List of foreign key columns")
    referenced_table: str = Field(..., description="Referenced table name")
    # Left out of the dump when None, so a collection written before #2531 keeps its bytes.
    referenced_schema: str | None = Field(
        None,
        exclude_if=lambda value: value is None,
        description=(
            "The schema (MySQL family: the database) of the referenced table, as the source "
            "spells it (#2531); None when the collection does not report it, and the key's "
            "schema is then resolved from the bare table name"
        ),
    )
    referenced_columns: list[str] = Field(..., description="List of referenced columns")
    on_delete: ForeignKeyAction | None = Field(None, description="ON DELETE action")
    on_update: ForeignKeyAction | None = Field(None, description="ON UPDATE action")


class Table(BaseModel):
    table_id: str = Field(
        ..., description="Unique identifier for this table (format: {schema}.{table})"
    )
    table_name: str = Field(..., description="Table name")
    schema_name: str | None = Field(None, description="Schema or database name")
    row_count: int | None = Field(
        ...,
        ge=0,
        description=(
            "Rows, as the source's catalogue records them (no table is read, #1555); 0 for an "
            "empty table and None when the source has no count for it (no statistics, #1636). "
            "The per-engine reading rule is src.shared.row_counts"
        ),
    )
    row_count_basis: Literal["exact", "estimate"] | None = Field(
        None,
        description=(
            "How row_count was recorded (#1636): exact (MySQL-family MyISAM and Aria TABLE_ROWS) "
            "or estimate (PostgreSQL reltuples, Oracle NUM_ROWS, InnoDB TABLE_ROWS, SQL Server "
            "sys.partitions.rows, Db2 CARD); None when row_count is None or the source is unknown"
        ),
    )
    stats_analyzed_at: datetime | None = Field(
        None,
        description=(
            "When the source last refreshed the statistics row_count comes from, where its "
            "catalogue records it (Oracle LAST_ANALYZED; PostgreSQL's latest analyse or vacuum "
            "in pg_stat_user_tables); None otherwise (#1636)"
        ),
    )
    size_mb: float | None = Field(None, ge=0, description="Table size in megabytes")
    from_ddl: bool = Field(
        False,
        description=(
            "True for a table read from DDL alone (no catalogue was read): no row count and "
            "no size. Routing treats it as small, as before #1636, an interim rule "
            "(src.shared.row_counts.DDL_TABLE_THRESHOLD_ROWS, #1646)"
        ),
    )
    data_size_mb: float | None = Field(
        None,
        ge=0,
        description=(
            "The table's data size in megabytes, its indexes left out (size_mb counts both); "
            "None when the source reports none. The row-count assumption for a table with no "
            "row count divides it (#1636)"
        ),
    )
    columns: list[Column] = Field(..., min_length=1, description="List of table columns")
    indexes: list[Index] | None = Field(None, description="List of table indexes")
    primary_key: list[str] | None = Field(None, description="List of column names in primary key")
    foreign_keys: list[ForeignKey] | None = Field(
        None, description="List of foreign key constraints"
    )
    storage_engine: str | None = Field(
        None,
        description=(
            "The table's storage engine where the source has several (MySQL family: "
            "information_schema.TABLES.ENGINE, e.g. InnoDB, MyISAM); read by the relational-move "
            "gap check (#471)"
        ),
    )
    collation: str | None = Field(
        None,
        description=(
            "The table's default collation where the source reports one (MySQL family: "
            "information_schema.TABLES.TABLE_COLLATION); read by the relational-move gap check (#471)"
        ),
    )


class ViewColumn(BaseModel):
    """One column of a view, in its order (#2082): what step 1's view check compares."""

    name: str = Field(..., min_length=1, description="The column's name")
    data_type: str | None = Field(
        None,
        max_length=512,
        description=("Its type as the source spells it: PostgreSQL format_type, MySQL COLUMN_TYPE"),
    )


class View(BaseModel):
    view_id: str = Field(
        ..., description="Unique identifier for this view (format: {schema}.{view})"
    )
    view_name: str = Field(..., description="View name")
    schema_name: str | None = Field(None, description="Schema or database name")
    definition: str = Field(
        ..., description="View SQL definition, with string literals redacted (#1625)"
    )
    is_updatable: bool | None = Field(
        None, description="Whether the view supports INSERT/UPDATE/DELETE operations"
    )
    referenced_tables: list[str] | None = Field(
        None,
        description=(
            "Table IDs referenced by this view: the collector fills it with the base tables "
            "its definition reads, through any views it reads (src.tools.sql.view_lineage, "
            "#1875); a name the collection has no table for is kept as written"
        ),
    )
    column_list: list[str] | None = Field(None, description="List of column names in the view")
    referenced_views: list[str] | None = Field(
        None,
        description=(
            "View IDs this view's definition reads, directly or through another view (#1875)"
        ),
    )
    lineage_status: Literal["resolved", "partial", "unresolved"] | None = Field(
        None,
        description=(
            "How far the collector resolved the view to its base tables (#1875): resolved "
            "(every relation it reads is a collected table, or a view that resolves), "
            "partial (some base tables are known; lineage_reason says what is missing) or "
            "unresolved (no collected base table: no definition, a definition that names "
            "none, or a view on a cycle of views). None for an output written before #1875"
        ),
    )
    lineage_reason: str | None = Field(
        None, description="Why lineage_status is not resolved, in plain words (#1875)"
    )
    # #2082: what step 1 needs to create the view again on Aurora. Its CREATE statement
    # (literals included) is kept apart, in the job's routine sources, as a routine's is.
    columns: list[ViewColumn] | None = Field(
        None,
        description=(
            "The view's columns in order, with their types (#2082); None for a collection "
            "that does not read them"
        ),
    )
    body_status: RoutineBodyStatus | None = Field(
        None,
        description=(
            "Whether the view's CREATE statement was collected into the routine sources "
            "(#2082): collected, not_readable (the collection user may not read its "
            "definition), opted_out (include_routine_bodies = 0) or not_supported; None for "
            "a collection that predates it"
        ),
    )
    extension_owned: bool | None = Field(
        None,
        description=(
            "PostgreSQL: the view belongs to an extension (CREATE EXTENSION creates it), "
            "so step 1 never creates it (#2082); None when not reported"
        ),
    )
    security_type: Literal["DEFINER", "INVOKER"] | None = Field(
        None,
        description=(
            "MySQL: the view's SQL SECURITY on the source (#2082); step 1 creates every view "
            "SQL SECURITY INVOKER and names each DEFINER one. None when not reported"
        ),
    )


class ViewRead(BaseModel):
    """One view a statement names, as the collector resolved it (#1875)."""

    view_id: str = Field(..., description="The view's view_id")
    base_tables: list[str] = Field(
        default_factory=list,
        description=(
            "The base tables the statement reaches through the view (the view's "
            "referenced_tables); empty when the view is unresolved"
        ),
    )
    written_tables: list[str] | None = Field(
        None,
        description=(
            "When the statement writes the view: the base tables the write changes (the one "
            "table its written columns come from, else every base table). None for a read"
        ),
    )


class Procedure(BaseModel):
    procedure_id: str = Field(
        ..., description="Unique identifier for this procedure (format: {schema}.{procedure})"
    )
    procedure_name: str = Field(..., description="Procedure or function name")
    schema_name: str | None = Field(None, description="Schema or database name")
    procedure_type: ProcedureType = Field(..., description="Type of database routine")
    definition: str | None = Field(
        None,
        description=(
            "Procedure/function SQL definition, as the source reports it with string "
            "literals redacted (#1625)"
        ),
    )
    language: str | None = Field(None, description="Language (e.g., SQL, PL/pgSQL, T-SQL)")
    sql_mode: str | None = Field(
        None,
        max_length=4096,
        description=(
            "MySQL / MariaDB: the sql_mode the body was created with and is parsed under "
            "(information_schema SQL_MODE, #1482); None when not reported"
        ),
    )
    return_type: str | None = Field(
        None, description="Return type for functions (null for procedures)"
    )
    parameters: list[Parameter] | None = Field(None, description="List of parameters")
    referenced_tables: list[str] | None = Field(
        None, description="List of table IDs accessed by this procedure"
    )
    execution_stats: ExecutionStats | None = Field(
        None, description="Optional execution statistics if available"
    )
    specific_name: str | None = Field(
        None,
        max_length=512,
        description=(
            "The source's own unique name for the routine among overloads (#1652): "
            "PostgreSQL '<name>_<oid>', MySQL the routine name (a procedure and a function "
            "may share it; procedure_type tells them apart)"
        ),
    )
    owner: str | None = Field(
        None, description="PostgreSQL: the owning role; MySQL: the DEFINER, 'user@host'"
    )
    security_definer: bool | None = Field(
        None,
        description=(
            "True when the routine runs with its owner's privileges (PostgreSQL SECURITY "
            "DEFINER, MySQL SQL SECURITY DEFINER)"
        ),
    )
    depends_on: list[RoutineDependency] | None = Field(
        None,
        description=(
            "The objects the catalog records the routine depends on (PostgreSQL pg_depend: "
            "argument and result types, and the tables and functions a SQL-standard body "
            "names); [] for none; None when not collected"
        ),
    )
    body_status: RoutineBodyStatus | None = Field(
        None,
        description=(
            "Whether the CREATE statement was collected (#1652); None for a "
            "collection that predates the field"
        ),
    )
    body_status_reason: str | None = Field(
        None, max_length=500, description="Why the body was not collected, in one sentence"
    )
    body_chars: int | None = Field(
        None, ge=0, description="The body's length in characters, kept when the body is not"
    )
    body_exact: bool | None = Field(
        None,
        description=(
            "Whether the routine sources hold its CREATE exactly as the server prints it "
            "(#1652): True for PostgreSQL and for a MySQL routine read with SHOW CREATE, or "
            "rebuilt from a body with no string or hex literal; False for a MySQL CREATE "
            "rebuilt from the catalog around a literal, whose character-set introducer the "
            "catalog may have dropped (_binary'a' reads 'a'): re-collect with the live "
            "collector, or supply SHOW CREATE output, to carry it. None when no CREATE was "
            "kept"
        ),
    )


class TriggerExecutionStats(BaseModel):
    total_executions: int | None = Field(None, ge=0, description="Total number of executions")
    avg_execution_time_ms: float | None = Field(
        None, ge=0, description="Average execution time in milliseconds"
    )


# #2071: PostgreSQL's trigger enable modes, as pg_trigger.tgenabled and
# pg_event_trigger.evtenabled spell them.
TriggerEnabledMode = Literal["O", "D", "R", "A"]


class Trigger(BaseModel):
    trigger_id: str = Field(..., description="Unique identifier for this trigger")
    trigger_name: str = Field(..., description="Trigger name")
    schema_name: str | None = Field(None, description="Schema or database name")
    table_id: str = Field(..., description="Table ID this trigger is attached to")
    event_type: TriggerEventType = Field(..., description="Event that fires the trigger")
    timing: TriggerTiming = Field(..., description="When the trigger fires relative to the event")
    for_each: TriggerForEach | None = Field(
        None, description="Whether trigger fires per row or per statement"
    )
    events: list[TriggerEventType] = Field(
        default_factory=list,
        description=(
            "Every DML event the trigger fires on, in INSERT, UPDATE, DELETE order (#1651); "
            "event_type is the first. Empty for a collection that predates the field"
        ),
    )
    definition: str | None = Field(
        None,
        description=(
            "Trigger SQL definition, as the source reports it with string literals "
            "redacted (#1625)"
        ),
    )
    is_enabled: bool | None = Field(None, description="Whether the trigger is currently enabled")
    enabled_mode: TriggerEnabledMode | None = Field(
        None,
        description=(
            "PostgreSQL: the trigger's exact enable mode, the pg_trigger.tgenabled (or, for "
            "an event trigger, pg_event_trigger.evtenabled) letter (#2071): O fires in "
            "origin and local sessions, D is disabled, R (ENABLE REPLICA) fires only when "
            "session_replication_role is replica, A (ENABLE ALWAYS) fires in both. "
            "is_enabled keeps its meaning (O and A true, D and R false). A PostgreSQL DDL "
            "upload gives it from pg_dump's ALTER TABLE ... ENABLE / DISABLE TRIGGER lines "
            "(O when none follows the CREATE TRIGGER). None means unknown, never O: a "
            "collection that predates the field, a DDL upload whose statements do not settle "
            "it, or MySQL, MariaDB, SQL Server and Oracle, which have no such mode"
        ),
    )
    sql_mode: str | None = Field(
        None,
        max_length=4096,
        description=(
            "MySQL / MariaDB: the sql_mode the body was created with and is parsed under "
            "(information_schema SQL_MODE, #1482); None when not reported"
        ),
    )
    execution_stats: TriggerExecutionStats | None = Field(
        None, description="Optional execution statistics if available"
    )
    function_id: str | None = Field(
        None,
        description=(
            "PostgreSQL: the name of the function the trigger executes (#1652), whose "
            "definition is the trigger's body"
        ),
    )
    owner: str | None = Field(None, description="MySQL: the DEFINER, 'user@host'")
    action_order: int | None = Field(
        None,
        ge=1,
        description="MySQL: the trigger's place among its table's triggers of one timing and event",
    )
    depends_on: list[RoutineDependency] | None = Field(
        None,
        description="PostgreSQL: the function the trigger executes; MySQL: the trigger it follows",
    )
    body_status: RoutineBodyStatus | None = Field(
        None,
        description=(
            "Whether the CREATE statement was collected (#1652); None for a "
            "collection that predates the field"
        ),
    )
    body_status_reason: str | None = Field(
        None, max_length=500, description="Why the body was not collected, in one sentence"
    )
    body_chars: int | None = Field(
        None, ge=0, description="The body's length in characters, kept when the body is not"
    )
    body_exact: bool | None = Field(
        None,
        description=(
            "Whether the routine sources hold its CREATE exactly as the server prints it "
            "(#1652): True for PostgreSQL and for a MySQL routine read with SHOW CREATE, or "
            "rebuilt from a body with no string or hex literal; False for a MySQL CREATE "
            "rebuilt from the catalog around a literal, whose character-set introducer the "
            "catalog may have dropped (_binary'a' reads 'a'): re-collect with the live "
            "collector, or supply SHOW CREATE output, to carry it. None when no CREATE was "
            "kept"
        ),
    )


#: The schema lists whose rows carry a ``definition`` (#1625, #2023): the one list both
#: redactions read, this contract's validator and the dict-level
#: ``src.tools.sql.redact.redact_collector_output`` (the read transform, the ``assess()``
#: upload staging), so a new body-bearing list cannot be redacted on one path only.
DEFINITION_LISTS: tuple[str, ...] = (
    "views",
    "procedures",
    "triggers",
    "events",
    "non_dml_triggers",
)


class NonDmlTriggerScope(str, Enum):
    """What a trigger outside the DML list is attached to (#2023)."""

    table = "table"  # a table trigger on no DML event: PostgreSQL's TRUNCATE-only one
    schema = "schema"  # Oracle: ON SCHEMA
    database = "database"  # PostgreSQL's event triggers; Oracle: ON DATABASE


# An event name as the source spells it: TRUNCATE, ddl_command_start, LOGON, CREATE,
# ASSOCIATE STATISTICS.
_TRIGGER_EVENT = re.compile(r"(?=.{1,64}$)[A-Za-z][A-Za-z_]*(?: [A-Za-z_]+)*")
# A PostgreSQL command tag an event trigger filters on: 'CREATE TABLE', 'DROP FUNCTION'.
_COMMAND_TAG = re.compile(r"[A-Z][A-Z ]{0,63}")


class NonDmlTrigger(BaseModel):
    """A trigger the DML list (:class:`Trigger`) cannot hold (#2023): a PostgreSQL
    trigger that fires on TRUNCATE alone, a PostgreSQL event trigger, an Oracle DDL,
    LOGON or STARTUP trigger. Kept so routine migration can check and carry it; routing
    never reads it, and a trigger on any INSERT, UPDATE or DELETE stays in ``triggers``.
    Its CREATE statement is kept apart, in the job's routine sources (PostgreSQL)."""

    trigger_id: str = Field(..., description="Unique identifier for this trigger")
    trigger_name: str = Field(..., description="Trigger name")
    scope: NonDmlTriggerScope | None = Field(
        None, description="What the trigger is attached to; None when not reported"
    )
    schema_name: str | None = Field(
        None,
        description=(
            "Schema or database name: the owner of an Oracle schema or ON DATABASE "
            "trigger; None for a PostgreSQL event trigger (database-wide, in no schema)"
        ),
    )
    table_id: str | None = Field(
        None, description="The table a table trigger is attached to; None otherwise"
    )
    events: list[str] = Field(
        ...,
        min_length=1,
        description=(
            "The events it fires on, as the source names them: TRUNCATE; a PostgreSQL "
            "event (ddl_command_start, ddl_command_end, sql_drop, table_rewrite, login); "
            "an Oracle event (LOGON, STARTUP, DDL, CREATE, ...)"
        ),
    )
    tags: list[str] = Field(
        default_factory=list,
        description=(
            "PostgreSQL: the command tags an event trigger filters on (WHEN TAG IN), "
            "empty for every command"
        ),
    )
    timing: TriggerTiming | None = Field(
        None, description="BEFORE or AFTER the event; None when the event names it"
    )
    for_each: TriggerForEach | None = Field(
        None, description="Whether a table trigger fires per row or per statement"
    )
    is_enabled: bool | None = Field(None, description="Whether the trigger is currently enabled")
    enabled_mode: TriggerEnabledMode | None = Field(
        None,
        description=(
            "PostgreSQL: the trigger's exact enable mode, the pg_trigger.tgenabled (or, for "
            "an event trigger, pg_event_trigger.evtenabled) letter (#2071): O fires in "
            "origin and local sessions, D is disabled, R (ENABLE REPLICA) fires only when "
            "session_replication_role is replica, A (ENABLE ALWAYS) fires in both. "
            "is_enabled keeps its meaning (O and A true, D and R false). A PostgreSQL DDL "
            "upload gives it from pg_dump's ALTER TABLE ... ENABLE / DISABLE TRIGGER lines "
            "(O when none follows the CREATE TRIGGER). None means unknown, never O: a "
            "collection that predates the field, a DDL upload whose statements do not settle "
            "it, or MySQL, MariaDB, SQL Server and Oracle, which have no such mode"
        ),
    )
    function_id: str | None = Field(
        None, description="PostgreSQL: the name of the function the trigger executes"
    )
    owner: str | None = Field(None, description="PostgreSQL: an event trigger's owner")
    depends_on: list[RoutineDependency] | None = Field(
        None, description="PostgreSQL: the function the trigger executes"
    )
    definition: str | None = Field(
        None,
        description=(
            "The trigger's CREATE (PostgreSQL) or body (Oracle), with string literals "
            "redacted (#1625)"
        ),
    )
    body_status: RoutineBodyStatus | None = Field(
        None, description="Whether the CREATE statement was collected"
    )
    body_status_reason: str | None = Field(
        None, max_length=500, description="Why the body was not collected, in one sentence"
    )
    body_chars: int | None = Field(
        None, ge=0, description="The body's length in characters, kept when the body is not"
    )
    body_exact: bool | None = Field(
        None,
        description=(
            "Whether the routine sources hold its CREATE exactly: True for PostgreSQL (an "
            "event trigger's is rebuilt from pg_event_trigger with the server's quoting, as "
            "pg_dump does); None when no CREATE was kept"
        ),
    )

    @field_validator("events")
    @classmethod
    def _event_names(cls, v: list[str]) -> list[str]:
        for event in v:
            if not _TRIGGER_EVENT.fullmatch(event):
                raise ValueError(f"events holds event names, got {event!r}")
        return v

    @field_validator("tags")
    @classmethod
    def _command_tags(cls, v: list[str]) -> list[str]:
        for tag in v:
            if not _COMMAND_TAG.fullmatch(tag):
                raise ValueError(f"tags holds PostgreSQL command tags, got {tag!r}")
        return v


class ScheduledEvent(BaseModel):
    """A MySQL scheduled event (#1652): routine code the server runs on a schedule."""

    event_id: str = Field(..., description="Unique identifier for this event (its name)")
    event_name: str = Field(..., description="Event name")
    schema_name: str | None = Field(None, description="Schema or database name")
    definition: str | None = Field(
        None, description="The event body (DO ...), with string literals redacted (#1625)"
    )
    owner: str | None = Field(None, description="The DEFINER account, 'user@host'")
    status: EventStatus | None = Field(None, description="Whether the event is enabled")
    schedule: str | None = Field(
        None, max_length=200, description="The ON SCHEDULE clause, e.g. 'EVERY 1 DAY'"
    )
    sql_mode: str | None = Field(
        None, max_length=4096, description="The sql_mode the body was created with"
    )
    body_status: RoutineBodyStatus | None = Field(
        None,
        description=(
            "Whether the CREATE statement was collected (#1652); None for a "
            "collection that predates the field"
        ),
    )
    body_status_reason: str | None = Field(
        None, max_length=500, description="Why the body was not collected, in one sentence"
    )
    body_chars: int | None = Field(
        None, ge=0, description="The body's length in characters, kept when the body is not"
    )
    body_exact: bool | None = Field(
        None,
        description=(
            "Whether the routine sources hold its CREATE exactly as the server prints it "
            "(#1652): True for PostgreSQL and for a MySQL routine read with SHOW CREATE, or "
            "rebuilt from a body with no string or hex literal; False for a MySQL CREATE "
            "rebuilt from the catalog around a literal, whose character-set introducer the "
            "catalog may have dropped (_binary'a' reads 'a'): re-collect with the live "
            "collector, or supply SHOW CREATE output, to carry it. None when no CREATE was "
            "kept"
        ),
    )


class SourceEnumType(BaseModel):
    """One PostgreSQL enum type (#1834): ``pg_enum``'s labels, in ``enumsortorder`` order.
    A same-engine step 1 creates it on Aurora PostgreSQL before the tables that use it."""

    schema_name: str = Field(..., min_length=1, max_length=128, description="The type's schema")
    type_name: str = Field(
        ..., min_length=1, max_length=128, description="The type's name (a column's data_type)"
    )
    labels: list[str] = Field(
        default_factory=list, description="The enum's labels, in the order PostgreSQL sorts them"
    )


class Schema(BaseModel):
    tables: list[Table] = Field(..., min_length=1, description="List of database tables")
    views: list[View] | None = Field(None, description="View definitions (all databases support)")
    procedures: list[Procedure] | None = Field(
        None, description="Stored procedures and functions (all databases support)"
    )
    triggers: list[Trigger] | None = Field(
        None, description="Trigger definitions (all databases support)"
    )
    enum_types: list[SourceEnumType] | None = Field(
        None,
        description=(
            "PostgreSQL's enum types with their labels (pg_enum, #1834); None when the "
            "collection did not read them"
        ),
    )
    events: list[ScheduledEvent] | None = Field(
        None, description="MySQL scheduled events (#1652); None when not collected"
    )
    non_dml_triggers: list[NonDmlTrigger] | None = Field(
        None,
        description=(
            "Triggers on no INSERT, UPDATE or DELETE (#2023): PostgreSQL's TRUNCATE-only "
            "and event triggers, a live Oracle collector's DDL, LOGON and STARTUP "
            "triggers. Routing never reads them; None when none was collected"
        ),
    )


class WaitEvent(BaseModel):
    event_name: str | None = Field(None, description="Wait event name")
    wait_time_ms: float | None = Field(None, ge=0, description="Wait time in milliseconds")
    wait_time_percent: float | None = Field(
        None, ge=0, le=100, description="Wait time as percentage"
    )


class StatementRateSample(BaseModel):
    """A statement's two snapshots of the counters (#1908, ``src.shared.rate_window``).

    The rate is the change in the count over ``elapsed_seconds`` (basis ``sampled``)
    when ``status`` is ``both_snapshots`` or ``second_snapshot_only`` (not in the first
    snapshot, so every call it counts ran in the interval). Every other status keeps the
    single-snapshot rate: ``no_calls_in_interval`` (the same count twice),
    ``count_decreased`` (the count went down: its counter was reset),
    ``counters_reset`` (the server's counters were reset, or it restarted, inside the
    interval), ``interval_too_short`` (the measured interval was under 10 seconds or
    under half the one asked for), ``snapshot_incomplete`` (a live snapshot came back
    without all its entries, so the change can't be told) and ``unavailable`` (the
    interval was not measured)."""

    status: Literal[
        "both_snapshots",
        "second_snapshot_only",
        "no_calls_in_interval",
        "count_decreased",
        "counters_reset",
        "interval_too_short",
        "snapshot_incomplete",
        "unavailable",
    ] = Field(..., description="What the two snapshots gave for this statement")
    first_count: int | None = Field(
        None,
        ge=0,
        description="The execution count in the first snapshot; None when it was not there",
    )
    second_count: int | None = Field(
        None, ge=0, description="The execution count in the second snapshot"
    )
    elapsed_seconds: float | None = Field(
        None,
        gt=0,
        description=(
            "The seconds between the two snapshots by the database's clock; None when "
            "not measured"
        ),
    )


class QueryPattern(BaseModel):
    query_id: str = Field(
        ...,
        description="Unique identifier for this query pattern (Performance Insights digest or query hash)",
    )
    query_text: str = Field(
        ...,
        description=(
            "Query text as the source reports it, with its literal values replaced by "
            "placeholders in the source dialect (src.tools.sql.redact, #1625): the "
            "source's own where it normalizes the text, ?, :n or $n where it does not"
        ),
    )
    query_type: QueryType | None = Field(None, description="Primary operation type")
    query_tags: list[str] = Field(
        default_factory=list,
        description=(
            "Each distinct leading-comment text (markers removed, trimmed) of every row "
            "merged into this shape, in first-seen order, such as sqlcommenter's "
            "controller='cart',action='add' or a plain 'endpoint: CartController.Add'; empty "
            "when there are none. A trailing comment is also a tag when it parses as "
            "sqlcommenter key='value' pairs (leading and trailing tags are deduplicated "
            "together); a free-text trailing comment and inline comments are not tags. Read from "
            "query_text as collected, so nothing new is collected. Untrusted customer text, "
            "for joining a statement to the caller's code: no routing or scoring step reads "
            "it, and every model input is built without this field (query_text keeps the "
            "representative row's leading comment, so that text still reaches prompts inside "
            "query_text). Capped (src.tools.sql.query_tags): see "
            "query_tags_dropped. Which sources fill it, from the text each collector reads: "
            "PostgreSQL every leading comment and sqlcommenter trailing comment "
            "(pg_stat_statements keeps the text); MySQL and MariaDB none (DIGEST_TEXT has its "
            "comments removed); SQL Server and Oracle block comments only, leading or "
            "sqlcommenter trailing (their collectors replace newlines with spaces, so a -- "
            "comment runs into the statement); RDS Performance Insights what its statement "
            "text keeps. Quoted values (outside sqlcommenter key='value' pairs), e-mail "
            "addresses and runs of nine or more digits are redacted (#1625)"
        ),
    )
    query_tags_dropped: int = Field(
        0,
        ge=0,
        description=(
            "How many tags the caps dropped (distinct tags past the count cap, or a tag longer "
            "than the length cap); 0 exactly when query_tags is complete"
        ),
    )
    frequency_per_hour: float = Field(
        ..., ge=0, description="Average frequency of this query pattern per hour"
    )
    calls_per_second: float | None = Field(None, ge=0, description="Average calls per second")
    rate_window_seconds: float | None = Field(
        None,
        gt=0,
        description=(
            "The seconds the execution count was divided by for frequency_per_hour and "
            "calls_per_second (#1893); None when not recorded (an output written before "
            "it, or a Performance Insights statement, which reports its own rate)"
        ),
    )
    rate_window_basis: (
        Literal["sampled", "observed", "uptime", "stats_reset", "assumed_24h"] | None
    ) = Field(
        None,
        description=(
            "How rate_window_seconds was chosen (src.shared.rate_window, #1893): sampled "
            "(the time between two snapshots of the counters, the rate being the change "
            "in the count over it, #1908), observed (the statement's own window of at "
            "least 60 s: last_seen - first_seen, or PostgreSQL 17's time since "
            "stats_since), uptime (the server's uptime), stats_reset (PostgreSQL's time "
            "since pg_stat_statements was reset) or assumed_24h (no window known). A "
            "shorter observed window blends toward the fallback and is counted under its "
            "basis. None when not recorded"
        ),
    )
    rate_sample: StatementRateSample | None = Field(
        None,
        description=(
            "The statement's two snapshots of the counters, when the collection took "
            "them (#1908); None for a single snapshot (a sampling interval of 0, or an "
            "output written before it)"
        ),
    )
    tables_accessed: list[str] = Field(
        ...,
        min_length=1,
        description=(
            "List of table IDs accessed by this query. A view the collector resolved is "
            "replaced by its base tables (views_read names it, #1875); an unresolved view "
            "stays as written"
        ),
    )
    views_read: list[ViewRead] | None = Field(
        None,
        description=(
            "The views the statement names, each with the base tables it stands for in "
            "tables_accessed (#1875); None when it names none"
        ),
    )
    view_resolved_text: str | None = Field(
        None,
        description=(
            "The statement as the database runs it, with each view it names resolved "
            "(#1875; view_text_form says how), built from the redacted query_text and view "
            "definitions. Every routing step reads it in place of query_text. None when "
            "the statement names no view, or cannot be rewritten (view_text_fallback)"
        ),
    )
    view_text_form: Literal["merged", "derived", "base_write"] | None = Field(
        None,
        description=(
            "How view_resolved_text was built (#1875): merged (each view merged in, the "
            "direct join of its base tables), derived (a view that does not merge, such as "
            "one with an aggregation, GROUP BY, DISTINCT, TOP/LIMIT or UNION, kept as its "
            "body in a derived table) or base_write (a write through a column-preserving "
            "view written onto its base table)"
        ),
    )
    view_text_fallback: str | None = Field(
        None,
        description=(
            "Why a statement that names a view is read as written (#1875): its view is "
            "unresolved, or the statement cannot be rewritten onto the view's base tables"
        ),
    )
    parent_routine_ids: list[str] | None = Field(
        None,
        description=(
            "The procedures, functions or triggers whose body the statement ran in, as "
            "'<schema>.<name>' (#1891): SQL Server's sys.dm_exec_sql_text(sql_handle)."
            "objectid. An empty list: the source says it ran in none (an ad hoc or "
            "prepared statement). A shape that runs both ad hoc and in a routine lists "
            "the routine only: an ad hoc run leaves no objectid. None: the collection "
            "does not record it"
        ),
    )
    nested: bool | None = Field(
        None,
        description=(
            "PostgreSQL pg_stat_statements.toplevel read backwards (#1652): True when the "
            "statement ran inside a function or procedure; None when not reported"
        ),
    )
    rows_returned_avg: float | None = Field(
        None, ge=0, description="Average number of rows returned"
    )
    rows_returned_p95: float | None = Field(None, ge=0, description="95th percentile rows returned")
    rows_affected_avg: float | None = Field(
        None, ge=0, description="Average rows affected (for INSERT/UPDATE/DELETE)"
    )
    rows_examined_avg: float | None = Field(
        None, ge=0, description="Average rows examined/scanned (MySQL performance_schema)"
    )
    execution_time_ms_avg: float | None = Field(
        None, ge=0, description="Average execution time in milliseconds"
    )
    execution_time_ms_min: float | None = Field(None, ge=0, description="Minimum execution time")
    execution_time_ms_max: float | None = Field(None, ge=0, description="Maximum execution time")
    execution_time_ms_p50: float | None = Field(None, ge=0, description="Median execution time")
    execution_time_ms_p95: float | None = Field(
        None, ge=0, description="95th percentile execution time"
    )
    execution_time_ms_p99: float | None = Field(
        None, ge=0, description="99th percentile execution time"
    )
    total_time_ms: float | None = Field(
        None, ge=0, description="Total time spent executing this query pattern"
    )
    db_load_contribution_percent: float | None = Field(
        None, ge=0, le=100, description="Percentage of total database load from this query"
    )
    has_joins: bool | None = Field(
        None,
        description="Whether query contains joins, the joins of the views it reads included (#1875)",
    )
    join_count: int | None = Field(
        None,
        ge=0,
        description="Number of joins in query, the joins of the views it reads included (#1875)",
    )
    has_aggregations: bool | None = Field(None, description="Whether query contains aggregations")
    has_subqueries: bool | None = Field(None, description="Whether query contains subqueries")
    has_text_search: bool | None = Field(
        None, description="Whether query uses text search (LIKE '%%', MATCH AGAINST, tsvector)"
    )
    text_search_type: str | None = Field(
        None,
        description=(
            "Type of text search (the text_search query fact's parts): like_wildcard, "
            "fulltext, tsvector, oracle_text, trigram, regex"
        ),
    )
    parsed_facts: dict[str, Any] | None = Field(
        None,
        description=(
            "The SQL facade's readings of query_text (its query-shape and access-pattern "
            "facts), stored by the collector so later steps need not parse the query again. "
            "Written and read only by src.tools.sql.stored_facts, versioned by the code that "
            "reads them: a step parses the text itself when they are missing or from another "
            "version, engine or text"
        ),
    )
    has_time_range_filter: bool | None = Field(
        None, description="Whether query filters on date/timestamp with range or interval"
    )
    filter_columns: list[str] | None = Field(None, description="Columns used in WHERE clause")
    sort_columns: list[str] | None = Field(None, description="Columns used in ORDER BY clause")
    full_table_scans: int | None = Field(
        None, ge=0, description="Number of full table scans (MySQL)"
    )
    range_scans: int | None = Field(None, ge=0, description="Number of range scans (MySQL)")
    scan_efficiency_pct: float | None = Field(None, ge=0, le=100, description="Scan efficiency")
    queries_without_index: int | None = Field(
        None, ge=0, description="Queries without index (MySQL)"
    )
    queries_with_bad_index: int | None = Field(
        None, ge=0, description="Queries with suboptimal index (MySQL)"
    )
    lock_time_ms: float | None = Field(None, ge=0, description="Total lock time (MySQL)")
    lock_time_pct: float | None = Field(None, ge=0, le=100, description="Lock time percentage")
    cache_hit_ratio_pct: float | None = Field(
        None, ge=0, le=100, description="Cache hit ratio (PostgreSQL)"
    )
    shared_blks_hit: int | None = Field(
        None, ge=0, description="Shared blocks in cache (PostgreSQL)"
    )
    shared_blks_read: int | None = Field(
        None, ge=0, description="Shared blocks from disk (PostgreSQL)"
    )
    io_read_time_ms: float | None = Field(None, ge=0, description="I/O read time (PostgreSQL)")
    io_write_time_ms: float | None = Field(None, ge=0, description="I/O write time (PostgreSQL)")
    temp_blocks_read: int | None = Field(
        None, ge=0, description="Temporary blocks read (PostgreSQL)"
    )
    temp_blocks_written: int | None = Field(
        None, ge=0, description="Temporary blocks written (PostgreSQL)"
    )
    avg_logical_reads: float | None = Field(
        None, ge=0, description="Average logical reads (SQL Server / Oracle)"
    )
    avg_physical_reads: float | None = Field(
        None, ge=0, description="Average physical reads (SQL Server / Oracle)"
    )
    avg_cpu_time_ms: float | None = Field(
        None, ge=0, description="Average CPU time (SQL Server / Oracle)"
    )
    read_write_ratio_pct: float | None = Field(
        None, ge=0, le=100, description="Read/write ratio (SQL Server / Oracle)"
    )
    errors: int | None = Field(None, ge=0, description="Number of errors encountered")
    warnings: int | None = Field(None, ge=0, description="Number of warnings generated")
    first_seen: datetime | None = Field(None, description="First occurrence of this query pattern")
    last_seen: datetime | None = Field(None, description="Last occurrence of this query pattern")
    wait_events: list[WaitEvent] | None = Field(
        None, description="Wait events from Performance Insights"
    )


class ExcludedStatement(BaseModel):
    """A collected statement left out of the workload: one AWS DMS ran on the source
    while the collection was taken (#2375, ``src.tools.database.migration_tool_statements``
    holds the rules), or one SQL Server ran on its own system catalogs (#1894,
    ``src.tools.database.system_catalog_statements``). Only its id, the rule and the
    reason are kept, never its text."""

    query_id: str = Field(..., description="The id the statement would have had")
    rule: Literal[
        "dms_object",
        "dms_replication_slot",
        "dms_cursor",
        "sqlserver_catalog",
        "sqlserver_system_procedure",
    ] = Field(..., description="The rule that matched it")
    reason: str = Field(..., description="Why it was left out, in a sentence")
    execution_count: int | None = Field(
        None, ge=0, description="Its executions in the collection; None when not reported"
    )


class Queries(BaseModel):
    query_patterns: list[QueryPattern] = Field(
        ..., description="List of query patterns with performance metrics"
    )
    excluded_statements: list[ExcludedStatement] | None = Field(
        None,
        description=(
            "The statements left out of query_patterns because AWS DMS ran them (#2375) or "
            "SQL Server ran them on its own system catalogs (#1894); None when none were "
            "(also for an output written before #2375)"
        ),
    )
    total_queries_analyzed: int | None = Field(
        None, ge=0, description="Total number of queries in log analyzed"
    )
    query_log_source: QueryLogSource | None = Field(None, description="Source of query data")
    collection_start_time: datetime | None = Field(
        None, description="Start time of query log collection period"
    )
    collection_end_time: datetime | None = Field(
        None, description="End time of query log collection period"
    )


class PerformanceMetrics(BaseModel):
    avg_query_time_ms: float | None = Field(
        None, ge=0, description="Average query execution time in milliseconds"
    )
    p50_query_time_ms: float | None = Field(None, ge=0, description="Median query execution time")
    p95_query_time_ms: float | None = Field(
        None, ge=0, description="95th percentile query execution time"
    )
    p99_query_time_ms: float | None = Field(
        None, ge=0, description="99th percentile query execution time"
    )
    queries_per_second: float | None = Field(None, ge=0, description="Average queries per second")
    connection_pool_usage_percent: float | None = Field(
        None, ge=0, le=100, description="Average connection pool utilization percentage"
    )
    active_connections_avg: float | None = Field(
        None, ge=0, description="Average number of active connections"
    )
    active_connections_max: float | None = Field(
        None, ge=0, description="Maximum active connections observed"
    )
    transactions_per_second: float | None = Field(
        None, ge=0, description="Average transactions per second"
    )
    read_iops_avg: float | None = Field(None, ge=0, description="Average read IOPS")
    write_iops_avg: float | None = Field(None, ge=0, description="Average write IOPS")
    network_throughput_mbps_avg: float | None = Field(
        None, ge=0, description="Average network throughput in MB/s"
    )


class MetricStats(BaseModel):
    avg: float | None = Field(None, ge=0, description="Average value")
    max: float | None = Field(None, ge=0, description="Maximum value")
    min: float | None = Field(None, ge=0, description="Minimum value")
    p95: float | None = Field(None, ge=0, description="95th percentile value")
    max_period_avg: float | None = Field(
        None,
        ge=0,
        description=(
            "The busiest CloudWatch period's Average (#2025): with avg, the peak-to-average "
            "ratio of the workload; max is one minute's Maximum and is not used for it"
        ),
    )
    datapoints: int | None = Field(
        None,
        ge=0,
        description=(
            "How many CloudWatch periods the figures cover (#1990): with the metrics' "
            "period_seconds, the days the peak-to-average ratio is observed over; None in "
            "a collection written before"
        ),
    )


class RDSCloudWatchMetrics(BaseModel):
    window_days: float | None = Field(
        None,
        gt=0,
        description=(
            "The days of metrics the collection asked for (#2025): a window whose periods "
            "are nearly all present covers that many days"
        ),
    )
    period_seconds: int | None = Field(
        None,
        ge=1,
        description=(
            "The CloudWatch period each datapoint covers (#1990): avg is the mean of the "
            "periods' averages, max the highest maximum; None in a collection written before"
        ),
    )
    cpu_utilization: MetricStats | None = Field(None, description="CPU utilization percentage")
    freeable_memory_gb: MetricStats | None = Field(None, description="Freeable memory in GB")
    database_connections: MetricStats | None = Field(None, description="Database connections")
    read_iops: MetricStats | None = Field(None, description="Read IOPS")
    write_iops: MetricStats | None = Field(None, description="Write IOPS")
    read_latency_ms: MetricStats | None = Field(None, description="Read latency in milliseconds")
    write_latency_ms: MetricStats | None = Field(None, description="Write latency in milliseconds")
    network_receive_throughput_mbps: MetricStats | None = Field(
        None, description="Network receive throughput in MB/s"
    )
    network_transmit_throughput_mbps: MetricStats | None = Field(
        None, description="Network transmit throughput in MB/s"
    )
    free_storage_space_gb: float | None = Field(
        None, ge=0, description="Current free storage space"
    )
    replica_lag_ms: MetricStats | None = Field(
        None, description="Replication lag (for read replicas)"
    )


class SourceHost(BaseModel):
    """Instance-wide figures the source reported about its buffer cache and host (#1197).

    The buffer-cache figures cover every query the instance ran (the MySQL InnoDB
    buffer pool, PostgreSQL shared buffers, the SQL Server buffer manager, the Oracle
    buffer cache), not one query: a cost estimate uses the hit ratio only for a query
    that reports none of its own.
    """

    buffer_cache_hit_ratio_pct: float | None = Field(
        None,
        ge=0,
        le=100,
        description="Share of logical page reads served from the buffer cache (percent)",
    )
    buffer_cache_read_requests: int | None = Field(
        None, ge=0, description="Logical page reads the hit ratio is computed over"
    )
    buffer_cache_reads_from_disk: int | None = Field(
        None, ge=0, description="Page reads the buffer cache did not serve"
    )
    cpu_count: int | None = Field(None, ge=1, description="CPUs the source host reports")
    physical_memory_gb: float | None = Field(
        None, ge=0, description="Physical memory the source host reports, in GiB"
    )
    committed_memory_gb: float | None = Field(
        None, ge=0, description="Memory the database process has committed, in GiB"
    )


class Metrics(BaseModel):
    performance_metrics: PerformanceMetrics = Field(
        ..., description="Performance metrics from database"
    )
    rds_cloudwatch_metrics: RDSCloudWatchMetrics | None = Field(
        None, description="RDS CloudWatch metrics (only present if collect_rds_metrics is true)"
    )
    source_host: SourceHost | None = Field(
        None,
        description="Instance-wide buffer-cache and host figures the collection reported (#1197)",
    )


class CollectorOutputContract(BaseModel):
    """
    Output contract for all Collector agents with RDS-specific enhancements
    Version: 3.4
    """

    contract_version: str = Field(
        default="5.19",
        pattern=r"^\d+\.\d+$",
        description="Contract version (MAJOR.MINOR format)",
    )
    job_id: str = Field(..., description="Unique job identifier for traceability")
    metadata: Metadata = Field(
        ..., description="Collection metadata and source database information"
    )
    database_schema: Schema = Field(
        ...,
        description="Database schema information including tables, views, procedures, and triggers",
    )
    queries: Queries = Field(..., description="Query patterns and performance data")
    metrics: Metrics = Field(..., description="Performance and CloudWatch metrics")

    model_config = ConfigDict(json_encoders={datetime: lambda v: v.isoformat()})

    # #1652: the CREATE statements a live collector read, for the collector
    # handler to write to the job's routine sources. Private: never serialised, never in
    # the schema, so no reader of the collector output sees them.
    _routine_sources: list[Any] = PrivateAttr(default_factory=list)

    @model_validator(mode="after")
    def _redact_literals(self) -> "CollectorOutputContract":
        """No literal value is kept (#1625): every query text, tag and definition is
        redacted in the source dialect however the contract was built (a live
        collector, an offline collection, a stored or uploaded output).
        Idempotent, so a redacted output loads unchanged."""
        from src.shared.sql_spans import span_settings
        from src.tools.sql.redact import redact_comment, redact_definition, redact_literals

        source = self.metadata.source_database
        engine = source.engine.value
        # Read with the source's own string settings (#1482); none reported: the defaults.
        settings = span_settings(
            engine, source.settings.model_dump() if source.settings is not None else None
        )
        for pattern in self.queries.query_patterns:
            pattern.query_text = redact_literals(pattern.query_text, engine, settings)
            if pattern.view_resolved_text:  # #1875: query text too
                pattern.view_resolved_text = redact_literals(
                    pattern.view_resolved_text, engine, settings
                )
            if pattern.query_tags:
                tags = [redact_comment(tag, engine) for tag in pattern.query_tags]
                pattern.query_tags = list(dict.fromkeys(tags))
        schema = self.database_schema
        for key in DEFINITION_LISTS:
            for item in getattr(schema, key) or []:
                if item.definition:
                    item.definition = redact_definition(
                        item.definition, engine, settings, language=getattr(item, "language", None)
                    )
        return self
