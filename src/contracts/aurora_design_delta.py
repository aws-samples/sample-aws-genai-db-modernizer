# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Aurora schema-design delta contract (issue #273).

An Aurora PostgreSQL / MySQL design is a 1:1 carry-over of the deterministic
draft (``src/tools/schema/aurora_common/draft_builder.py``) plus a few
Aurora-level decisions. The model writes only those decisions, as a delta
against the draft, so its output size does not depend on the schema size.
``merge_design_delta`` (``src/tools/schema/aurora_common/delta_merge.py``)
rebuilds the draft, applies the delta, regenerates the DDL and returns the
full ``Aurora*ModelOutputContract``.

Everything the delta contributes to DDL is LLM output derived from untrusted
collector text, so it is never pasted into DDL as written: column types must
match a strict type grammar (:func:`validate_aurora_type`), and indexes are
structured (name, columns, flags) and rendered by the DDL generator with
quoted identifiers. A legacy ``CREATE INDEX`` string is accepted only when it
parses completely under a strict grammar, and is then re-rendered the same way.
A saved design's column types run the same type grammar on every read
(:func:`check_design_column_types`, #2155), and its DDL, index and foreign-key strings
are rebuilt from checked parts (``src/tools/schema/aurora_common/saved_design.py``,
#2199), so an edited file is refused too.

Shared by both Aurora engines: the merged output is validated against the
engine's own contract afterwards.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .aurora_postgresql_model_output import AppLayerNote, Optimization
from .schema_design_output import TradeOff, null_lists_as_empty

DELTA_VERSION = "1.0"

# ---------------------------------------------------------------------------
# Strict grammars for anything that reaches DDL
# ---------------------------------------------------------------------------

MAX_TYPE_LENGTH = 64
MAX_ENUM_VALUES = 100
MAX_ENUM_VALUE_LENGTH = 64
MAX_ENUM_LENGTH = 2000

# Base type names each engine accepts (lower case, single spaces). A type is
# a base name, an optional (n) / (p, s), an optional engine-specific suffix and,
# on PostgreSQL only, [] array suffixes. Anything else, including a function
# call such as pg_sleep(10), is rejected.
_PG_BASES = (
    frozenset("""smallint integer int int2 int4 int8 bigint decimal numeric real float float4 float8
    smallserial serial serial2 serial4 serial8 bigserial money char character varchar text citext
    bytea timestamp timestamptz date time timetz interval boolean bool uuid json jsonb xml
    inet cidr macaddr macaddr8 tsvector tsquery point line lseg box path polygon circle bit
    varbit int4range int8range numrange tsrange tstzrange daterange oid hstore geometry
    geography vector halfvec sparsevec""".split())
    | {"double precision", "character varying", "bit varying"}
)
_MYSQL_BASES = (
    frozenset(
        """tinyint smallint mediumint int integer bigint decimal dec numeric fixed float double
    real bit bool boolean date datetime timestamp time year char varchar binary varbinary
    tinyblob blob mediumblob longblob tinytext text mediumtext longtext json geometry point
    linestring polygon multipoint multilinestring multipolygon geometrycollection nchar
    nvarchar""".split()
    )
    | {"double precision", "national char", "national varchar"}
)
_PG_SUFFIXES = frozenset({"", "with time zone", "without time zone"})
# The fields an Aurora PostgreSQL INTERVAL may name (INTERVAL DAY TO SECOND(6), #2606),
# only after INTERVAL.
_PG_INTERVAL_FIELDS = frozenset(
    {
        "year", "month", "day", "hour", "minute", "second", "year to month", "day to hour",
        "day to minute", "day to second", "hour to minute", "hour to second",
        "minute to second",
    }
)  # fmt: skip
_MYSQL_SUFFIXES = frozenset({"", "unsigned", "signed", "zerofill", "unsigned zerofill"})
ENGINE_TYPE_RULES = {
    "aurora_postgresql": (_PG_BASES, _PG_SUFFIXES, True),
    "aurora_mysql": (_MYSQL_BASES, _MYSQL_SUFFIXES, False),
}

_TYPE_SHAPE = re.compile(
    r"(?P<pre>[A-Za-z][A-Za-z0-9_]*(?: [A-Za-z][A-Za-z0-9_]*)*)"
    r"(?P<params>\(\s*\d+\s*(?:,\s*\d+\s*)?\))?"
    r"(?P<post>(?: [A-Za-z][A-Za-z0-9_]*)*)"
    r"(?P<arrays>(?:\[\])*)"
)
# MySQL ENUM('a','b') / SET('a','b'): single-quoted literals, '' escapes only.
_LITERAL = r"'(?:[^'\\\n\r]|'')*'"
_ENUM_GRAMMAR = re.compile(
    rf"(?:ENUM|SET)\s*\(\s*{_LITERAL}(?:\s*,\s*{_LITERAL})*\s*\)", re.IGNORECASE
)

IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,62}")
# A PostgreSQL user-defined type the step 1 DDL creates itself (#1834): "schema"."name",
# both plain identifiers, double-quoted. Only an explicit Aurora PostgreSQL check accepts
# it, so a model's delta (checked for either engine) can never name one.
_PG_QUALIFIED_TYPE = re.compile(rf'"{IDENTIFIER.pattern}"\."{IDENTIFIER.pattern}"')


def is_pg_qualified_type(aurora_type: str) -> bool:
    return bool(_PG_QUALIFIED_TYPE.fullmatch(aurora_type))


# Aurora MySQL's DECIMAL/NUMERIC hard limits (#156): CREATE TABLE rejects
# anything wider, or with scale greater than precision, so a model-supplied
# type must fit too, not just parse. Public (not module-private) because
# type_map.py's deterministic resolver (src/tools/schema/aurora_common/
# type_map.py) imports these, so both layers enforce the same numbers with
# the same message rather than drifting copies.
MYSQL_DECIMAL_PRECISION_MAX = 65
MYSQL_DECIMAL_SCALE_MAX = 30
_MYSQL_DECIMAL_BASES = frozenset({"decimal", "dec", "numeric", "fixed"})


def is_enum_type(aurora_type: str) -> bool:
    return bool(_ENUM_GRAMMAR.fullmatch(aurora_type))


def _mysql_decimal_limit_reason(precision: int, scale: int) -> str:
    """Why ``DECIMAL(precision,scale)`` is unusable on Aurora MySQL, with no
    type prefix: callers that already name the type in their own message
    (e.g. ``validate_aurora_type``'s ``aurora_type 'DECIMAL(66,0)' ...``) add
    this directly after it, so it must not restate the type itself.

    Scale above precision is its own, more specific reason (DDL the target
    would reject regardless of the digit caps); otherwise it is one or both
    of those caps.
    """
    if scale > precision:
        return "scale cannot exceed precision"
    return (
        f"exceeds Aurora MySQL's limits (precision <= {MYSQL_DECIMAL_PRECISION_MAX}, "
        f"scale <= {MYSQL_DECIMAL_SCALE_MAX})"
    )


def mysql_decimal_limit_message(precision: int, scale: int) -> str:
    """Why ``DECIMAL(precision,scale)`` is unusable on Aurora MySQL, as a
    standalone message that names the type itself (for a caller with no
    other message of its own to name it, e.g. a ``TypeResolution.reason``).
    """
    return f"DECIMAL({precision},{scale}) {_mysql_decimal_limit_reason(precision, scale)}"


def _mysql_decimal_limit_error(base_words: list[str], params: str | None) -> str | None:
    """Why a MySQL DECIMAL/NUMERIC(p,s) is out of range, or ``None`` if it fits.

    PostgreSQL NUMERIC has no equivalent cap, so this only applies when
    checking against the Aurora MySQL grammar specifically. Returns the
    type-prefix-free reason: ``validate_aurora_type``'s own message already
    names the type once.
    """
    if not params or " ".join(base_words) not in _MYSQL_DECIMAL_BASES:
        return None
    digits = [int(n) for n in re.findall(r"\d+", params)]
    precision = digits[0]
    scale = digits[1] if len(digits) > 1 else 0
    if (
        scale > precision
        or precision > MYSQL_DECIMAL_PRECISION_MAX
        or scale > MYSQL_DECIMAL_SCALE_MAX
    ):
        return _mysql_decimal_limit_reason(precision, scale)
    return None


def _check_enum(value: str) -> str:
    literals = re.findall(_LITERAL, value)
    if len(value) > MAX_ENUM_LENGTH:
        raise ValueError(f"ENUM/SET type longer than {MAX_ENUM_LENGTH} characters")
    if len(literals) > MAX_ENUM_VALUES:
        raise ValueError(f"ENUM/SET has more than {MAX_ENUM_VALUES} values")
    if any(len(lit) - 2 > MAX_ENUM_VALUE_LENGTH for lit in literals):
        raise ValueError(f"ENUM/SET value longer than {MAX_ENUM_VALUE_LENGTH} characters")
    return value


def _type_error(engine: str | None, normalized: str) -> str | None:
    """Why ``normalized`` is not a valid type for ``engine`` (None = either engine)."""
    shape = _TYPE_SHAPE.fullmatch(normalized)
    if shape is None:
        return "is not a plain SQL type"
    words = shape.group("pre").lower().split()
    post = shape.group("post").lower().split()
    engines = [engine] if engine else list(ENGINE_TYPE_RULES)
    reasons = []
    for name in engines:
        bases, suffixes, arrays_ok = ENGINE_TYPE_RULES[name]
        base_len = next((n for n in (3, 2, 1) if " ".join(words[:n]) in bases), 0)
        if not base_len:
            reasons.append(f"'{' '.join(words)}' is not an {name} type")
            continue
        suffix = " ".join([*words[base_len:], *post])
        interval_fields = (
            name == "aurora_postgresql" and words[:base_len] == ["interval"] and not post
        )
        if interval_fields and suffix in _PG_INTERVAL_FIELDS:
            # PostgreSQL takes one precision, on SECOND only: INTERVAL DAY(2), INTERVAL
            # YEAR TO MONTH(3) and INTERVAL DAY TO SECOND(6,2) fail CREATE TABLE.
            params = shape.group("params")
            if params and (not suffix.endswith("second") or "," in params):
                reasons.append(f"'{suffix}' takes one precision, on SECOND only")
                continue
        elif suffix not in suffixes:
            reasons.append(f"'{suffix}' is not a valid {name} type modifier")
            continue
        if shape.group("arrays") and not arrays_ok:
            reasons.append(f"array types are not {name} types")
            continue
        if name == "aurora_mysql":
            limit_error = _mysql_decimal_limit_error(words[:base_len], shape.group("params"))
            if limit_error:
                reasons.append(limit_error)
                continue
        return None
    return "; ".join(reasons)


def validate_aurora_type(value: str, engine: str | None = None) -> str:
    """Return ``value`` normalized (trimmed, single spaces) or raise ``ValueError``.

    A type is an allowlisted base type name for the engine (``BIGINT``,
    ``VARCHAR``, ``DOUBLE PRECISION``, ...), an optional ``(n)`` / ``(p, s)``,
    an engine-specific suffix (``WITH TIME ZONE`` on PostgreSQL, ``UNSIGNED``
    on MySQL; an interval's fields, ``INTERVAL DAY TO SECOND(6)``, on PostgreSQL) and, on PostgreSQL, ``[]`` arrays; or, on MySQL, ``ENUM`` /
    ``SET`` with quoted literals (capped in count and length); or, checked for Aurora
    PostgreSQL only, a double-quoted ``"schema"."type"`` of two plain identifiers (an
    enum step 1 creates, #1834). ``engine=None``
    accepts a type valid for either engine; the merge re-checks per engine.
    Rejects anything else, including ``BIGINT); DROP TABLE users; --``,
    ``INT, `evil` TEXT``, ``INT NOT NULL`` and ``pg_sleep(10)``.
    """
    if not isinstance(value, str):
        raise ValueError("aurora_type must be a string")
    stripped = value.strip()
    if is_enum_type(stripped):
        if engine not in (None, "aurora_mysql"):
            raise ValueError(
                f"aurora_type {value!r}: ENUM/SET literal types are Aurora MySQL only; on "
                "Aurora PostgreSQL use TEXT (or a lookup table)"
            )
        return _check_enum(stripped)
    if is_pg_qualified_type(stripped):
        if engine != "aurora_postgresql":
            raise ValueError(
                f"aurora_type {value!r}: a schema-qualified type is checked for Aurora "
                "PostgreSQL only"
            )
        return stripped
    normalized = " ".join(value.split())
    if not normalized:
        raise ValueError("aurora_type must not be blank")
    if len(normalized) > MAX_TYPE_LENGTH:
        raise ValueError(f"aurora_type longer than {MAX_TYPE_LENGTH} characters")
    error = _type_error(engine, normalized)
    if error:
        raise ValueError(
            f"aurora_type {value!r} {error} (give only the type, e.g. BIGINT, "
            "VARCHAR(255), NUMERIC(10,2))"
        )
    return normalized


class SavedDesignError(ValueError):
    """A saved Aurora design holds a string a read refuses (#2155, #2199).

    ``where`` is the string's position (``generated_ddl``, ``table_definitions[i].indexes[j]``),
    never a table or column name; ``kind`` says what it should have been (``column type``,
    ``DDL script``, ``index definition``, ``foreign key definition``). ``value`` is the
    refused value as stored, or ``None`` when no part of it may be shown.
    """

    kind = "column type"

    def __init__(self, where: str, value: object, reason: str, *, kind: str | None = None) -> None:
        self.where = where
        self.value = value
        if kind is not None:
            self.kind = kind
        super().__init__(f"{where}: {reason}")


class SavedDesignTypeError(SavedDesignError):
    """A saved Aurora design holds a column type the allowlist refuses (#2155).

    ``where`` is the column's position (``table_definitions[i].columns[j].aurora_type``),
    never its table or column name, and ``value`` the refused value as stored.
    """


def check_design_column_types(payload: Mapping[str, Any], engine: str) -> Mapping[str, Any]:
    """``payload`` (a saved ``engine`` design) with every column type checked (#2155).

    Each ``table_definitions[].columns[].aurora_type`` runs ``validate_aurora_type`` for
    ``engine``, the same allowlist generation runs, so a type edited into a saved file
    never reaches DDL. Raises :class:`SavedDesignTypeError` on the first one it refuses.
    Returns ``payload`` itself when every type is already normalized, else a copy with
    the normalized types (a legal type in odd spacing reads as generation writes it).
    """
    tables = payload.get("table_definitions")
    if not isinstance(tables, list):
        return payload
    out_tables: list[Any] = []
    changed = False
    for i, table in enumerate(tables):
        columns = table.get("columns") if isinstance(table, Mapping) else None
        if not isinstance(columns, list):
            out_tables.append(table)
            continue
        out_columns: list[Any] = []
        for j, column in enumerate(columns):
            if not isinstance(column, Mapping) or "aurora_type" not in column:
                out_columns.append(column)
                continue
            value = column["aurora_type"]
            where = f"table_definitions[{i}].columns[{j}].aurora_type"
            try:
                normalized = validate_aurora_type(value, engine)
            except ValueError as exc:
                raise SavedDesignTypeError(where, value, str(exc)) from None
            if normalized != value:
                changed = True
                column = {**column, "aurora_type": normalized}
            out_columns.append(column)
        out_tables.append({**table, "columns": out_columns})
    if not changed:
        return payload
    return {**payload, "table_definitions": out_tables}


def _identifier(value: str, what: str) -> str:
    value = value.strip()
    if not IDENTIFIER.fullmatch(value):
        raise ValueError(
            f"{what} {value!r} must be a plain identifier (letters, digits, _ or $, "
            "at most 63 characters, not starting with a digit)"
        )
    return value


# ---------------------------------------------------------------------------
# Delta entries
# ---------------------------------------------------------------------------


class ColumnTypeChange(BaseModel):
    """Set one column's Aurora type (resolve a residual, or change a draft type)."""

    column: str = Field(..., description="Column name, exactly as in the design view")
    aurora_type: str = Field(..., description="Target Aurora type, e.g. BIGINT or VARCHAR(255)")
    reason: str = Field(default="", description="Why this type")

    model_config = ConfigDict(extra="forbid")

    @field_validator("aurora_type")
    @classmethod
    def _type(cls, v: str) -> str:
        return validate_aurora_type(v)


class IndexSpec(BaseModel):
    """A secondary index, rendered by the DDL generator with quoted identifiers."""

    index_name: str = Field(..., description="Index name (plain identifier)")
    columns: list[str] = Field(..., min_length=1, description="Indexed columns of this table")
    unique: bool = Field(default=False, description="UNIQUE index")
    # ``None`` inside the Literal (not ``Literal[...] | None``) so the Bedrock tool
    # schema lists null among the values instead of a nullable-typed enum, which
    # Bedrock refuses (#1281).
    method: Literal["btree", "hash", "gin", "gist", "spgist", "brin", None] = Field(
        default=None, description="Index access method (Aurora PostgreSQL only)"
    )
    include: list[str] = Field(
        default_factory=list, description="Covering INCLUDE columns (Aurora PostgreSQL only)"
    )
    where: str | None = Field(
        default=None,
        description=(
            "Partial-index predicate (Aurora PostgreSQL only): columns, comparisons, "
            "IS [NOT] NULL, AND/OR/NOT, numbers, 'strings', TRUE/FALSE"
        ),
    )

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _null_lists(cls, data: Any) -> Any:
        return null_lists_as_empty(cls, data)

    @field_validator("index_name")
    @classmethod
    def _name(cls, v: str) -> str:
        return _identifier(v, "index_name")


# The index access methods, read from ``IndexSpec.method``: the delta's string form,
# the draft and ``render_index`` all check this one list (review of #1506).
INDEX_METHODS: tuple[str, ...] = tuple(
    m for m in get_args(IndexSpec.model_fields["method"].annotation) if m is not None
)


class TableDelta(BaseModel):
    """Changes to one draft table. Tables not listed carry over unchanged."""

    table_name: str = Field(..., description="A table from the design view")
    add_indexes: list[IndexSpec | str] = Field(
        default_factory=list,
        description=(
            "New indexes on this table. Prefer the structured form; a plain "
            "'CREATE [UNIQUE] INDEX name ON table (col, ...)' string is also accepted"
        ),
    )
    modify_indexes: list[IndexSpec | str] = Field(
        default_factory=list,
        description="Replacement definitions for draft indexes, matched by index_name",
    )
    remove_indexes: list[str] = Field(
        default_factory=list, description="Names of draft indexes to drop"
    )
    column_types: list[ColumnTypeChange] = Field(
        default_factory=list, description="Per-column type overrides"
    )

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _null_lists(cls, data: Any) -> Any:
        return null_lists_as_empty(cls, data)


class TypeRule(BaseModel):
    """Resolve every residual column of one source data type at once.

    Applies only to residual columns (``needs_judgment`` in the draft) whose
    source ``data_type`` matches, case-insensitively, and that have no
    per-column override in ``tables[].column_types``.
    """

    source_data_type: str = Field(
        ..., min_length=1, description="Source data_type, as listed in residual_types"
    )
    aurora_type: str = Field(..., description="Target Aurora type")
    reason: str = Field(default="", description="Why this type")

    model_config = ConfigDict(extra="forbid")

    @field_validator("aurora_type")
    @classmethod
    def _type(cls, v: str) -> str:
        return validate_aurora_type(v)


class AuroraDesignDeltaContract(BaseModel):
    """What the model decides on top of the deterministic Aurora draft."""

    delta_version: Literal["1.0"] = Field(..., description='Delta contract version; must be "1.0"')
    tables: list[TableDelta] = Field(
        default_factory=list, description="Per-table index and type changes"
    )
    type_rules: list[TypeRule] = Field(
        default_factory=list, description="Residual resolutions by source data type"
    )
    optimizations: list[Optimization] = Field(
        default_factory=list,
        description="Aurora optimizations (partitioning, index, read_replica, io_optimized)",
    )
    app_layer_notes: list[AppLayerNote] = Field(
        default_factory=list, description="Source features that need application-layer handling"
    )
    trade_offs: list[TradeOff] = Field(
        default_factory=list, description="Significant design decisions, written for a CTO"
    )

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _null_lists(cls, data: Any) -> Any:
        return null_lists_as_empty(cls, data)


def is_design_delta(response: object) -> bool:
    """True when an LLM response is a delta rather than a full output contract."""
    return isinstance(response, dict) and "delta_version" in response
