# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Generate Aurora PostgreSQL and MySQL DDL from the normalized collector schema.

Pure, deterministic, and LLM-free. Every column the type map cannot resolve
confidently becomes a residual marker (surfaced to the LLM), never a silent
guess. Foreign keys and secondary indexes are emitted after all CREATE TABLE
statements so table ordering never breaks a reference.

Tables are emitted into a single flat namespace when they all come from one schema. When
they come from more than one (``qualified``, #2455), each table is created in its source
schema (``"sales"."orders"``), the script opens with one ``CREATE SCHEMA IF NOT EXISTS``
per schema, and the draft names the table ``<schema>.<table>`` in its notes and keys
(``design_table_name``), so two schemas' tables of one name are two tables.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace

from src.contracts.aurora_design_delta import INDEX_METHODS, validate_aurora_type
from src.contracts.schema_design_input import (
    AgentColumn,
    AgentForeignKey,
    AgentIndex,
    AgentTable,
    ForeignKeyAction,
)
from src.shared.engine_names import display_engine
from src.shared.sql_identifiers import (
    UNSAFE_NAME_REASON,
    UnsafeIdentifierError,
    has_unprintable,
    quote_identifier,
)
from src.shared.table_keys import colliding_keys, is_system_schema, spans_schemas, table_key
from src.tools.schema.aurora_common.constraint_translator import (
    DefaultTranslation,
    draws_from_sequence,
    fk_on_delete_clause,
    identity_clause,
    mysql_auto_increment_clause,
    not_null_clause,
    translate_default,
)
from src.tools.schema.aurora_common.mysql_foreign_keys import is_lob, refused_pair
from src.tools.schema.aurora_common.mysql_row_size import (
    MYSQL_MAX_RECORD_BYTES,
    MYSQL_MAX_ROW_BYTES,
    RowSize,
    fit_row,
    lob_type,
    row_size,
)
from src.tools.schema.aurora_common.source_family import (
    classify_source_family,
    classify_type_family,
)
from src.tools.schema.aurora_common.source_types import resolve_source_type
from src.tools.schema.aurora_common.sql_safety import (
    SqlFragmentError,
    comment_text,
    index_definition_is_only,
    render_index_expressions,
    render_source_predicate,
)
from src.tools.schema.aurora_common.type_map import (
    TypeResolution,
    resolve_mysql_type,
    resolve_pg_type,
)


@dataclass(frozen=True)
class Dialect:
    """Per-engine DDL parametrization: identifier quoting, auto-increment clause, type resolver."""

    name: str
    quote_char: str
    auto_increment: Callable[[bool | None], str]
    resolve_type: Callable[..., TypeResolution]
    backslash_escapes: bool = False  # MySQL string literals treat \ as an escape

    def q(self, identifier: str) -> str:
        """``identifier`` quoted, or ``UnsafeIdentifierError`` for a name holding a control,
        format, surrogate or line separator character (#2381 review 2): ``_generate`` then
        leaves its object out with ``UNSAFE_NAME_REASON``."""
        return quote_identifier(identifier, self.quote_char)


POSTGRES = Dialect(
    name="aurora_postgresql",
    quote_char='"',
    auto_increment=identity_clause,
    resolve_type=resolve_pg_type,
)
MYSQL = Dialect(
    name="aurora_mysql",
    quote_char="`",
    auto_increment=mysql_auto_increment_clause,
    resolve_type=resolve_mysql_type,
    backslash_escapes=True,
)


@dataclass(frozen=True)
class TypeOverride:
    """A column type decided outside the type map (the model's delta, #273).

    Validated again here (the delta contract already did) so no caller can put
    an unchecked string into a column definition.
    """

    aurora_type: str
    reason: str = ""
    # The engine to check the type for; None checks it for either (a model's delta). Step 1
    # names Aurora PostgreSQL to give an enum column its "schema"."type" (#1834).
    engine: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "aurora_type", validate_aurora_type(self.aurora_type, self.engine))


TypeOverrides = dict[tuple[str, str], TypeOverride]


@dataclass
class ColumnDDL:
    name: str
    aurora_type: str
    source_type: str | None
    script_derived: bool
    needs_judgment: bool
    judgment_reason: str
    fragment: str  # e.g. '"email" VARCHAR(255) NOT NULL'
    nullable: bool
    # What the draft made of the source default (#611): the DEFAULT clause it
    # emits (" DEFAULT ..." or ""), and whether the column is an identity
    # (AUTO_INCREMENT) column, from the source or from a sequence default.
    default_clause: str = ""
    identity: bool = False
    default_dropped: bool = False  # the draft dropped it; the reason is a column note


@dataclass
class TableDDL:
    table_name: str  # the design's name for the table (``design_table_name``)
    columns: list[ColumnDDL]
    create_sql: str
    index_sql: list[str] = field(default_factory=list)
    fk_sql: list[str] = field(default_factory=list)
    # The schema the table is created in, None in a design of one schema (#2455), and the
    # CREATE SCHEMA statement the script runs first for it.
    schema_name: str | None = None
    schema_sql: str | None = None


def design_table_name(table: AgentTable, qualified: bool) -> str:
    """The design's name for ``table``: ``<schema>.<table>`` in a design whose tables come
    from more than one schema (#2455), else the table name. Notes, keys and type overrides
    use it; the SQL quotes the two parts apart (``quote_table``)."""
    if qualified and table.schema_name:
        return f"{table.schema_name}.{table.table_name}"
    return table.table_name


def quote_table(dialect: Dialect, table_name: str, schema: str | None = None) -> str:
    """The table as the SQL names it: ``"schema"."table"`` with a schema, else ``"table"``."""
    return f"{dialect.q(schema)}.{dialect.q(table_name)}" if schema else dialect.q(table_name)


def create_schema_sql(dialect: Dialect, schema: str) -> str:
    """The statement that creates a qualified design's schema, run before its tables."""
    return f"CREATE SCHEMA IF NOT EXISTS {dialect.q(schema)};"


@dataclass
class DdlResult:
    tables: list[TableDDL]
    full_ddl: str
    residuals: list[dict]
    # Source indexes the draft could not carry over as written: a partial-index
    # predicate Aurora cannot take, an access method it cannot create or the
    # collector cannot describe (#293), or an expression key the collector cannot
    # name (#295): {"table", "index", "reason"}.
    index_notes: list[dict] = field(default_factory=list)
    # Columns that carry over but need a look: {"table", "column", "kind", "reason"};
    # kind "default" (a source default the draft dropped, or turned into an
    # identity column, #156) or "time_zone" (a time-zone-aware type mapped to
    # one without, app-layer).
    column_notes: list[dict] = field(default_factory=list)
    # Source objects the draft does not create because their name cannot be quoted into SQL
    # (#2381 review 2, ``sql_identifiers``): {"table", "kind", "name", "reason"}, ``kind`` one
    # of table, column, primary key, index, foreign key. Never written into the DDL.
    left_out: list[dict] = field(default_factory=list)


def excerpt(text: str, limit: int = 80) -> str:
    """Collector text echoed into notes: repr'd (no raw newlines/quotes) and truncated."""
    return repr(text[:limit]) + ("..." if len(text) > limit else "")


def _resolve(
    col: AgentColumn, dialect: Dialect, source_family: str, indexed: bool
) -> TypeResolution:
    has_default = col.default_value is not None and not col.is_auto_increment
    """The source ``data_type`` first (PostgreSQL/MySQL sources, #274; Oracle/SQL Server
    date/time and LOB types, #2219), else the normalized type."""
    resolution = resolve_source_type(
        col.data_type,
        source_family=source_family,
        target=dialect.name,
        max_length=col.max_length,
        indexed=indexed,
        has_default=has_default,
        numeric_precision=col.numeric_precision,
        numeric_scale=col.numeric_scale,
        datetime_precision=col.datetime_precision,
    )
    if resolution is not None:
        return resolution
    return dialect.resolve_type(
        col.normalized_data_type,
        max_length=col.max_length,
        numeric_precision=col.numeric_precision,
        numeric_scale=col.numeric_scale,
    )


@dataclass
class _ColumnPlan:
    """A column's type before its definition is written (``_generate``): the resolution,
    and whether a model decided it (#273), which makes it judged rather than a residual."""

    resolution: TypeResolution
    judged: bool = False


def _plan_column(
    col: AgentColumn,
    dialect: Dialect,
    override: TypeOverride | None,
    source_family: str,
    indexed: bool,
) -> _ColumnPlan:
    if override is not None:
        # A model-decided type (#273): judged, so not script-derived and not a residual.
        return _ColumnPlan(
            TypeResolution(
                aurora_type=override.aurora_type, needs_judgment=True, reason=override.reason
            ),
            judged=True,
        )
    return _ColumnPlan(_resolve(col, dialect, source_family, indexed))


def _column_ddl(
    table_name: str,
    col: AgentColumn,
    residuals: list[dict],
    dialect: Dialect,
    plan: _ColumnPlan,
    *,
    notes: list[dict] | None = None,
    source_engine: str = "",
    identity_ok: bool = False,
) -> ColumnDDL:
    source_type = col.normalized_data_type.value if col.normalized_data_type else None
    notes = notes if notes is not None else []
    resolution = plan.resolution
    default = _default(
        table_name, col, resolution.aurora_type, dialect, notes, source_engine, identity_ok
    )
    if plan.judged:
        return _column_from(
            col, resolution, source_type, dialect, default, script_derived=False, table=table_name
        )
    if (
        dialect.backslash_escapes
        and default.kind == "string"
        and isinstance(col.default_value, str)
        and "\\" in col.default_value
        and not resolution.needs_judgment
    ):
        # The doubled backslash is exact only without NO_BACKSLASH_ESCAPES; a
        # session SET in the DDL would change sql_mode for whatever runs next,
        # so the column is left for review instead (rare: none on the samples).
        resolution = TypeResolution(
            resolution.aurora_type,
            needs_judgment=True,
            reason=(
                f"DEFAULT {excerpt(col.default_value)} contains a backslash, written as \\\\ "
                "for MySQL's default sql_mode; confirm the server does not set "
                "NO_BACKSLASH_ESCAPES (where it would be two characters) or set the default "
                "by hand."
            ),
        )
    if resolution.note:
        notes.append(
            {
                "table": table_name,
                "column": col.column_name,
                "kind": "time_zone",
                "reason": resolution.note,
            }
        )
    if resolution.needs_judgment:
        residuals.append(
            {
                "table": table_name,
                "column": col.column_name,
                "source_type": source_type or col.data_type,
                "fallback_type": resolution.aurora_type,
                "reason": resolution.reason,
            }
        )
    return _column_from(
        col,
        resolution,
        source_type,
        dialect,
        default,
        script_derived=not resolution.needs_judgment,
        table=table_name,
    )


def _default(
    table_name: str,
    col: AgentColumn,
    aurora_type: str,
    dialect: Dialect,
    notes: list[dict],
    source_engine: str,
    identity_ok: bool,
) -> DefaultTranslation:
    """The column's DEFAULT for the target, noting any default dropped or rewritten (#156)."""
    if col.is_auto_increment:
        # An identity/auto-increment column carries no DEFAULT clause.
        return DefaultTranslation()
    translated = translate_default(
        col.default_value,
        source_engine=source_engine,
        target=dialect.name,
        aurora_type=aurora_type,
        nullable=col.nullable,
        identity_ok=identity_ok,
    )
    if translated.reason:
        notes.append(
            {
                "table": table_name,
                "column": col.column_name,
                "kind": "default",
                # Collector text is echoed only through excerpt() (repr'd, truncated).
                "reason": f"DEFAULT {excerpt(str(col.default_value))} {translated.reason}",
            }
        )
    return translated


def _column_from(
    col: AgentColumn,
    resolution: TypeResolution,
    source_type: str | None,
    dialect: Dialect,
    default: DefaultTranslation,
    *,
    script_derived: bool,
    table: str,
) -> ColumnDDL:
    # The one place a column type is written (#1860): whatever produced it (the
    # source-type map, a normalized-type map, a residual's fallback or the model's
    # override), it passes the allowlist for this engine or nothing is written.
    try:
        aurora_type = validate_aurora_type(resolution.aurora_type, dialect.name)
    except ValueError as exc:
        raise ValueError(f"column {table}.{col.column_name}: {exc}") from exc
    auto_increment = dialect.auto_increment(
        col.is_auto_increment or default.identity
    )  # nosemgrep: is-function-without-parentheses -- property, not a method
    # Identity/auto-increment and default are mutually exclusive — a column
    # cannot be both an identity/auto-increment column and carry a DEFAULT clause.
    fragment = (
        f"{dialect.q(col.column_name)} {aurora_type}"
        f"{auto_increment}"
        f"{not_null_clause(col.nullable)}"
        f"{'' if auto_increment else default.clause}"
    )
    return ColumnDDL(
        name=col.column_name,
        aurora_type=aurora_type,
        source_type=source_type,
        script_derived=script_derived,
        needs_judgment=resolution.needs_judgment,
        judgment_reason=resolution.reason,
        fragment=fragment,
        nullable=col.nullable,
        default_clause="" if auto_increment else default.clause,
        identity=bool(auto_increment),
        # Dropped means a reason and no clause. A translation that rewrites a default
        # to nothing always says why, so it reads as dropped too, by design.
        default_dropped=bool(default.reason) and not default.clause and not auto_increment,
    )


def _mysql_primary_key_prefixes(
    table: AgentTable, columns: list[ColumnDDL], notes: list[dict]
) -> dict[str, int]:
    """Key prefix lengths for an Aurora MySQL primary key (#1623), by lower-cased column name.

    Only prefixes the source recorded (``PRIMARY KEY (url(255))``) are used, cut to fit the
    key limit with the other key parts. A primary key never gets a default prefix, since a
    prefix makes it stricter than the source's: a TEXT or BLOB key column with no recorded
    length, a shortened prefix and a key over the limit each add a note instead.
    """
    names = list(table.primary_key or [])
    lower = [c.lower() for c in names]
    known: dict[str, int | None] = {}
    for idx in table.indexes or []:
        if idx.prefix_lengths and is_primary_key_index(idx, table):
            known = {c.lower(): n for c, n in zip(idx.columns, idx.prefix_lengths, strict=False)}
            break
    plan = mysql_key_plan(names, [known.get(c) for c in lower], columns)

    def note(reason: str) -> None:
        notes.append(
            {"table": table.table_name, "index": "PRIMARY", "kind": "key_prefix", "reason": reason}
        )

    prefixes: dict[str, int] = {}
    missing: list[str] = []
    cut_strings = {c.lower() for c in plan.cut_strings}
    for pos, (name, key) in enumerate(zip(names, lower, strict=True)):
        chosen = plan.prefixes[pos] if plan.prefixes else None
        if chosen is None:
            continue
        if key in cut_strings:
            prefixes[key] = chosen  # #2614: the column keeps the length the source states
        elif known.get(key) is None:
            missing.append(name)
        else:
            prefixes[key] = chosen
    if missing:
        note(
            f"Primary key column(s) {', '.join(missing)} are TEXT or BLOB and the source records "
            "no key length: Aurora MySQL needs one (error 1170). Choose a prefix length or a "
            "VARCHAR(n) type. The draft adds none, since a prefix would make the key stricter "
            "than the source's."
        )
    if plan.cut_strings:
        notes.append(unique_not_kept_note(table.table_name, "PRIMARY", plan, "primary key"))
    cut = [c for c in plan.shrunk if known.get(c.lower()) is not None]
    if cut:
        note(
            f"Primary key prefix shortened on {', '.join(cut)} to keep the key within "
            f"{MYSQL_MAX_KEY_BYTES} bytes (4 bytes per character on utf8mb4). The key is "
            "stricter than the source's, so the data load can fail on duplicate keys: check "
            "the values before loading."
        )
    if not plan.fits:
        note(_over_limit_reason("Primary key"))
    elif plan.prefixes is None and plan.key_bytes > MYSQL_MAX_KEY_BYTES:
        note(_over_limit_reason("Primary key", plan.key_bytes))
    return prefixes


def _create_table_sql(
    table: AgentTable,
    columns: list[ColumnDDL],
    dialect: Dialect,
    notes: list[dict] | None = None,
    ref: tuple[str, str | None] | None = None,
) -> str:
    """``ref`` is the (table, schema) the SQL names, when ``table`` carries the design's
    qualified name (``_generate``); else the table's own name, with no schema."""
    prefixes: dict[str, int] = {}
    if table.primary_key and dialect is MYSQL:
        prefixes = _mysql_primary_key_prefixes(table, columns, notes if notes is not None else [])
    name, schema = ref or (table.table_name, None)
    return render_create_table(
        dialect,
        name,
        [c.fragment for c in columns],
        [(c, prefixes.get(c.lower())) for c in table.primary_key or []],
        schema=schema,
        identity_key=identity_key(
            dialect, [c.name for c in columns if c.identity], table.primary_key or []
        ),
    )


def identity_key(dialect: Dialect, identity: list[str], primary_key: list[str]) -> str | None:
    """The Aurora MySQL AUTO_INCREMENT column that needs a KEY of its own (#2614): MySQL
    takes one only as the first column of a key (ERROR 1075), and a SQL Server identity
    column need not be in any. None when the column leads the primary key, or there is none.
    """
    if dialect is not MYSQL or len(identity) != 1:
        return None
    first = primary_key[0].lower() if primary_key else None
    return None if identity[0].lower() == first else identity[0]


def render_create_table(
    dialect: Dialect,
    table_name: str,
    fragments: list[str],
    primary_key: list[tuple[str, int | None]],
    *,
    schema: str | None = None,
    identity_key: str | None = None,
) -> str:
    """One CREATE TABLE statement: each column fragment on its own line, then the PRIMARY
    KEY (column, Aurora MySQL key prefix or None) when there is one, then on Aurora MySQL
    ``KEY (<identity_key>)`` for an AUTO_INCREMENT column the primary key does not lead
    (#2614); the table in ``schema`` when given (#2455). A saved design's
    ``generated_ddl`` is rebuilt through this on every read (#2199)."""
    lines = [f"  {f}" for f in fragments]
    if primary_key:
        pk_cols = ", ".join(
            dialect.q(c) + _prefix_suffix([n for _, n in primary_key], pos)
            for pos, (c, _) in enumerate(primary_key)
        )
        lines.append(f"  PRIMARY KEY ({pk_cols})")
    if identity_key is not None:
        lines.append(f"  KEY ({dialect.q(identity_key)})")
    body = ",\n".join(lines)
    return f"CREATE TABLE {quote_table(dialect, table_name, schema)} (\n{body}\n);"


def is_primary_key_index(idx: AgentIndex, table: AgentTable) -> bool:
    """Whether ``idx`` is the index behind the table's PRIMARY KEY.

    Collectors do not always flag it (``is_primary``): PostgreSQL names it
    ``<table>_pkey`` and the offline parser only recognises MySQL's
    ``PRIMARY``. A unique, non-partial index on exactly the key columns (or a
    ``*_pkey`` one on the same column set) duplicates the PRIMARY KEY.

    Limitation: collectors report neither operator classes nor collations,
    so a unique index on the key columns with a different opclass or
    collation (e.g. ``text_pattern_ops``) is treated as a duplicate too.
    """
    if idx.is_primary:  # nosemgrep: is-function-without-parentheses -- property, not a method
        return True
    pk = [c.lower() for c in table.primary_key or []]
    cols = [c.lower() for c in idx.columns]
    # nosemgrep: is-function-without-parentheses -- field, not a method
    if not pk or not idx.is_unique or idx.predicate:
        return False
    return cols == pk or (idx.index_name.lower().endswith("_pkey") and set(cols) == set(pk))


def expression_indexes(table: AgentTable) -> list[AgentIndex]:
    """Source indexes with an expression key, which the draft cannot carry over.

    The collector names only the plain column keys (#295), so the key list is
    incomplete and anything the draft built from it would be a different index.
    They leave the draft through ``DdlResult.index_notes`` instead: a design's index
    statements are re-rendered from column lists wherever a saved design is read. Step
    1's DDL, which moves the source schema as is, recreates the ones it can check
    (``recreated_expression_index``, #2381).
    """
    return [i for i in table.indexes or [] if i.has_expressions]


def secondary_indexes(table: AgentTable) -> list[AgentIndex]:
    """The draft's secondary indexes, in ``TableDDL.index_sql`` order."""
    return [
        i
        for i in table.indexes or []
        if not i.has_expressions and not is_primary_key_index(i, table)
    ]


_TEXT_TYPES = ("VARCHAR", "CHAR", "CHARACTER", "TEXT", "CITEXT")


def _text_columns(columns: list[ColumnDDL]) -> set[str]:
    """Columns whose draft type is a (non-array) character type."""
    return {
        c.name
        for c in columns
        if "[" not in c.aurora_type
        and c.aurora_type.split("(")[0].split()[0].upper() in _TEXT_TYPES
    }


# #293: the PostgreSQL access methods a source index can keep. ``btree`` needs no USING;
# ``other`` has no PostgreSQL spelling, so it stays a plain B-tree index as before.
# ``fulltext`` and ``spatial`` (MySQL and SQL Server sources) are noted instead
# (``_DROPPED_METHODS``).
_PG_INDEX_METHODS = frozenset(INDEX_METHODS) - {"btree"}
# What PostgreSQL builds, which a source index from another engine can break: only a
# B-tree is UNIQUE, a hash or SP-GiST index takes one column, and a GIN or GiST index needs
# a default operator class for every column. These draft types have one (GIN also takes
# any array; GiST takes none); HSTORE, GEOMETRY and GEOGRAPHY bring theirs with the
# extension the column already needs. For any other column the source index used an
# operator class the collector does not record. Review of #1506.
_PG_ONE_COLUMN_METHODS = frozenset({"hash", "spgist"})
_PG_DEFAULT_OPCLASS_TYPES = {
    "gin": frozenset({"TSVECTOR", "JSONB", "HSTORE"}),
    "gist": frozenset(
        {
            "TSVECTOR",
            "TSQUERY",
            "HSTORE",
            "POINT",
            "BOX",
            "POLYGON",
            "CIRCLE",
            "INT4RANGE",
            "INT8RANGE",
            "NUMRANGE",
            "TSRANGE",
            "TSTZRANGE",
            "DATERANGE",
            "GEOMETRY",
            "GEOGRAPHY",
        }
    ),
}
# The methods a target cannot create and no B-tree stands in for: a B-tree on the same
# columns would not serve the full-text, containment or geometric queries the index exists
# for, and can fail to build on long values. The draft notes such an index, with what to use
# on that target, instead of rendering one: GIN, GiST and SP-GiST on Aurora MySQL; FULLTEXT
# and SPATIAL on Aurora PostgreSQL, whose equivalents are the ones the mysql-fulltext-search
# and mysql-spatial-types gap rules name. On Aurora MySQL a BRIN index is rendered as a
# B-tree, which serves the same range scans, with a note.
# #2227: a SQL Server columnstore index stores columns for analytic scans and has no key; a
# B-tree over every column would serve none of its queries and fails the key limit.
_COLUMNSTORE_ALTERNATIVE = (
    "Serve the analytic scans it exists for from an analytics store, such as Amazon Redshift "
    "through a zero-ETL integration, or drop it."
)
_DROPPED_METHODS: dict[str, dict[str, str]] = {
    MYSQL.name: {
        **dict.fromkeys(
            ("gin", "gist", "spgist"),
            "Use a FULLTEXT or SPATIAL index where one fits the columns, or serve the search "
            "from the application layer.",
        ),
        "columnstore": _COLUMNSTORE_ALTERNATIVE,
    },
    POSTGRES.name: {
        "columnstore": _COLUMNSTORE_ALTERNATIVE,
        "fulltext": (
            "Use PostgreSQL full-text search: a tsvector column or expression with a GIN "
            "index, queried with @@ and to_tsquery."
        ),
        "spatial": "Use the PostGIS extension: a geometry or geography column with a GiST index.",
    },
}
# #1596: the source methods Aurora MySQL keeps, as the index kind (CREATE FULLTEXT INDEX)
# rather than USING, where the draft's columns take it: FULLTEXT on character columns,
# SPATIAL on one NOT NULL geometry column, neither UNIQUE. A plain index in their place
# fails on TEXT (error 1170); where the draft cannot keep the kind, it renders one with a note.
_MYSQL_INDEX_KINDS = frozenset({"fulltext", "spatial"})
_MYSQL_SPATIAL_TYPES = ("GEOMETRY", "POINT", "LINESTRING", "POLYGON", "COLLECTION")  # MULTI*


def index_method(index: AgentIndex) -> str | None:
    """The source index's access method, or None for an input written before #293."""
    return index.index_type.value if index.index_type else None


def _dropped(index: AgentIndex, dialect: Dialect) -> bool:
    """Whether the draft notes ``index`` instead of rendering it on ``dialect``."""
    return index_method(index) in _DROPPED_METHODS[dialect.name]


def _has_default_opclass(method: str, aurora_type: str) -> bool:
    if aurora_type.endswith("[]"):
        return method == "gin"
    base = aurora_type.split("(")[0].strip().upper()
    return base in _PG_DEFAULT_OPCLASS_TYPES[method]


def pg_method_conflict(
    method: str,
    unique: bool,
    index_columns: list[str],
    column_ddls: list[ColumnDDL],
    *,
    no_opclass_because: str,
) -> str:
    """Why Aurora PostgreSQL cannot build a ``method`` index on ``index_columns`` (UNIQUE when
    ``unique``) with these column types, or "" when it can. The draft checks a source index
    with it and the merge checks the model's delta, so both follow one rule;
    ``no_opclass_because`` says why a GIN or GiST index names no other operator class."""
    if method not in _PG_INDEX_METHODS:
        return ""  # a B-tree takes any columns and can be UNIQUE
    why = ""
    if unique:
        why = "only a B-tree index can be UNIQUE in PostgreSQL"
    elif method in _PG_ONE_COLUMN_METHODS and len(index_columns) > 1:
        why = f"a PostgreSQL {method} index takes one column, and this one has {len(index_columns)}"
    elif method in _PG_DEFAULT_OPCLASS_TYPES:
        types = {c.name.lower(): c.aurora_type for c in column_ddls}
        lacking = [
            f"{name} ({types.get(name.lower(), 'unknown type')})"
            for name in index_columns
            if not _has_default_opclass(method, types.get(name.lower(), ""))
        ]
        if lacking:
            why = (
                f"no default {method} operator class covers {', '.join(lacking)}, and "
                f"{no_opclass_because} (such as {method}_trgm_ops from pg_trgm on text, or "
                f"btree_{method} on a scalar)"
            )
    return why


def _pg_index_method(index: AgentIndex, columns: list[ColumnDDL]) -> tuple[str | None, str]:
    """The method an Aurora PostgreSQL draft keeps for ``index`` (None: a plain B-tree) and,
    when it cannot keep the source's, the index note that says why ("" otherwise)."""
    method = index_method(index)
    if method is None or method not in _PG_INDEX_METHODS:
        return None, ""
    why = pg_method_conflict(
        method,
        index.is_unique,
        index.columns,
        columns,
        no_opclass_because="the collector does not record the one the source index used",
    )
    if why:
        return None, f"{method.upper()} index carried over as a B-tree: {why}."
    return method, ""


def _mysql_index_kind(index: AgentIndex, columns: list[ColumnDDL]) -> tuple[str | None, str]:
    """The kind an Aurora MySQL draft keeps for ``index`` (FULLTEXT or SPATIAL; None: a plain
    B-tree) and, when it cannot keep the source's, the index note that says why ("" otherwise)."""
    method = index_method(index)
    if method not in _MYSQL_INDEX_KINDS:
        return None, ""
    types = {c.name.lower(): c.aurora_type for c in columns}
    nullable = {c.name.lower() for c in columns if c.nullable} if method == "spatial" else set()
    keys = [name.lower() for name in index.columns]
    kinds = [types.get(key, "").split("(")[0].upper() for key in keys]
    on = ", ".join(
        f"{name} ({types.get(key, 'unknown type')}{', nullable' if key in nullable else ''})"
        for name, key in zip(index.columns, keys, strict=True)
    )
    why = ""
    if index.is_unique:
        why = f"Aurora MySQL has no UNIQUE {method} index"
    elif method == "fulltext" and not all(k.endswith(("CHAR", "TEXT")) for k in kinds):
        why = f"a fulltext index takes only CHAR, VARCHAR and TEXT columns, and this one is on {on}"
    elif method == "spatial" and (
        len(keys) != 1 or not kinds[0].endswith(_MYSQL_SPATIAL_TYPES) or keys[0] in nullable
    ):
        why = f"a spatial index takes one NOT NULL geometry column, and this one is on {on}"
    if why:
        return None, f"{method.upper()} index carried over as a B-tree: {why}."
    return method, ""


def rendered_method(index: AgentIndex, dialect: Dialect, columns: list[ColumnDDL]) -> str | None:
    """The method the draft renders for ``index`` on ``dialect``, or None for a plain
    B-tree: a USING method on Aurora PostgreSQL, FULLTEXT or SPATIAL on Aurora MySQL."""
    if dialect is POSTGRES:
        return _pg_index_method(index, columns)[0]
    return _mysql_index_kind(index, columns)[0]


def rendered_key(
    index: AgentIndex, dialect: Dialect, columns: list[ColumnDDL]
) -> tuple[bool, list[int | None] | None]:
    """Whether the draft keeps ``index`` UNIQUE, and its Aurora MySQL key prefixes (#1623)."""
    # nosemgrep: is-function-without-parentheses -- field, not a method
    unique = bool(index.is_unique)
    if dialect is not MYSQL:
        return unique, None
    kind = rendered_method(index, MYSQL, columns)  # #1596: FULLTEXT/SPATIAL take no prefix
    plan = mysql_key_plan(index.columns, index.prefix_lengths, columns, kind)
    return unique and not plan.weakens_unique, plan.prefixes


def carried_indexes(table: AgentTable, dialect: Dialect) -> list[AgentIndex]:
    """The secondary indexes the draft renders on ``dialect``, in ``TableDDL.index_sql``
    order: all but the ones ``_index_sql`` notes instead (``_DROPPED_METHODS``: GIN, GiST
    and SP-GiST on Aurora MySQL, FULLTEXT and SPATIAL on Aurora PostgreSQL)."""
    return [i for i in secondary_indexes(table) if not _dropped(i, dialect)]


# #1623: Aurora MySQL (InnoDB) rejects an index on a TEXT or BLOB column without a key
# prefix (error 1170), and a key longer than 3072 bytes (error 1071). The draft costs a
# character key part at 4 bytes per character (utf8mb4, the Aurora MySQL 3 default) and a
# binary key part at its length. 191 is the default prefix when the source records none: it
# fits one column in 767 bytes, the oldest InnoDB limit.
MYSQL_DEFAULT_KEY_PREFIX = 191
MYSQL_MAX_KEY_BYTES = 3072
_MIN_USEFUL_PREFIX = 16
_MYSQL_TEXT_TYPES = frozenset({"TINYTEXT", "TEXT", "MEDIUMTEXT", "LONGTEXT"})
_MYSQL_BLOB_TYPES = frozenset({"TINYBLOB", "BLOB", "MEDIUMBLOB", "LONGBLOB"})
_MYSQL_CHAR_TYPES = frozenset({"VARCHAR", "CHAR"})
_MYSQL_BINARY_TYPES = frozenset({"VARBINARY", "BINARY"})
_MYSQL_OTHER_PART_BYTES = 8  # an int, date or similar key part; small next to a string
# FULLTEXT and SPATIAL keys take no prefix; a prefix there would make them a B-tree.
_MYSQL_NO_PREFIX_METHODS = frozenset({"fulltext", "spatial"})
_TYPE_RE = re.compile(r"^\s*([A-Za-z]+)\s*(?:\(\s*(\d+))?")


@dataclass
class KeyPlan:
    """How the draft renders one Aurora MySQL index key (#1623)."""

    prefixes: list[int | None] | None = None
    defaulted: list[str] = field(default_factory=list)  # TEXT/BLOB columns given the default
    shrunk: list[str] = field(default_factory=list)  # prefixes cut to fit 3072 bytes
    # #2614: CHAR/VARCHAR/BINARY/VARBINARY columns, of the length the source states, given a
    # prefix so the key fits 3072 bytes; the column keeps its length, the key does not.
    cut_strings: list[str] = field(default_factory=list)
    fits: bool = True
    key_bytes: int = 0

    @property
    def weakens_unique(self) -> bool:
        """A prefix the source did not have: it would reject rows the source accepts."""
        return bool(self.defaulted or self.shrunk)


def _key_part(aurora_type: str) -> tuple[str, int | None]:
    m = _TYPE_RE.match(aurora_type)
    if not m:
        return "", None
    return m.group(1).upper(), int(m.group(2)) if m.group(2) else None


def mysql_key_plan(
    index_columns: list[str],
    known: list[int | None] | None,
    column_ddls: list[ColumnDDL],
    method: str | None = None,
) -> KeyPlan:
    """The key prefixes of an Aurora MySQL index and whether the key fits 3072 bytes.

    A source prefix is kept on a character or binary column, unless the column is no
    longer than the prefix (error 1089). A TEXT or BLOB column with no known prefix gets
    ``MYSQL_DEFAULT_KEY_PREFIX``. When the key is over the byte limit the prefixes are cut
    to share what the unprefixed parts leave; ``fits`` is False when they cannot be cut
    to a useful length. ``method`` is the kind the draft renders (``rendered_method``):
    a FULLTEXT or SPATIAL index gets no prefix.
    """
    if method in _MYSQL_NO_PREFIX_METHODS:
        return KeyPlan()
    types = {c.name.lower(): _key_part(c.aurora_type) for c in column_ddls}
    fixed = 0
    # (position, requested chars or bytes, bytes per unit, defaulted) of each shrinkable part
    flex: list[tuple[int, int, int, bool]] = []
    # Whole string parts: (position, width, bytes per unit).
    strings: list[tuple[int, int, int]] = []
    for pos, name in enumerate(index_columns):
        base, length = types.get(name.lower(), ("", None))
        source = known[pos] if known and pos < len(known) else None
        if base in _MYSQL_TEXT_TYPES | _MYSQL_BLOB_TYPES:
            unit = 4 if base in _MYSQL_TEXT_TYPES else 1
            flex.append((pos, source or MYSQL_DEFAULT_KEY_PREFIX, unit, source is None))
        elif base in _MYSQL_CHAR_TYPES | _MYSQL_BINARY_TYPES:
            unit = 4 if base in _MYSQL_CHAR_TYPES else 1
            width = length if length is not None else (1 if base in ("CHAR", "BINARY") else 255)
            if source is not None and source < width:
                flex.append((pos, source, unit, False))
            else:
                fixed += width * unit
                strings.append((pos, width, unit))
        else:
            fixed += _MYSQL_OTHER_PART_BYTES
    cut: set[int] = set()
    wanted_flex = sum(w * u for _, w, u, _ in flex)
    has_lob = any(
        types.get(n.lower(), ("", None))[0] in _MYSQL_TEXT_TYPES | _MYSQL_BLOB_TYPES
        for n in index_columns
    )
    if strings and not has_lob and fixed + wanted_flex > MYSQL_MAX_KEY_BYTES:
        # #2614: whole strings over the limit take a prefix too, never a shorter type. A
        # key with a TEXT or BLOB part keeps its rule: it fits with a useful prefix, or is
        # not created.
        for pos, width, unit in strings:
            fixed -= width * unit
            flex.append((pos, width, unit, False))
            cut.add(pos)
    if not flex:
        return KeyPlan(key_bytes=fixed)
    prefixes: list[int | None] = [None] * len(index_columns)
    plan = KeyPlan(prefixes=prefixes)
    budget = MYSQL_MAX_KEY_BYTES - fixed
    remaining = len(flex)
    # Smallest request first: a short prefix keeps its length, the long ones share the rest.
    for pos, wanted, unit, defaulted in sorted(flex, key=lambda f: f[1] * f[2]):
        share = budget // remaining
        take = min(wanted * unit, share)
        chars = take // unit
        if chars < min(wanted, _MIN_USEFUL_PREFIX):
            plan.fits = False
            chars = max(chars, 1)
        if chars < wanted:
            plan.shrunk.append(index_columns[pos])
            if pos in cut:
                plan.cut_strings.append(index_columns[pos])
        elif pos in cut:
            prefixes[pos] = None  # the whole column fits after all: no prefix
            budget -= chars * unit
            remaining -= 1
            continue
        elif defaulted:
            plan.defaulted.append(index_columns[pos])
        prefixes[pos] = chars
        budget -= chars * unit
        remaining -= 1
    plan.key_bytes = MYSQL_MAX_KEY_BYTES - budget
    if budget < 0:
        plan.fits = False
    plan.cut_strings = [
        index_columns[pos] for pos in sorted(cut) if index_columns[pos] in plan.cut_strings
    ]
    return plan


# #2227: the most a PostgreSQL B-tree index row holds on 8 KB pages; a longer row fails the
# INSERT or UPDATE that writes it ("index row size exceeds btree maximum").
PG_MAX_INDEX_ROW_BYTES = 2704
_PG_UNBOUNDED_TYPES = frozenset({"TEXT", "BYTEA", "JSON", "JSONB", "XML", "CITEXT"})
_PG_SIZED_TEXT_TYPES = frozenset({"VARCHAR", "CHAR", "CHARACTER"})


def _pg_part_bytes(aurora_type: str) -> int | None:
    """The most bytes one value of ``aurora_type`` adds to a PostgreSQL index row (4 per
    character), or None when it has no bound."""
    base, length = _key_part(aurora_type)
    if base in _PG_UNBOUNDED_TYPES or (base in _PG_SIZED_TEXT_TYPES and length is None):
        return None
    if base in _PG_SIZED_TEXT_TYPES and length is not None:
        return length * 4
    return _MYSQL_OTHER_PART_BYTES


def _include_notes(
    table: AgentTable, idx: AgentIndex, dialect: Dialect, column_ddls: list[ColumnDDL]
) -> list[dict]:
    """What the draft says about a source index's INCLUDE columns (#2227).

    Aurora MySQL has no INCLUDE: the columns it drops are named, except the primary key's,
    which every InnoDB secondary index stores anyway. Aurora PostgreSQL keeps INCLUDE, and
    its B-tree rows hold at most ``PG_MAX_INDEX_ROW_BYTES``: unbounded or long INCLUDE
    columns are named.
    """
    if not idx.included_columns:
        return []
    note = {"table": table.table_name, "index": idx.index_name}
    if dialect is MYSQL:
        pk = {c.lower() for c in table.primary_key or []}
        dropped = [c for c in idx.included_columns if c.lower() not in pk]
        if not dropped:
            return []
        return [
            {
                **note,
                "reason": (
                    f"Non-key columns {', '.join(dropped)} not carried over: the source index "
                    "stores them without keying them (INCLUDE, or the partitioning column SQL "
                    "Server adds) and Aurora MySQL has no INCLUDE clause, so the index no longer "
                    "covers the queries that read them and each such query looks up the row. "
                    "Add them as trailing key "
                    f"columns where the key stays within {MYSQL_MAX_KEY_BYTES} bytes (not on a "
                    "UNIQUE index, whose uniqueness would then cover them too), or accept the "
                    "extra lookups."
                ),
            }
        ]
    types = {c.name.lower(): c.aurora_type for c in column_ddls}
    sizes = {c: _pg_part_bytes(types.get(c.lower(), "")) for c in idx.included_columns}
    unbounded = [c for c, n in sizes.items() if n is None]
    keys = [_pg_part_bytes(types.get(c.lower(), "")) for c in idx.columns]
    total = sum(n or 0 for n in [*keys, *sizes.values()])
    if not unbounded and total <= PG_MAX_INDEX_ROW_BYTES:
        return []
    named = unbounded or [c for c, n in sizes.items() if n and n > _MYSQL_OTHER_PART_BYTES]
    return [
        {
            **note,
            "reason": (
                f"INCLUDE columns {', '.join(named)} can make an index row longer than the "
                f"{PG_MAX_INDEX_ROW_BYTES} bytes an Aurora PostgreSQL B-tree row holds, and "
                "an INSERT or UPDATE writing such a row fails. Confirm the longest values fit, "
                "or leave the long columns out of INCLUDE."
            ),
        }
    ]


def _pk_copy_include_notes(table: AgentTable) -> list[dict]:
    """Aurora PostgreSQL: a source index the draft drops as a copy of the primary key, but
    whose INCLUDE columns the primary key does not store (#2227)."""
    return [
        {
            "table": table.table_name,
            "index": idx.index_name,
            "reason": (
                f"Index left out as a copy of the primary key, but it also stores INCLUDE "
                f"columns {', '.join(idx.included_columns)}, which the primary key index does "
                "not cover on Aurora PostgreSQL. Create it as a UNIQUE index on the key with "
                "INCLUDE if the queries it serves read them."
            ),
        }
        for idx in table.indexes or []
        if idx.included_columns and not idx.has_expressions and is_primary_key_index(idx, table)
    ]


def unique_not_kept_note(table: str, index: str, plan: KeyPlan, what: str = "unique index") -> dict:
    """The note for a unique key Aurora MySQL can keep only on prefixes of columns whose
    length the source states (#2614): their whole values are over the 3,072-byte key limit,
    so the target does not enforce the source's uniqueness. It becomes an app-layer note
    the migration risks count as application work (``unique_key_not_kept``)."""
    cols = ", ".join(plan.cut_strings)
    return {
        "table": table,
        "index": index,
        "kind": "unique_not_kept",
        "reason": (
            f"The {what} is not kept on Aurora MySQL: {cols} keep their source lengths, and "
            f"their whole values are over the {MYSQL_MAX_KEY_BYTES}-byte key limit (4 bytes per "
            "character on utf8mb4), so the key holds only a prefix of them. Rows the source "
            "keeps apart can collide on that prefix and fail the load, and the target does "
            "not enforce the source's uniqueness. Resolve it before you move the table: "
            "enforce it in the application, key a hash of the values in a generated column, "
            "or shorten the columns once the data allows it."
        ),
    }


def _key_prefix_note(table: str, index: str, plan: KeyPlan, unique: bool) -> dict:
    """The index note for a prefix the source did not have (``kind`` key_prefix)."""
    parts = []
    if plan.defaulted:
        parts.append(
            f"Key prefix of {MYSQL_DEFAULT_KEY_PREFIX} characters added on "
            f"{', '.join(plan.defaulted)}: Aurora MySQL cannot index a TEXT or BLOB column "
            "without a prefix length and the source records none."
        )
    if plan.shrunk:
        parts.append(
            f"Key prefix shortened on {', '.join(plan.shrunk)} to keep the key within "
            f"{MYSQL_MAX_KEY_BYTES} bytes (4 bytes per character on utf8mb4)."
        )
    if plan.cut_strings:
        parts.append(
            f"{', '.join(plan.cut_strings)} keep the lengths the source states; only the "
            "index keys a prefix of them."
        )
    parts.append("Confirm the lengths against the values and the queries.")
    if unique:
        parts.append(
            "The index is carried over as non-unique, since a prefix would reject rows the "
            "source accepts; enforce uniqueness another way."
        )
    return {"table": table, "index": index, "kind": "key_prefix", "reason": " ".join(parts)}


# Why an index is not created, the one sentence the draft has written since it first left
# one out (#1623); a saved design's skipped-index comment must end with exactly this (#2199).
NOT_CREATED_REASON = (
    f"its key parts cannot share {MYSQL_MAX_KEY_BYTES} bytes on Aurora MySQL (4 bytes per "
    "character on utf8mb4) with a useful prefix on its TEXT or BLOB columns. Index fewer or "
    "shorter columns, or serve the lookups another way."
)


def _not_created_reason(plan: KeyPlan) -> str:
    return NOT_CREATED_REASON


def _over_limit_reason(what: str, key_bytes: int | None = None) -> str:
    size = f" is {key_bytes} bytes and" if key_bytes else ""
    return (
        f"{what}{size} is over the {MYSQL_MAX_KEY_BYTES}-byte Aurora MySQL key limit "
        "(4 bytes per character on utf8mb4), which MySQL rejects (error 1071). Shorten the "
        "column or key a prefix of it."
    )


SKIPPED_INDEX_PREFIX = "-- Index "
SKIPPED_INDEX_SUFFIX = f" not created: {NOT_CREATED_REASON}"
# Characters a ``--`` comment may not carry: every C0 and C1 control character (``\r``
# among them, which some viewers read as a line break) and the Unicode line separators.
_COMMENT_UNSAFE = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def comment_name(table_name: str, index_name: str) -> str:
    """``table.index`` as a skipped-index comment writes it: each control character or line
    separator replaced by a space, then the whitespace collapsed, so the comment is one
    line and nothing after it is part of it. A saved design's comment is checked against
    this (#2199)."""
    return comment_text(_COMMENT_UNSAFE.sub(" ", f"{table_name}.{index_name}"))


def skipped_index_comment(table_name: str, index_name: str) -> str:
    """The SQL comment standing in for an index the key limit rules out."""
    return f"{SKIPPED_INDEX_PREFIX}{comment_name(table_name, index_name)}{SKIPPED_INDEX_SUFFIX}"


def _skipped_index(table_name: str, idx: AgentIndex, plan: KeyPlan) -> str:
    """A SQL comment standing in for an index the key limit rules out, so the draft keeps
    one statement per source index and the DDL still applies."""
    return skipped_index_comment(table_name, idx.index_name)


def _index_sql(
    table: AgentTable,
    dialect: Dialect,
    notes: list[dict],
    column_ddls: list[ColumnDDL],
    ref: tuple[str, str | None] | None = None,
) -> list[str]:
    """``ref`` as for ``_create_table_sql``."""
    statements: list[str] = []
    ref_name, ref_schema = ref or (table.table_name, None)
    columns = [c.column_name for c in table.columns]
    for idx in expression_indexes(table):
        # The collector names only the plain keys, so an index built from them
        # would be narrower than the source -- and a UNIQUE one would reject
        # rows the source accepts. Leave it out and say why.
        unique = bool(idx.is_unique)  # nosemgrep: is-function-without-parentheses
        # The expressions alone, not the whole CREATE statement: a real
        # pg_get_indexdef runs well past excerpt()'s cut, and what the
        # customer needs in order to recreate the index is the part the draft
        # could not carry over.
        keys = idx.index_expressions or idx.index_def
        notes.append(
            {
                "table": table.table_name,
                "index": idx.index_name,
                "reason": (
                    "Source index has expression keys"
                    + (f" ({excerpt(keys)})" if keys else "")
                    + ": the draft leaves it out rather than create "
                    + ("a UNIQUE index" if unique else "an index")
                    + " on part of its keys."
                    + (
                        " Recreate it on the target to keep the uniqueness it enforces."
                        if unique
                        else " Recreate it on the target."
                    )
                ),
            }
        )
    text_columns = _text_columns(column_ddls)
    dropped = _DROPPED_METHODS[dialect.name]
    target = display_engine(dialect.name)
    for idx in secondary_indexes(table):
        method = index_method(idx)
        if method in dropped:
            notes.append(
                {
                    "table": table.table_name,
                    "index": idx.index_name,
                    "reason": (
                        f"{method.upper()} index not carried over: {target} has no {method} "
                        "access method, and a B-tree on the same columns would not serve the "
                        f"queries it exists for. {dropped[method]}"
                    ),
                }
            )
    if dialect is POSTGRES:
        notes.extend(_pk_copy_include_notes(table))
    for idx in carried_indexes(table, dialect):
        method = index_method(idx)
        if dialect is POSTGRES:
            using, why = _pg_index_method(idx, column_ddls)
        else:
            using, why = _mysql_index_kind(idx, column_ddls)
        if why:
            notes.append({"table": table.table_name, "index": idx.index_name, "reason": why})
        notes.extend(_include_notes(table, idx, dialect, column_ddls))
        if dialect is MYSQL and method == "brin":
            notes.append(
                {
                    "table": table.table_name,
                    "index": idx.index_name,
                    "reason": (
                        "BRIN index carried over as a B-tree: Aurora MySQL has no brin access "
                        "method. A B-tree serves the same range scans but is larger."
                    ),
                }
            )
        # nosemgrep: is-function-without-parentheses -- field, not a method
        unique = bool(idx.is_unique)
        where_sql = None
        if idx.predicate:
            reason = ""
            if dialect is MYSQL:
                reason = "Aurora MySQL has no partial indexes"
            else:
                try:
                    where_sql = render_source_predicate(
                        idx.predicate, columns, dialect.q, text_columns
                    )
                except SqlFragmentError as exc:
                    reason = f"the predicate is outside the supported grammar ({exc})"
            if where_sql is None:
                notes.append(
                    {
                        "table": table.table_name,
                        "index": idx.index_name,
                        "reason": (
                            f"Partial index (WHERE {excerpt(idx.predicate)}) carried over as a "
                            "full "
                            f"{'non-unique ' if unique else ''}index: {reason}."
                            + (
                                " Uniqueness over the subset must be enforced another way."
                                if unique
                                else ""
                            )
                        ),
                    }
                )
                unique = False  # a full UNIQUE index would reject rows the source accepts
        prefixes = None
        if dialect is MYSQL:
            # #1596: the kind the draft keeps; a FULLTEXT or SPATIAL index it renders as a
            # B-tree instead takes a prefix like any other
            plan = mysql_key_plan(idx.columns, idx.prefix_lengths, column_ddls, using)
            if not plan.fits:
                statements.append(_skipped_index(table.table_name, idx, plan))
                notes.append(
                    {
                        "table": table.table_name,
                        "index": idx.index_name,
                        "kind": "key_prefix",
                        "reason": f"Index not created: {_not_created_reason(plan)}",
                    }
                )
                continue
            prefixes = plan.prefixes
            if plan.prefixes is None and plan.key_bytes > MYSQL_MAX_KEY_BYTES:
                notes.append(
                    {
                        "table": table.table_name,
                        "index": idx.index_name,
                        "kind": "key_prefix",
                        "reason": _over_limit_reason("Index", plan.key_bytes),
                    }
                )
            if plan.defaulted or plan.shrunk:
                notes.append(_key_prefix_note(table.table_name, idx.index_name, plan, unique))
                if unique and plan.cut_strings:
                    notes.append(unique_not_kept_note(table.table_name, idx.index_name, plan))
                unique = False  # a UNIQUE prefix index would reject rows the source accepts
        try:
            statement = render_index(
                dialect,
                ref_name,
                idx.index_name,
                idx.columns,
                unique=unique,
                method=using,
                # #2227: a SQL Server INCLUDE column stays a stored column on Aurora
                # PostgreSQL; Aurora MySQL has no INCLUDE and keys only the key columns.
                include=idx.included_columns if dialect is POSTGRES else None,
                where_sql=where_sql,
                prefix_lengths=prefixes,
                schema=ref_schema,
            )
        except UnsafeIdentifierError:
            # One statement per carried index still (``delta_merge`` zips them by name).
            statement = _unsafe_index_comment(table.table_name, idx.index_name)
            notes.append(
                {"table": table.table_name, "index": idx.index_name,
                 "kind": "unsafe_name", "reason": UNSAFE_NAME_REASON}
            )  # fmt: skip
        statements.append(statement)
    return statements


def _unsafe(table: str, kind: str, name: str) -> dict:
    """A left-out object's record: the names as collected (``DdlResult.left_out`` readers
    clean them before writing a comment), the fixed reason."""
    return {"table": table, "kind": kind, "name": name, "reason": UNSAFE_NAME_REASON}


def _unsafe_index_comment(table_name: str, index_name: str) -> str:
    return f"-- Index {comment_name(table_name, index_name)} not created: {UNSAFE_NAME_REASON}."


def _prefix_suffix(prefix_lengths: list[int | None] | None, pos: int) -> str:
    n = prefix_lengths[pos] if prefix_lengths and pos < len(prefix_lengths) else None
    if n is None:
        return ""
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise SqlFragmentError(f"index key prefix length must be a positive integer, got {n!r}")
    return f"({n})"


def render_index(
    dialect: Dialect,
    table_name: str,
    index_name: str,
    columns: list[str],
    *,
    unique: bool = False,
    method: str | None = None,
    include: list[str] | None = None,
    where_sql: str | None = None,
    prefix_lengths: list[int | None] | None = None,
    schema: str | None = None,
) -> str:
    """One CREATE INDEX statement with every identifier quoted by the dialect, on the table
    in ``schema`` when given (#2455).

    ``method``, ``include`` and ``where_sql`` are PostgreSQL-only, except that Aurora MySQL
    renders a ``fulltext`` or ``spatial`` method as the kind of a non-unique index (#1596);
    the caller validates them (``where_sql`` comes from ``sql_safety.render_predicate``).
    ``prefix_lengths`` is Aurora MySQL-only: one entry per column, rendered ``col(N)``; a
    FULLTEXT or SPATIAL index takes none (#1623).
    ``method`` is checked here too, so no text outside ``INDEX_METHODS`` reaches
    ``USING`` whatever the caller.
    """
    kind = "UNIQUE " if unique else ""
    if dialect is MYSQL and method in _MYSQL_INDEX_KINDS and not unique:
        kind, method = f"{method.upper()} ", None
    if method and method not in INDEX_METHODS:
        raise SqlFragmentError(f"unknown index method '{method}'")
    if kind not in ("", "UNIQUE ") and any(n is not None for n in prefix_lengths or []):
        raise SqlFragmentError(f"a {kind.strip()} index takes no key prefix")
    cols = ", ".join(
        dialect.q(c) + _prefix_suffix(prefix_lengths, pos) for pos, c in enumerate(columns)
    )
    sql = (
        f"CREATE {kind}INDEX {dialect.q(index_name)} ON {quote_table(dialect, table_name, schema)}"
    )
    if method:
        sql += f" USING {method}"
    sql += f" ({cols})"
    if include:
        sql += " INCLUDE (" + ", ".join(dialect.q(c) for c in include) + ")"
    if where_sql:
        sql += f" WHERE {where_sql}"
    return sql + ";"


def recreated_expression_index(
    table_name: str, idx: AgentIndex, column_ddls: list[ColumnDDL], schema: str | None = None
) -> tuple[str | None, str | None]:
    """An Aurora PostgreSQL ``CREATE INDEX`` for a PostgreSQL source's expression index
    (#2381), as ``(statement, None)``, or ``(None, why)`` when it cannot be created.

    Only the key text the strict grammar accepts is used (``render_index_expressions``),
    re-rendered key by key with the identifiers quoted. ``why`` is a fixed sentence that
    quotes none of the collector's text. Left out: an index mixing column and expression
    keys, one with INCLUDE columns or an access method other than B-tree, one whose
    expression or predicate is outside the grammar, and one whose source definition says
    more than the statement would (``sql_safety.index_definition_is_only``): an operator class, a sort
    order, a collation, NULLS NOT DISTINCT or storage parameters, which the expression
    text does not carry (#2381 review).
    """
    if has_unprintable(idx.index_name) or has_unprintable(table_name):
        return None, UNSAFE_NAME_REASON
    if idx.columns or idx.included_columns:
        return None, "this release does not recreate indexes that mix columns and expressions"
    if index_method(idx) not in (None, "btree"):
        return None, "this release recreates B-tree expression indexes only"
    columns = [c.name for c in column_ddls]
    text_columns = _text_columns(column_ddls)
    try:
        keys = render_index_expressions(
            idx.index_expressions or "", columns, POSTGRES.q, text_columns
        )
    except SqlFragmentError:
        return None, (
            "its expression is outside what this release can check: calls of lower, upper, "
            "md5, left or COALESCE on the table's columns"
        )
    where = ""
    if idx.predicate:
        try:
            where = " WHERE " + render_source_predicate(
                idx.predicate, columns, POSTGRES.q, text_columns
            )
        except SqlFragmentError:
            return None, "its predicate is outside the supported grammar"
    unique = bool(
        idx.is_unique
    )  # nosemgrep: is-function-without-parentheses -- field, not a method
    if not index_definition_is_only(idx.index_def, idx.index_expressions, idx.predicate, unique):
        return None, (
            "its source definition has more than its expression and predicate (an operator "
            "class, a sort order, a collation, NULLS NOT DISTINCT, INCLUDE or storage "
            "parameters), which this release does not recreate"
        )
    keys_sql = ", ".join(f"({k})" for k in keys)
    try:
        name, table = POSTGRES.q(idx.index_name), quote_table(POSTGRES, table_name, schema)
    except UnsafeIdentifierError:
        return None, UNSAFE_NAME_REASON
    return f"CREATE {'UNIQUE ' if unique else ''}INDEX {name} ON {table} ({keys_sql}){where};", None


def _fk_sql(
    table: AgentTable,
    dialect: Dialect,
    left_out: list[dict] | None = None,
    ref: tuple[str, str | None] | None = None,
    schemas_of: dict[str, list[str]] | None = None,
) -> list[str]:
    """``ref`` as for ``_create_table_sql``; ``schemas_of`` maps each bare table name of a
    qualified design (lower case) to the schemas that have it, for ``referenced_table``."""
    statements: list[str] = []
    name, schema = ref or (table.table_name, None)
    for fk in table.foreign_keys or []:
        resolved = referenced_table(
            fk.referenced_table, schema, schemas_of or {}, fk.referenced_schema
        )
        if resolved is None:
            # quotable_tables leaves such a key out of the base; never guess a schema.
            if left_out is not None:
                found = (schemas_of or {}).get(fk.referenced_table.lower(), [])
                left_out.append(_ambiguous_reference(table.table_name, fk, found))
            continue
        referenced, referenced_schema = resolved
        try:
            statements.append(
                render_foreign_key(
                    dialect,
                    name,
                    fk.constraint_name,
                    fk.columns,
                    referenced,
                    fk.referenced_columns,
                    fk.on_delete,
                    schema=schema,
                    referenced_schema=referenced_schema,
                )
            )
        except UnsafeIdentifierError:
            if left_out is not None:
                left_out.append(_unsafe(table.table_name, "foreign key", fk.constraint_name))
    return statements


def referenced_table(
    referenced: str,
    schema: str | None,
    schemas_of: dict[str, list[str]],
    referenced_schema: str | None = None,
) -> tuple[str, str | None] | None:
    """The (table, schema) a foreign key of a table in ``schema`` references (#2455). With
    the referenced table's schema the collection reports (``referenced_schema``, #2531) it
    is that schema's table. A collection written before #2531 reports the referenced table
    by its bare name only, so it is the table of that name in the key's own schema (as
    spelled), else the one other schema of the design that has it, else the key's own
    schema when no schema has it. None when two other schemas have it and the key's own
    does not: the reference is ambiguous (#2479 review), and the key is left out rather
    than guessed. With no schema (one-schema design) it is the name as is."""
    if schema is None:
        return referenced, None
    if referenced_schema:
        return referenced, referenced_schema
    found = schemas_of.get(referenced.lower(), [])
    if not found or schema in found:
        return referenced, schema
    if len(found) == 1:
        return referenced, found[0]
    return None


_CASE_FOLDED_SCHEMAS = frozenset({"mysql", "mariadb"})


def with_design_schema(
    fk: AgentForeignKey, own: str | None, schemas: list[str], source_engine: str | None
) -> AgentForeignKey:
    """``fk`` with its reported schema spelled as the design spells it (#2531 review): a
    MySQL or MariaDB host with ``lower_case_table_names=2`` reports a key's
    ``REFERENCED_TABLE_SCHEMA`` as its DDL spelled it (``CASEDB``) and the table's schema as
    stored (``casedb``), and both name one database. On the MySQL family a reported name
    that matches the key's own schema, or one schema of the design, once case is folded,
    takes that spelling (the own schema first). Every other engine compares schema names as
    spelled, as ``table_keys.spans_schemas`` does, so PostgreSQL's ``Sales`` and ``sales``
    stay two schemas."""
    reported = fk.referenced_schema
    if not reported or reported == own or reported in schemas:
        return fk
    if (source_engine or "").strip().lower() not in _CASE_FOLDED_SCHEMAS:
        return fk
    folded = reported.casefold()
    if own and own.casefold() == folded:
        return fk.model_copy(update={"referenced_schema": own})
    matches = [s for s in schemas if s.casefold() == folded]
    if len(matches) == 1:
        return fk.model_copy(update={"referenced_schema": matches[0]})
    return fk


def _other_schema_reference(table: str, fk: AgentForeignKey, schema: str) -> dict:
    """A foreign key of a one-schema design onto another schema (#2531): kept, it would
    reference this schema's table of the same name."""
    reason = (
        f"it references {fk.referenced_table} in schema {fk.referenced_schema}, which this "
        f"design of schema {schema} does not hold, so the key would point at {schema}'s own "
        f"table of that name; add it by hand once you place that table"
    )
    return {"table": table, "kind": "foreign key", "name": fk.constraint_name,
            "reason": reason, "feature": "ambiguous_reference"}  # fmt: skip


def other_schema(fk: AgentForeignKey, table: AgentTable) -> bool:
    """Whether ``fk`` of ``table`` references a table of another schema, as the collection
    reports it (#2531); False when it reports no schema for either."""
    return bool(
        fk.referenced_schema and table.schema_name and fk.referenced_schema != table.schema_name
    )


def schemas_by_name(tables: list[AgentTable]) -> dict[str, list[str]]:
    """Each bare table name (lower case) of a qualified design to the schemas that have it,
    as spelled, in table order."""
    schemas_of: dict[str, list[str]] = {}
    for t in tables:
        if t.schema_name:
            found = schemas_of.setdefault(t.table_name.lower(), [])
            if t.schema_name not in found:
                found.append(t.schema_name)
    return schemas_of


def _ambiguous_reference(table: str, fk: AgentForeignKey, schemas: list[str]) -> dict:
    """A foreign key whose bare referenced table is in two other schemas (#2479 review)."""
    reason = (
        f"its referenced table {fk.referenced_table} is in more than one other schema "
        f"({', '.join(sorted(schemas))}) and not in this table's, so the design cannot tell "
        "which one it references; add it by hand once you know"
    )
    return {"table": table, "kind": "foreign key", "name": fk.constraint_name,
            "reason": reason, "feature": "ambiguous_reference"}  # fmt: skip


def _unresolved_reference(table: str, fk: AgentForeignKey, schema: str) -> dict:
    """A foreign key whose referenced table, in the schema it resolves to, is not designed
    (#2525 review): never another schema's table of that name. Its note kind is
    ``ambiguous_reference``'s, so every deliverable that lists those names it too."""
    reason = (
        f"its referenced table {fk.referenced_table} in schema {schema} is not designed, so the "
        "key would point at no table; add it by hand once that table exists"
    )
    return {"table": table, "kind": "foreign key", "name": fk.constraint_name,
            "reason": reason, "feature": "ambiguous_reference"}  # fmt: skip


def _colliding_table(label: str, qualified: bool = True) -> dict:
    """A table whose key another table of the design has (#2479 review): in a design of one
    schema, its bare name folded (#2478, ``Orders`` and ``orders``)."""
    what = "its schema and name match" if qualified else "its name matches"
    reason = (
        f"{what} another table of the design once case and quote marks "
        "are ignored, so neither is designed; rename one, or design them by hand"
    )
    return {"table": label, "kind": "table", "name": label, "reason": reason,
            "feature": "colliding_table_name"}  # fmt: skip


def _system_table(table: AgentTable) -> dict:
    """A table of a system schema (#2478): the database creates and owns it."""
    label = f"{table.schema_name}.{table.table_name}"
    reason = (
        f"it is in the system schema {table.schema_name}, which the database creates and "
        "owns, so the design does not create it"
    )
    return {"table": label, "kind": "table", "name": label, "reason": reason,
            "feature": "system_schema"}  # fmt: skip


def render_foreign_key(
    dialect: Dialect,
    table_name: str,
    constraint_name: str,
    columns: list[str],
    referenced_table: str,
    referenced_columns: list[str],
    on_delete: ForeignKeyAction | None,
    *,
    schema: str | None = None,
    referenced_schema: str | None = None,
) -> str:
    """One ALTER TABLE ... ADD CONSTRAINT ... FOREIGN KEY statement, every identifier quoted,
    each table in its schema when given (#2455). A saved design's ``foreign_keys`` are
    re-rendered through this on every read (#2199)."""
    local = ", ".join(dialect.q(c) for c in columns)
    ref = ", ".join(dialect.q(c) for c in referenced_columns)
    target = quote_table(dialect, referenced_table, referenced_schema)
    return (
        f"ALTER TABLE {quote_table(dialect, table_name, schema)} "
        f"ADD CONSTRAINT {dialect.q(constraint_name)} "
        f"FOREIGN KEY ({local}) REFERENCES {target} ({ref})"
        f"{fk_on_delete_clause(on_delete)};"
    )


def _key_columns(table: AgentTable, dialect: Dialect) -> set[str]:
    """Columns in the primary key, an index the draft renders, or a foreign key."""
    cols = {c.lower() for c in table.primary_key or []}
    for idx in table.indexes or []:
        if _dropped(idx, dialect):
            continue  # #293: the draft renders no index on these columns
        cols.update(c.lower() for c in idx.columns)
    for fk in table.foreign_keys or []:
        cols.update(c.lower() for c in fk.columns)
    return cols


# #2219: an Oracle or SQL Server LOB in a secondary index keeps its type and takes the
# key prefix the index renders with (#1623); SQL Server also lists an index's INCLUDE
# columns (``nvarchar(max)`` ones among them) with its keys, and narrowing those to a
# VARCHAR would cut the data. Only a primary or foreign key, which takes no prefix here,
# makes the column a residual.
_NATIVE_KEY_FAMILIES = frozenset({"oracle", "sqlserver"})


def _constraint_columns(table: AgentTable) -> set[str]:
    """Columns in the primary key or a foreign key."""
    cols = {c.lower() for c in table.primary_key or []}
    for fk in table.foreign_keys or []:
        cols.update(c.lower() for c in fk.columns)
    return cols


def _identity_ok(table: AgentTable, col: AgentColumn, dialect: Dialect, has_auto: bool) -> bool:
    """Whether a sequence default may make ``col`` an identity column (#156).

    Identity implies NOT NULL. MySQL also allows a single AUTO_INCREMENT
    column, which must be a key: here, the table's whole primary key.
    """
    if col.nullable:
        return False
    if dialect is MYSQL:
        pk = [c.lower() for c in table.primary_key or []]
        return not has_auto and pk == [col.column_name.lower()]
    return True


@dataclass
class _PendingTable:
    """A table ``_generate`` writes once every table's column types are settled."""

    table: AgentTable
    ref: tuple[str, str | None]
    schema: str | None
    plans: list[_ColumnPlan] = field(default_factory=list)

    def position(self, column: str) -> int | None:
        lower = column.lower()
        for pos, col in enumerate(self.table.columns):
            if col.column_name.lower() == lower:
                return pos
        return None


def _ref_key(name: str, schema: str | None) -> tuple[str, str]:
    return name.lower(), (schema or "").lower()


def _referenced_parent(
    pending: _PendingTable,
    fk: AgentForeignKey,
    by_ref: dict[tuple[str, str], _PendingTable],
    schemas_of: dict[str, list[str]],
) -> _PendingTable | None:
    """The table of the design ``fk`` references, resolved as ``_fk_sql`` resolves it, or
    None when it is not in the design or the reference is ambiguous."""
    resolved = referenced_table(
        fk.referenced_table, pending.schema, schemas_of, fk.referenced_schema
    )
    return by_ref.get(_ref_key(*resolved)) if resolved is not None else None


def _referenced_columns(
    pending: list[_PendingTable], schemas_of: dict[str, list[str]]
) -> dict[tuple[str, str], set[str]]:
    """Each table's columns that another table's foreign key references (lower case), by
    ``_ref_key``. They are key columns too (#2239): a lengthless UNIQUE parent column
    gets a key-sized type, as the child column that references it does."""
    by_ref = {_ref_key(*p.ref): p for p in pending}
    referenced: dict[tuple[str, str], set[str]] = {}
    for p in pending:
        for fk in p.table.foreign_keys or []:
            parent = _referenced_parent(p, fk, by_ref, schemas_of)
            if parent is not None:
                referenced.setdefault(_ref_key(*parent.ref), set()).update(
                    c.lower() for c in fk.referenced_columns
                )
    return referenced


def _align_foreign_keys(
    pending: list[_PendingTable], schemas_of: dict[str, list[str]], notes: list[dict]
) -> None:
    """Give an Aurora MySQL foreign key column its parent's type where the server refuses
    the pair as resolved (#2239, ``mysql_foreign_keys.refused_pair``): another integer size
    or sign, another DECIMAL precision or scale, a TEXT or BLOB child, or a character
    string next to a binary one. The two sides can resolve apart: a lengthless child next
    to a parent with a length, or a source that allowed the mismatch (a PostgreSQL
    ``bigint`` referencing an ``integer``). A pair the server accepts is left as it is, so
    a string column keeps its own length and a homogeneous source carries over. A parent
    that is TEXT or BLOB itself is left too: it is already flagged, and no child type
    helps. Aurora PostgreSQL accepts every such pair, so its draft keeps the source's
    types. A chain of keys settles whatever the order of the tables; a cycle of
    conflicting keys stops after one pass per table. A column that changes gets one
    ``foreign_key_type`` note saying what MySQL requires."""
    by_ref = {_ref_key(*p.ref): p for p in pending}
    changed: dict[tuple[int, int], tuple[str, str, str, str]] = {}
    for _ in range(len(pending) + 1):
        moved = False
        for i, p in enumerate(pending):
            for fk in p.table.foreign_keys or []:
                parent = _referenced_parent(p, fk, by_ref, schemas_of)
                if parent is None:
                    continue
                for child_col, parent_col in zip(fk.columns, fk.referenced_columns, strict=False):
                    pos, parent_pos = p.position(child_col), parent.position(parent_col)
                    if pos is None or parent_pos is None:
                        continue
                    plan = p.plans[pos]
                    want = parent.plans[parent_pos].resolution.aurora_type
                    why = refused_pair(plan.resolution.aurora_type, want)
                    if why is None or is_lob(want):
                        continue
                    parent_column = parent.table.columns[parent_pos].column_name
                    label = f"{parent.table.table_name}.{parent_column}"
                    changed.setdefault(
                        (i, pos), (plan.resolution.aurora_type, label, fk.constraint_name, why)
                    )
                    plan.resolution = replace(plan.resolution, aurora_type=want)
                    moved = True
        if not moved:
            break
    for (i, pos), (was, parent_label, constraint, why) in sorted(changed.items()):
        p = pending[i]
        now = p.plans[pos].resolution.aurora_type
        if _same_type(was, now):
            continue
        notes.append(
            {
                "table": p.table.table_name,
                "column": p.table.columns[pos].column_name,
                "kind": "foreign_key_type",
                "reason": (
                    f"Typed {now}, the type of {parent_label}, which foreign key "
                    f"{constraint} references. As {was} the key fails with ERROR 3780, "
                    f"because {why}."
                ),
            }
        )


def _mysql_part_bytes(aurora_type: str) -> int:
    """The bytes one key part of ``aurora_type`` takes in an Aurora MySQL key with no prefix
    (4 per character on utf8mb4), as ``mysql_key_plan`` counts them."""
    base, length = _key_part(aurora_type)
    if base in _MYSQL_CHAR_TYPES:
        return 4 * (length if length is not None else (1 if base == "CHAR" else 255))
    if base in _MYSQL_BINARY_TYPES:
        return length if length is not None else (1 if base == "BINARY" else 255)
    return _MYSQL_OTHER_PART_BYTES


def _fit_mysql_keys(pending: _PendingTable) -> None:
    """Shorten the VARCHAR lengths the draft chose only so a column can be keyed
    (``key_length_guess``: a string in a key whose source states no length) until each
    key they share fits 3,072 bytes (#2614). Each such column takes an even share of what
    the key's other parts leave, so a key of four lengthless parts gets VARCHAR(192) each,
    not a 4,080-byte key of VARCHAR(255) that fails with ERROR 1071. A key with a TEXT or BLOB
    part, a source prefix, or no such column is left to ``mysql_key_plan``, which keys a
    prefix of a length the source states and never shortens it. The reason of each
    shortened column says so."""
    table = pending.table
    keys = [list(table.primary_key or [])] + [
        idx.columns
        for idx in carried_indexes(table, MYSQL)
        if not idx.prefix_lengths and index_method(idx) not in _MYSQL_NO_PREFIX_METHODS
    ]
    shortened: dict[int, int] = {}
    for key in keys:
        positions = [pending.position(c) for c in key]
        if not key or any(pos is None for pos in positions):
            continue
        plans = [pending.plans[pos] for pos in positions if pos is not None]
        types = [p.resolution.aurora_type for p in plans]
        if any(_key_part(t)[0] in _MYSQL_TEXT_TYPES | _MYSQL_BLOB_TYPES for t in types):
            continue
        guessed = [
            pos
            for pos, p in zip(positions, plans, strict=True)
            if pos is not None
            and p.resolution.key_length_guess
            and not p.judged
            and _key_part(p.resolution.aurora_type)[0] == "VARCHAR"
        ]
        if not guessed or sum(_mysql_part_bytes(t) for t in types) <= MYSQL_MAX_KEY_BYTES:
            continue
        fixed = sum(
            _mysql_part_bytes(p.resolution.aurora_type)
            for pos, p in zip(positions, plans, strict=True)
            if pos not in guessed
        )
        share = (MYSQL_MAX_KEY_BYTES - fixed) // (4 * len(guessed))
        if share < 1:
            continue
        for pos in guessed:
            current = _key_part(pending.plans[pos].resolution.aurora_type)[1] or 255
            if share < current:
                shortened[pos] = min(share, shortened.get(pos, share))
                plan = pending.plans[pos]
                plan.resolution = replace(plan.resolution, aurora_type=f"VARCHAR({shortened[pos]})")
    for pos, length in shortened.items():
        plan = pending.plans[pos]
        plan.resolution = replace(
            plan.resolution,
            reason=(
                f"{plan.resolution.reason} Sized to VARCHAR({length}) so the key it shares with "
                f"other columns fits the {MYSQL_MAX_KEY_BYTES}-byte Aurora MySQL key limit "
                "(4 bytes per character on utf8mb4); confirm the longest value fits."
            ),
        )


def _same_type(a: str, b: str) -> bool:
    return " ".join(a.upper().split()) == " ".join(b.upper().split())


def _fit_mysql_row(pending: _PendingTable, protected: set[str], notes: list[dict]) -> None:
    """Move the widest VARCHAR and VARBINARY columns that are in no key or index to TEXT
    or BLOB until the row fits Aurora MySQL's limits (``mysql_row_size``, #2239), flagging
    each one; note the table when the row still does not fit."""
    table = pending.table
    columns = [
        (p.resolution.aurora_type, c.nullable)
        for p, c in zip(pending.plans, table.columns, strict=True)
    ]
    has_pk = bool(table.primary_key)
    before = row_size(columns, has_primary_key=has_pk)
    if before.fits:
        return
    movable = [c.column_name.lower() not in protected for c in table.columns]
    moved, after = fit_row(columns, movable=movable, has_primary_key=has_pk)
    limits = _row_limits_passed(before)
    for pos in moved:
        plan = pending.plans[pos]
        was = plan.resolution.aurora_type
        lob = lob_type(was) or was
        earlier = (
            plan.resolution.reason + " "
            if plan.resolution.needs_judgment and plan.resolution.reason and not plan.judged
            else ""
        )
        plan.resolution = TypeResolution(
            aurora_type=lob,
            needs_judgment=True,
            reason=(
                f"{earlier}Moved from {was} to {lob} so the row fits Aurora MySQL. With every "
                f"column as written {limits}, and CREATE TABLE fails with ERROR 1118. "
                f"{lob} holds the same values and keeps them out of the row. Keep it, or "
                f"split the table and keep {was}."
            ),
            note=plan.resolution.note,
        )
        plan.judged = False
    names = ", ".join(table.columns[pos].column_name for pos in sorted(moved))
    if after.fits:
        reason = (
            f"{len(moved)} column(s) of {table.table_name} moved to TEXT or BLOB so the row "
            f"fits Aurora MySQL ({names}). With every column as written {limits}, and "
            "CREATE TABLE fails with ERROR 1118. Each is flagged. Keep them, or split the "
            "table."
        )
    else:
        moved_part = (
            f" after {len(moved)} column(s) moved to TEXT or BLOB ({names})" if moved else ""
        )
        reason = (
            f"The row of {table.table_name} needs {after.row_bytes:,} of the "
            f"{MYSQL_MAX_ROW_BYTES:,} bytes a row may use and {after.record_bytes:,} of the "
            f"8,126 bytes InnoDB keeps in a record{moved_part}, so CREATE TABLE fails with "
            "ERROR 1118. The columns left are in a key, an index or a foreign key, are "
            "fixed-width (numbers, dates, CHAR, BINARY, ENUM, SET), are already TEXT or BLOB, "
            "or would save no bytes as TEXT or BLOB. To create it, split the table or "
            "narrow its columns."
        )
    notes.append({"table": table.table_name, "column": None, "kind": "row_size", "reason": reason})


def _row_limits_passed(size: RowSize) -> str:
    """What the row passes, as a clause: ``the row needs 72,020 of the 65,535 bytes a row
    may use``, and or instead the InnoDB record."""
    parts = []
    if size.row_bytes > MYSQL_MAX_ROW_BYTES:
        parts.append(
            f"the row needs {size.row_bytes:,} of the {MYSQL_MAX_ROW_BYTES:,} bytes a row may "
            "use (4 bytes per character in utf8mb4)"
        )
    if size.record_bytes > MYSQL_MAX_RECORD_BYTES:
        parts.append(
            f"the part of each record InnoDB keeps in the row needs {size.record_bytes:,} of "
            "the 8,126 bytes it allows on a 16 KB page"
        )
    return " and ".join(parts)


def _generate(
    tables: list[AgentTable],
    dialect: Dialect,
    type_overrides: TypeOverrides | None = None,
    source_engine: str = "",
    qualified: bool = False,
) -> DdlResult:
    """``qualified``: create each table in its source schema (#2455, see the module
    docstring); the type overrides are then keyed on ``design_table_name``.

    Every column's type is settled before any table is written: each column resolved on
    its own, then on Aurora MySQL each foreign key column given its parent's type and each
    row fitted to the row limits (#2239)."""
    residuals: list[dict] = []
    notes: list[dict] = []
    column_notes: list[dict] = []
    overrides = type_overrides or {}
    family = classify_type_family(source_engine)
    schemas_of = schemas_by_name(tables) if qualified else {}

    left_out: list[dict] = []
    if dialect is MYSQL:
        # #2614: a direct caller (the draft a model reads) gets the names the design base
        # gives them; on a base already renamed this changes nothing.
        tables, renamed = mysql_fitted_names(tables, qualified)
        notes += [
            {"table": r["table"], "index": r["name"], "kind": "renamed",
             "reason": f"Created as {r['new_name']}: {r['reason']}."}
            for r in renamed
        ]  # fmt: skip
    entries: list[TableDDL | _PendingTable] = []
    for unnamed in tables:
        schema = unnamed.schema_name if qualified else None
        ref = (unnamed.table_name, schema)
        # The design's name in every note and key; the SQL quotes ``ref`` instead.
        source_table = unnamed.model_copy(
            update={"table_name": design_table_name(unnamed, qualified)}
        )
        if has_unprintable(source_table.table_name):
            left_out.append(_unsafe(source_table.table_name, "table", source_table.table_name))
            entries.append(_unsafe_table(source_table, dialect))
            continue
        entries.append(
            _PendingTable(
                _without_unsafe_columns(source_table, left_out, dialect=dialect), ref, schema
            )
        )
    pending = [e for e in entries if isinstance(e, _PendingTable)]
    referenced = _referenced_columns(pending, schemas_of)
    for p in pending:
        table = p.table
        keyed = (
            _constraint_columns(table)
            if family in _NATIVE_KEY_FAMILIES
            else _key_columns(table, dialect)
        ) | referenced.get(_ref_key(*p.ref), set())
        p.plans = [
            _plan_column(
                c,
                dialect,
                overrides.get((table.table_name, c.column_name)),
                family,
                c.column_name.lower() in keyed,
            )
            for c in table.columns
        ]
    if dialect is MYSQL:
        _align_foreign_keys(pending, schemas_of, column_notes)
        for p in pending:
            _fit_mysql_keys(p)
            protected = _key_columns(p.table, dialect) | referenced.get(_ref_key(*p.ref), set())
            _fit_mysql_row(p, protected, column_notes)

    table_ddls: list[TableDDL] = []
    for entry in entries:
        if isinstance(entry, TableDDL):
            table_ddls.append(entry)
            continue
        table, ref, schema = entry.table, entry.ref, entry.schema
        has_auto = any(c.is_auto_increment for c in table.columns)
        columns = [
            _column_ddl(
                table.table_name,
                c,
                residuals,
                dialect,
                plan,
                notes=column_notes,
                source_engine=source_engine,
                identity_ok=_identity_ok(table, c, dialect, has_auto),
            )
            for c, plan in zip(table.columns, entry.plans, strict=True)
        ]
        auto = identity_key(
            dialect, [c.name for c in columns if c.identity], table.primary_key or []
        )
        if auto is not None:
            column_notes.append(
                {
                    "table": table.table_name,
                    "column": auto,
                    "kind": "identity_key",
                    "reason": (
                        f"KEY ({auto}) added: Aurora MySQL takes an AUTO_INCREMENT column only "
                        "as the first column of a key (ERROR 1075), and the source's identity "
                        "column does not lead its primary key. The key holds no rule the "
                        "source does not have."
                    ),
                }
            )
        table_ddls.append(
            TableDDL(
                table_name=table.table_name,
                columns=columns,
                create_sql=_create_table_sql(table, columns, dialect, notes, ref),
                index_sql=_index_sql(table, dialect, notes, columns, ref),
                fk_sql=_fk_sql(table, dialect, left_out, ref, schemas_of),
                schema_name=schema,
                schema_sql=create_schema_sql(dialect, schema) if schema else None,
            )
        )
    left_out += [
        _unsafe(n["table"], "index", n["index"]) for n in notes if n.get("kind") == "unsafe_name"
    ]

    return DdlResult(
        tables=table_ddls,
        full_ddl=assemble_full_ddl(table_ddls),
        residuals=residuals,
        index_notes=notes,
        column_notes=column_notes,
        left_out=left_out,
    )


def _unsafe_table(table: AgentTable, dialect: Dialect) -> TableDDL:
    """A table whose name cannot be quoted: no CREATE TABLE, one comment in place of each
    index the draft would carry (``delta_merge`` zips them by name), no foreign key."""
    name = comment_text(_COMMENT_UNSAFE.sub(" ", table.table_name))
    return TableDDL(
        table_name=table.table_name,
        columns=[],
        create_sql=f"-- Table {name} not created: {UNSAFE_NAME_REASON}.",
        index_sql=[
            _unsafe_index_comment(table.table_name, i.index_name)
            for i in carried_indexes(table, dialect)
        ],
    )


def _duplicate_index(table: str, name: str, kept: str) -> dict:
    """A table's later index of one name (#2402), with the reason the customer reads in the
    design's note and in step 1's DDL file."""
    reason = (
        f"the table already has an index named {kept}, so this one was not created; "
        "create it under another name if the queries need it"
    )
    return {"table": table, "kind": "index", "name": name, "reason": reason,
            "feature": "duplicate_index_name"}  # fmt: skip


def _covers(idx: AgentIndex) -> dict:
    """What a left-out index covered (#2575): its columns as collected (a reader cleans
    them) and whether it is unique, so the designer can re-add that very index."""
    return {"columns": list(idx.columns), "unique": bool(idx.is_unique)}


def quotable_tables(
    tables: list[AgentTable], dialect: Dialect, source_engine: str | None, qualified: bool = False
) -> tuple[list[AgentTable], list[dict]]:
    """``tables`` with every object whose name cannot be quoted into SQL taken out (#2381
    review 2, ``sql_identifiers``), and each one taken out as a ``DdlResult.left_out``
    record: a table, a column (and a primary key that names one), an index whose name or
    columns hold such a character, a foreign key whose name, columns or referenced names do.
    A table's index whose name an earlier index of the table already has is taken out too
    (#2402): one table cannot hold two indexes of one name, and the merge pairs statements
    with names. ``dialect`` decides what one name is: Aurora MySQL compares index names
    without case; Aurora PostgreSQL, where the draft quotes every name, compares them as
    written, so ``Ix_A`` and ``ix_a`` are two indexes there.
    ``AuroraDesignBase`` applies it once, so the draft, the merge, a saved design's check
    and step 1 all read the same quotable tables. With ``qualified`` (#2455) each record
    names the table ``design_table_name`` writes, and a table whose schema name cannot be
    quoted is left out too; so is a foreign key whose bare referenced table two other
    schemas have and its own does not (#2479 review). Every table whose schema and
    name (``table_keys.table_key``, case and quote marks folded) another table has is left
    out, in a design of one schema too (#2478, ``Orders`` and ``orders``); two schemas'
    tables whose names differ only by case are both kept, also in step 1's base, which
    keys tables by their bare names. A design of one schema creates a table the collector
    reports with no schema under its bare name too, so it is keyed without a schema there,
    and ``public.orders`` and a schemaless ``orders`` collide (#2353). Every table of a
    system schema of ``source_engine`` is left out too (``table_keys.is_system_schema``,
    #2478: ``sys`` is one on MySQL, a user schema on PostgreSQL)."""
    out: list[AgentTable] = []
    left_out: list[dict] = []
    designable = [t for t in tables if not is_system_schema(t.schema_name, source_engine)]
    one_schema = not qualified and not spans_schemas(
        (t.schema_name for t in designable), source_engine
    )

    def created_in(t: AgentTable) -> str | None:
        """The schema the key names: none in a design of one schema, which names none."""
        return None if one_schema else t.schema_name

    def key(t: AgentTable) -> str:
        return table_key(t.table_name, created_in(t))

    shared = colliding_keys((t.table_name, created_in(t)) for t in designable)
    kept_tables = [t for t in designable if key(t) not in shared]
    # A key resolves against every user table, the ones left out included (#2525 review): its
    # own schema's table of the name wins even when that table is not designed, so the key
    # never lands on another schema's table of the same name.
    schemas_of = schemas_by_name(designable) if qualified else {}
    kept_pairs = {(t.schema_name, t.table_name.lower()) for t in kept_tables}
    design_schemas = sorted({t.schema_name for t in designable if t.schema_name})
    for source in tables:
        label = design_table_name(source, qualified)
        if is_system_schema(source.schema_name, source_engine):
            left_out.append(_system_table(source))
            continue
        if key(source) in shared:
            left_out.append(_colliding_table(label, qualified))
            continue
        if has_unprintable(label):
            left_out.append(_unsafe(label, "table", label))
            continue
        table = _without_unsafe_columns(source, left_out, label, dialect)
        if source.columns and not table.columns:
            # Every column left out: no CREATE TABLE has anything to declare.
            left_out.append(
                {**_unsafe(label, "table", label),
                 "reason": "no column of it has a name SQL may quote: " + UNSAFE_NAME_REASON}
            )  # fmt: skip
            continue
        indexes = []
        kept: dict[str, str] = {}  # one name (folded on Aurora MySQL) -> the index kept
        for idx in table.indexes or []:
            names = [idx.index_name, *idx.columns, *(idx.included_columns or [])]
            name = idx.index_name.lower() if dialect is MYSQL else idx.index_name
            if any(has_unprintable(n) for n in names):
                left_out.append({**_unsafe(label, "index", idx.index_name), **_covers(idx)})
            elif name in kept:
                left_out.append({**_duplicate_index(label, idx.index_name, kept[name]),
                                 **_covers(idx)})  # fmt: skip
            else:
                kept[name] = idx.index_name
                indexes.append(idx)
        fks = []
        for fk in table.foreign_keys or []:
            fk = with_design_schema(fk, source.schema_name, design_schemas, source_engine)
            names = [fk.constraint_name, *fk.columns, fk.referenced_table, *fk.referenced_columns,
                     *([fk.referenced_schema] if fk.referenced_schema else [])]  # fmt: skip
            if any(has_unprintable(n) for n in names):
                left_out.append(_unsafe(label, "foreign key", fk.constraint_name))
            elif not qualified and other_schema(fk, source):
                # A one-schema design holds no table of another schema (#2531): the key
                # would point at a table of this schema that happens to share the name.
                left_out.append(_other_schema_reference(label, fk, str(source.schema_name)))
            elif (
                qualified
                and (
                    resolved := referenced_table(
                        fk.referenced_table, source.schema_name, schemas_of, fk.referenced_schema
                    )
                )
                is None
            ):
                found = schemas_of.get(fk.referenced_table.lower(), [])
                left_out.append(_ambiguous_reference(label, fk, found))
            elif qualified and resolved and (resolved[1], resolved[0].lower()) not in kept_pairs:
                left_out.append(_unresolved_reference(label, fk, str(resolved[1])))
            else:
                fks.append(fk)
        if len(indexes) != len(table.indexes or []) or fks != (table.foreign_keys or []):
            table = table.model_copy(
                update={"indexes": indexes if table.indexes is not None else None,
                        "foreign_keys": fks or None}
            )  # fmt: skip
        out.append(table)
    return out, left_out


#: PostgreSQL keeps the first 63 bytes of a name (NAMEDATALEN - 1) and drops the rest.
PG_MAX_NAME_BYTES = 63


def pg_name(name: str) -> str:
    """``name`` as PostgreSQL stores it: cut to 63 bytes, never inside a character."""
    return name.encode()[:PG_MAX_NAME_BYTES].decode(errors="ignore")


def _pg_index_name(table: str, columns: list[str], suffix: str) -> str:
    """``<table>_<columns>_<suffix>``, PostgreSQL's own pattern for an unnamed index: the
    longer of the table and column parts is cut a character at a time until it fits."""
    head, tail = table, "_".join(columns)
    tail_part = f"_{tail}" if tail else ""
    while len(f"{head}{tail_part}_{suffix}".encode()) > PG_MAX_NAME_BYTES:
        if len(head.encode()) >= len(tail.encode()):
            head = head[:-1]
        else:
            tail = tail[:-1]
            tail_part = f"_{tail}" if tail else ""
    return f"{head}{tail_part}_{suffix}"


def pg_relation_name(name1: str, name2: str | None, label: str) -> str:
    """The name PostgreSQL's ``makeObjectName`` builds: ``<name1>[_<name2>]_<label>``,
    the longer part cut a byte at a time (``name2`` on a tie) until the name fits 63
    bytes, then each part cut back to a character boundary."""
    one = name1.encode()
    two = name2.encode() if name2 is not None else b""
    avail = PG_MAX_NAME_BYTES - len(label.encode()) - 1 - (1 if name2 is not None else 0)
    n1, n2 = len(one), len(two)
    while n1 + n2 > avail:
        if n1 > n2:
            n1 -= 1
        else:
            n2 -= 1
    head = one[:n1].decode(errors="ignore")
    if name2 is None:
        return f"{head}_{label}"
    return f"{head}_{two[:n2].decode(errors='ignore')}_{label}"


@dataclass(frozen=True)
class ImplicitName:
    """A relation PostgreSQL names itself when the draft's CREATE TABLE runs (#2547): the
    index of the table's PRIMARY KEY, or the sequence of an identity column."""

    schema: str | None
    name: str
    table: str  # the design's name for the table (``design_table_name``)
    kind: str  # "primary key index" or "identity sequence"
    column: str | None = None


def _may_be_identity(col: AgentColumn, source_engine: str) -> bool:
    """Whether the Aurora PostgreSQL draft can declare ``col`` an identity column: an
    auto-increment column, or a NOT NULL one whose default draws from a sequence (#156).
    The second kind becomes one only on an integer type, which a type override can change,
    so its sequence name is reserved either way."""
    return bool(col.is_auto_increment) or (
        not col.nullable and draws_from_sequence(col.default_value, source_engine)
    )


def pg_implicit_names(
    tables: list[AgentTable], qualified: bool = False, source_engine: str = ""
) -> list[ImplicitName]:
    """The names PostgreSQL gives the relations the draft's CREATE TABLEs create without
    naming them, in the order it creates them (#2547): for each table, each identity
    column's ``<table>_<column>_seq`` and then its primary key's ``<table>_pkey``, the
    choice ``ChooseRelationName`` makes (``pg_relation_name``, then ``seq1``, ``pkey1``...
    while the name is taken). Taken means a table of the schema has it, or a name chosen
    earlier: the script creates every table before any index, so no index is there yet.
    Every table name counts, also one the script creates later, which PostgreSQL would
    refuse anyway. The draft writes no UNIQUE constraint or SERIAL type, the other ways a
    CREATE TABLE names a relation; a model's SERIAL override is checked by the merge."""

    def schema(t: AgentTable) -> str | None:
        return t.schema_name if qualified else None

    taken = {(schema(t), pg_name(t.table_name)) for t in tables}
    out: list[ImplicitName] = []

    def choose(t: AgentTable, column: str | None, label: str, kind: str) -> None:
        table, n = pg_name(t.table_name), 0
        part = pg_name(column) if column is not None else None
        name = pg_relation_name(table, part, label)
        while (schema(t), name) in taken:
            n += 1
            name = pg_relation_name(table, part, f"{label}{n}")
        taken.add((schema(t), name))
        out.append(ImplicitName(schema(t), name, design_table_name(t, qualified), kind, column))

    for t in tables:
        for col in t.columns:
            if _may_be_identity(col, source_engine):
                choose(t, col.column_name, "seq", "identity sequence")
        if t.primary_key:
            choose(t, None, "pkey", "primary key index")
    return out


def implicit_name_holder(implicit: ImplicitName) -> str:
    """Who holds ``implicit``'s name, as a merge error names it."""
    if implicit.kind == "identity sequence":
        return f"the identity sequence of column '{implicit.table}.{implicit.column}'"
    return f"the primary key index of table '{implicit.table}'"


_UNIQUE_INDEX_NAMES = "PostgreSQL index names are unique within a schema"


def _held_by_index(holder: str, name: str) -> str:
    return f"{holder} already has an index named {name} in this schema, and {_UNIQUE_INDEX_NAMES}"


def _held_by_table(name: str) -> str:
    return f"the schema already has a table named {name}, and {_UNIQUE_INDEX_NAMES}"


def _held_implicitly(implicit: ImplicitName) -> str:
    what = (
        f"identity sequence of {implicit.table}.{implicit.column}"
        if implicit.kind == "identity sequence"
        else f"primary key index of {implicit.table}"
    )
    return (
        f"PostgreSQL names the {what} {implicit.name}, and an index cannot take the name of "
        "another index or sequence of the schema"
    )


def _renamed_index(label: str, idx: AgentIndex, new: str, held: str) -> dict:
    """An index the design creates under another name (#2410), with the reason the
    customer reads in the design's note: ``held`` says what already has the name. An
    expression index is one only step 1 creates (#2547), so its note says so."""
    reason = f"{held}; use the new name wherever a script names this index"
    record = {"table": label, "kind": "index", "name": idx.index_name, "new_name": new,
              "reason": reason, "feature": "index_renamed"}  # fmt: skip
    if idx.has_expressions:
        record["created_by"] = "step 1"
    return record


#: The most characters Aurora MySQL takes in an index or constraint name (ERROR 1059).
MYSQL_MAX_NAME_CHARS = 64
_MYSQL_NAME_HASH_CHARS = 8


def mysql_name(name: str) -> str:
    """``name`` as Aurora MySQL can take it (#2614): unchanged within 64 characters, else
    its first 55 characters, ``_`` and 8 hex digits of its SHA-256, so two long names never
    meet and the same name gets the same new one in every run."""
    if len(name) <= MYSQL_MAX_NAME_CHARS:
        return name
    digest = hashlib.sha256(name.encode()).hexdigest()[:_MYSQL_NAME_HASH_CHARS]
    return f"{name[: MYSQL_MAX_NAME_CHARS - _MYSQL_NAME_HASH_CHARS - 1]}_{digest}"


_MYSQL_LONG_NAME = (
    "Aurora MySQL takes at most 64 characters in an index or constraint name (ERROR 1059); "
    "use the new name wherever a script names this {kind}"
)


def mysql_fitted_names(
    tables: list[AgentTable], qualified: bool = False
) -> tuple[list[AgentTable], list[dict]]:
    """``tables`` with every index and foreign key name over 64 characters renamed for
    Aurora MySQL (``mysql_name``, #2614), each one recorded for an app-layer note
    (``index_renamed``, ``foreign_key_renamed``)."""
    out: list[AgentTable] = []
    renamed: list[dict] = []
    for t in tables:
        label = design_table_name(t, qualified)
        update: dict = {}
        if any(mysql_name(i.index_name) != i.index_name for i in t.indexes or []):
            indexes = []
            for idx in t.indexes or []:
                new = mysql_name(idx.index_name)
                if new != idx.index_name:
                    renamed.append(
                        _renamed_index(label, idx, new, _MYSQL_LONG_NAME.format(kind="index"))
                    )
                    idx = idx.model_copy(update={"index_name": new})
                indexes.append(idx)
            update["indexes"] = indexes
        if any(mysql_name(f.constraint_name) != f.constraint_name for f in t.foreign_keys or []):
            fks = []
            for fk in t.foreign_keys or []:
                new = mysql_name(fk.constraint_name)
                if new != fk.constraint_name:
                    renamed.append(
                        {"table": label, "kind": "foreign key", "name": fk.constraint_name,
                         "new_name": new, "feature": "foreign_key_renamed",
                         "reason": _MYSQL_LONG_NAME.format(kind="foreign key")}
                    )  # fmt: skip
                    fk = fk.model_copy(update={"constraint_name": new})
                fks.append(fk)
            update["foreign_keys"] = fks
        out.append(t.model_copy(update=update) if update else t)
    return out, renamed


def unique_index_names(
    tables: list[AgentTable],
    dialect: Dialect,
    qualified: bool = False,
    source_engine: str = "",
    design_names: Mapping[tuple[str, str], str] | None = None,
) -> tuple[list[AgentTable], list[dict]]:
    """``tables`` with every index Aurora PostgreSQL creates named once in its schema (#2410).

    PostgreSQL keeps indexes in the schema's namespace, next to its tables, and compares
    names by their first 63 bytes, so a second index of a name (on any table of the schema)
    or an index named like a table fails with ``relation already exists``. MySQL scopes
    index names per table, so a MySQL source repeats them. The first owner keeps the name:
    tables first, then the names PostgreSQL gives each table's primary key index and
    identity sequences (``pg_implicit_names``, #2547), as the script creates them, then
    indexes in table order; each later index is renamed to ``<table>_<columns>_idx``
    (``_idx1``, ``_idx2`` when that is taken) and recorded for an app-layer note. Every
    name a collected index keeps is reserved before any new name is chosen, so only an
    index that clashes is renamed. On a PostgreSQL source (``source_engine``) the
    expression indexes step 1 recreates under their source names (``dms_step``) take part
    as the table's last indexes, as step 1 adds them; the draft itself creates none. A
    design of several schemas (``qualified``) checks each schema on its own; any other
    creates every table in one schema. Run after ``quotable_tables`` so a name repeated on
    one table is already left out. Aurora MySQL returns ``tables`` unchanged.

    ``design_names`` (step 1, #2545): (table id, collected index name) -> the name the
    saved design stores for that index. Step 1 builds from every collector table, the
    design from the engine's tables only, so on its own each could name one index
    differently. Each such index takes the design's name before any other index keeps or
    gets one, and another table's index that clashes with it is renamed instead. When a
    table or another design name of the step already has it, the index is renamed too,
    and its record's ``design_name`` says what the design calls it.

    On Aurora MySQL, which scopes index names per table, only the names over 64 characters
    are renamed (``mysql_fitted_names``, #2614)."""
    if dialect is MYSQL:
        return mysql_fitted_names(tables, qualified)
    if dialect is not POSTGRES:
        return tables, []

    def schema(t: AgentTable) -> str | None:
        return t.schema_name if qualified else None

    recreated = classify_source_family(source_engine) == "postgresql"
    stored_names = dict(design_names or {})
    # (schema, name as stored) -> what holds it, as the note says it.
    holders: dict[tuple[str | None, str], str] = {}
    for t in tables:
        holders.setdefault((schema(t), pg_name(t.table_name)), _held_by_table(t.table_name))
    for implicit in pg_implicit_names(tables, qualified, source_engine):
        holders.setdefault((implicit.schema, implicit.name), _held_implicitly(implicit))
    clashing: dict[int, str] = {}  # id of each index to rename -> what holds its name
    # The design's indexes first, under the design's names (#2545), then every other index.
    for first in (True, False):
        for t in tables:
            named = [*carried_indexes(t, dialect), *(expression_indexes(t) if recreated else [])]
            for idx in named:
                if ((t.table_id, idx.index_name) in stored_names) is not first:
                    continue
                name = stored_names[(t.table_id, idx.index_name)] if first else idx.index_name
                key = (schema(t), pg_name(name))
                if key in holders:
                    clashing[id(idx)] = holders[key]
                else:
                    holders[key] = _held_by_index(design_table_name(t, qualified), name)
    out: list[AgentTable] = []
    renamed: list[dict] = []
    for t in tables:
        label = design_table_name(t, qualified)
        moved = [
            i for i in t.indexes or []
            if id(i) in clashing or stored_names.get((t.table_id, i.index_name), i.index_name) != i.index_name
        ]  # fmt: skip
        if not moved:
            out.append(t)
            continue
        indexes: list[AgentIndex] = []
        for idx in t.indexes or []:
            design_name = stored_names.get((t.table_id, idx.index_name))
            if id(idx) in clashing:
                new, n = _pg_index_name(t.table_name, idx.columns, "idx"), 0
                while (schema(t), new) in holders:
                    n += 1
                    new = _pg_index_name(t.table_name, idx.columns, f"idx{n}")
                holders[(schema(t), new)] = _held_by_index(label, new)
                record = _renamed_index(label, idx, new, clashing[id(idx)])
                renamed.append(
                    record if design_name is None else {**record, "design_name": design_name}
                )
                idx = idx.model_copy(update={"index_name": new})
            elif design_name is not None and design_name != idx.index_name:
                held = holders.get((schema(t), pg_name(idx.index_name)))
                renamed.append(_design_renamed(label, idx, design_name, held))
                idx = idx.model_copy(update={"index_name": design_name})
            indexes.append(idx)
        out.append(t.model_copy(update={"indexes": indexes}))
    return out, renamed


def _design_renamed(label: str, idx: AgentIndex, new: str, held: str | None) -> dict:
    """An index step 1 creates under the name the saved design stores for it (#2545): the
    reason says what holds the collected name when something of the step does, else that
    the design chose the name."""
    if held is not None:
        return _renamed_index(label, idx, new, held)
    return _renamed_index(label, idx, new, "the saved schema design creates it under this name")


#: Why an Aurora MySQL draft leaves out a column whose name ends in a space (#2614).
TRAILING_SPACE_REASON = (
    "its name ends in a space, which Aurora MySQL refuses in a column name (ERROR 1166); "
    "rename the column on the target and load it under the new name"
)


def _refused_column_name(name: str, dialect: Dialect | None) -> str | None:
    """Why a column of this name is left out, or None when the draft can create it."""
    if has_unprintable(name):
        return UNSAFE_NAME_REASON
    if dialect is MYSQL and name != name.rstrip(" "):
        return TRAILING_SPACE_REASON
    return None


def _without_unsafe_columns(
    table: AgentTable,
    left_out: list[dict],
    label: str | None = None,
    dialect: Dialect | None = None,
) -> AgentTable:
    """``table`` without the columns whose name cannot be quoted, or on Aurora MySQL
    (``dialect``) ends in a space (#2614), each left out (under ``label``, the design's
    name for it, default its name); its primary key too when it names one of them. Its
    indexes and foreign keys are kept: the one that names such a column is left out where
    it is rendered."""
    why = {c.column_name: _refused_column_name(c.column_name, dialect) for c in table.columns}
    unsafe = [c for c in table.columns if why[c.column_name]]
    if not unsafe:
        return table
    label = label or table.table_name
    left_out += [
        {**_unsafe(label, "column", c.column_name), "reason": why[c.column_name]} for c in unsafe
    ]
    names = {c.column_name for c in unsafe}
    update: dict = {"columns": [c for c in table.columns if c.column_name not in names]}
    if any(c in names for c in table.primary_key or []):
        left_out.append(_unsafe(label, "primary key", "PRIMARY KEY"))
        update["primary_key"] = []
    return table.model_copy(update=update)


def assemble_full_ddl(table_ddls: list[TableDDL]) -> str:
    """Each schema's CREATE SCHEMA (a design of several schemas, #2455), then all CREATE
    TABLEs, then all indexes, then all FKs (so ordering never breaks a reference)."""
    parts: list[str] = list(dict.fromkeys(t.schema_sql for t in table_ddls if t.schema_sql))
    parts += [t.create_sql for t in table_ddls]
    for t in table_ddls:
        parts.extend(t.index_sql)
    for t in table_ddls:
        parts.extend(t.fk_sql)
    return "\n\n".join(parts)


def generate_pg_ddl(
    tables: list[AgentTable],
    type_overrides: TypeOverrides | None = None,
    source_engine: str = "",
    qualified: bool = False,
) -> DdlResult:
    """Translate normalized source tables into Aurora PostgreSQL DDL.

    ``type_overrides`` maps ``(table_name, column_name)`` to a model-decided
    type (#273); those columns are emitted with it and are not residuals.
    ``source_engine`` is the collector's source engine: for a PostgreSQL or
    MySQL source each column's native ``data_type`` is mapped first (#274,
    ``source_types``), and the normalized type is the fallback. ``qualified`` creates
    each table in its source schema (#2455).
    """
    return _generate(tables, POSTGRES, type_overrides, source_engine, qualified)


def generate_mysql_ddl(
    tables: list[AgentTable],
    type_overrides: TypeOverrides | None = None,
    source_engine: str = "",
    qualified: bool = False,
) -> DdlResult:
    """Translate normalized source tables into Aurora MySQL DDL (see ``generate_pg_ddl``):
    with ``qualified``, the schema of each table is its database."""
    return _generate(tables, MYSQL, type_overrides, source_engine, qualified)
