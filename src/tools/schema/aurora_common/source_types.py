# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Map a PostgreSQL or MySQL source ``data_type`` to an Aurora type (issue #274).

The normalized type (``type_map``) is lossy (``integer`` covers INT and BIGINT)
and is missing from some collections, so when the source is PostgreSQL or
MySQL the draft resolves each column from its native ``data_type`` first:

* same engine (``carry_over``): the type is kept exactly, with aliases spelled
  the canonical way (PostgreSQL ``int4``/``integer`` -> ``INTEGER``,
  ``character varying(n)`` -> ``VARCHAR(n)``, ``timestamp without time zone``
  -> ``TIMESTAMP``, ``_int4`` -> ``INTEGER[]``; MySQL ``bigint(20) unsigned``
  -> ``BIGINT UNSIGNED``, ``tinyint(1)`` and ``enum(...)`` as written).
  Array udt names carry no element length, so ``_bpchar`` -> ``TEXT[]`` and
  ``_bit`` -> ``VARBIT[]`` rather than truncating ``CHAR[]`` / ``BIT[]``;
* cross engine (``translate``): through the tables below.

Every result is checked against the target engine's type allowlist
(``validate_aurora_type``), so collector text never reaches DDL unchecked.
``None`` means "no source mapping"; the caller then falls back to the
normalized type. A ``TypeResolution`` with ``needs_judgment`` is a genuine
residual (for example a PostgreSQL ``tsvector`` on Aurora MySQL).

PostgreSQL -> Aurora MySQL
    smallint/integer/bigint -> SMALLINT/INT/BIGINT; real -> FLOAT;
    double precision -> DOUBLE; numeric(p,s) -> DECIMAL(p,s) (bare numeric is
    a residual: MySQL DECIMAL needs a precision); money -> DECIMAL(19,2);
    boolean -> BOOLEAN; char(n) -> CHAR(n) (VARCHAR(n) above 255);
    varchar(n) -> VARCHAR(n) (LONGTEXT above 16383; kept in a key too, where an
    over-long key keys a prefix, #2614); text, citext and
    unbounded varchar -> LONGTEXT; bytea -> LONGBLOB; date -> DATE;
    timestamp[tz](p) -> DATETIME(p) (MySQL TIMESTAMP stops in 2038; the tz
    variants carry a "store UTC" app-layer note); time[tz](p) -> TIME(p); json/jsonb/hstore/arrays -> JSON; uuid -> CHAR(36);
    inet/cidr -> VARCHAR(43); macaddr -> VARCHAR(17); macaddr8 -> VARCHAR(23);
    xml -> LONGTEXT; bit(n) -> BIT(n); oid -> INT UNSIGNED;
    geometry/geography -> GEOMETRY. A LONGTEXT/LONGBLOB/JSON/GEOMETRY column
    that is part of a key or index is a
    residual (MySQL cannot index it directly), and so is a LONGTEXT/LONGBLOB/
    JSON/GEOMETRY column with a DEFAULT (MySQL 8 takes only an expression
    default there). interval, tsvector, tsquery,
    ranges, geometric types, vectors, varbit and user-defined types are
    residuals.

MySQL -> Aurora PostgreSQL
    tinyint (incl. tinyint(1)) and smallint -> SMALLINT (smallint unsigned ->
    INTEGER); mediumint -> INTEGER; int -> INTEGER (unsigned -> BIGINT);
    bigint -> BIGINT; bigint unsigned -> NUMERIC(20,0), except in a key,
    index or foreign key, where it stays BIGINT (identity columns and foreign
    keys need an integer type; values above 2^63-1 do not fit there); decimal(p,s) -> NUMERIC(p,s) (bare
    decimal -> NUMERIC(10,0), MySQL's default); float -> REAL;
    double/real -> DOUBLE PRECISION; bit(n) -> BIT(n); bool -> BOOLEAN;
    char/varchar(n) -> CHAR/VARCHAR(n); *text -> TEXT; binary, varbinary and
    *blob -> BYTEA; date -> DATE; datetime(p) -> TIMESTAMP(p);
    timestamp(p) -> TIMESTAMPTZ(p); time(p) -> TIME(p); year -> SMALLINT;
    json -> JSONB; enum(...) -> VARCHAR(longest label); set(...) -> TEXT.
    Spatial types are residuals (PostGIS is a design decision).

Oracle and SQL Server -> Aurora PostgreSQL | Aurora MySQL (#2219)
    Only these types; the rest keep the normalized mapping.
    Oracle DATE, SQL Server smalldatetime -> TIMESTAMP(0) | DATETIME;
    SQL Server datetime -> TIMESTAMP(3) | DATETIME(3);
    Oracle TIMESTAMP(p), SQL Server datetime2(p) -> TIMESTAMP(min(p,6)) |
    DATETIME(min(p,6)); Oracle TIMESTAMP WITH TIME ZONE, SQL Server
    datetimeoffset(p) -> TIMESTAMPTZ | DATETIME(min(p,6)), a residual on Aurora
    MySQL (the offset is not kept); Oracle TIMESTAMP WITH LOCAL TIME ZONE ->
    TIMESTAMPTZ | DATETIME(min(p,6)) with a "store UTC" note; SQL Server time(p) ->
    TIME(min(p,6)); CLOB/NCLOB/LONG, text/ntext, (n)varchar(max) -> TEXT | LONGTEXT;
    BLOB/LONG RAW, image, varbinary(max) -> BYTEA | LONGBLOB; RAW(n), varbinary(n)
    -> BYTEA | VARBINARY(n); SQL Server binary(n) -> BYTEA, flagged (it does not pad) |
    BINARY(n) (VARBINARY(n), flagged, above 255; LONGBLOB, flagged, above 8000; #2231);
    a mapped type whose parameters cannot be read is flagged; Oracle BFILE -> BYTEA | LONGBLOB, always flagged: it
    points to a file outside the database. Oracle INTERVAL DAY TO SECOND(s) -> INTERVAL DAY
    TO SECOND(min(s,6)) | BIGINT (microseconds), INTERVAL YEAR TO MONTH -> INTERVAL YEAR TO
    MONTH | INT (months), flagged on Aurora MySQL, which has no interval type (#2606). A SQL
    Server alias type a DDL upload names (dbo.Phone) -> TEXT | LONGTEXT, flagged (#2594). More than 6 fractional-second digits is a
    residual on both targets (the extra digits are lost).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from src.contracts.aurora_design_delta import is_enum_type, validate_aurora_type
from src.shared.engine_names import display_engine
from src.tools.schema.aurora_common.type_map import TypeResolution, normalize_precision_scale

_LITERAL = re.compile(r"'((?:[^'\\\n\r]|'')*)'")
_SHAPE = re.compile(
    r"(?P<name>[a-z][a-z0-9_]*(?: [a-z][a-z0-9_]*)*?)"
    r"\s*(?:\(\s*(?P<p1>\d+)\s*(?:,\s*(?P<p2>\d+)\s*)?\))?"
    r"(?P<post>(?: [a-z][a-z0-9_]*)*)"
    r"(?P<arrays>(?:\s*\[\d*\])*)"
)


@dataclass(frozen=True)
class _Parsed:
    base: str  # canonical lower-case base name for the source family
    params: tuple[int, ...]
    arrays: int = 0
    unsigned: bool = False
    zerofill: bool = False
    labels: tuple[str, ...] = ()  # MySQL ENUM/SET labels
    raw: str = ""


def _split(raw: str):
    text = " ".join(raw.strip().lower().split())
    match = _SHAPE.fullmatch(text)
    if match is None:
        return None
    params = tuple(int(p) for p in (match.group("p1"), match.group("p2")) if p is not None)
    words = match.group("name").split() + match.group("post").split()
    arrays = match.group("arrays").count("[")
    return words, params, arrays


# --- PostgreSQL ------------------------------------------------------------

_PG_ALIASES = {
    "int2": "smallint",
    "smallint": "smallint",
    "smallserial": "smallint",
    "serial2": "smallint",
    "int": "integer",
    "int4": "integer",
    "integer": "integer",
    "serial": "integer",
    "serial4": "integer",
    "int8": "bigint",
    "bigint": "bigint",
    "bigserial": "bigint",
    "serial8": "bigint",
    "float4": "real",
    "real": "real",
    "float8": "double precision",
    "double precision": "double precision",
    "numeric": "numeric",
    "decimal": "numeric",
    "money": "money",
    "bool": "boolean",
    "boolean": "boolean",
    "varchar": "varchar",
    "character varying": "varchar",
    "bpchar": "char",
    "char": "char",
    "character": "char",
    "text": "text",
    "citext": "citext",
    "name": "varchar",
    "bytea": "bytea",
    "timestamp": "timestamp",
    "timestamp without time zone": "timestamp",
    "timestamptz": "timestamptz",
    "timestamp with time zone": "timestamptz",
    "time": "time",
    "time without time zone": "time",
    "timetz": "timetz",
    "time with time zone": "timetz",
    "date": "date",
    "interval": "interval",
    "bit": "bit",
    "varbit": "varbit",
    "bit varying": "varbit",
}
# Base names carried over as written (already canonical and allowlisted).
_PG_VERBATIM = frozenset(
    """json jsonb uuid inet cidr macaddr macaddr8 xml tsvector tsquery hstore oid point line
    lseg box path polygon circle int4range int8range numrange tsrange tstzrange daterange
    geometry geography vector halfvec sparsevec""".split()
)
_PG_RENDER = {
    "smallint": "SMALLINT",
    "integer": "INTEGER",
    "bigint": "BIGINT",
    "real": "REAL",
    "double precision": "DOUBLE PRECISION",
    "numeric": "NUMERIC",
    "money": "MONEY",
    "boolean": "BOOLEAN",
    "varchar": "VARCHAR",
    "char": "CHAR",
    "text": "TEXT",
    "citext": "CITEXT",
    "bytea": "BYTEA",
    "timestamp": "TIMESTAMP",
    "timestamptz": "TIMESTAMPTZ",
    "time": "TIME",
    "timetz": "TIMETZ",
    "date": "DATE",
    "interval": "INTERVAL",
    "bit": "BIT",
    "varbit": "VARBIT",
}
_PG_LENGTH_TYPES = {"varchar", "char", "bit", "varbit"}
_PG_PRECISION_TYPES = {"numeric", "timestamp", "timestamptz", "time", "timetz", "interval"}
# information_schema.columns.datetime_precision (#292) is 6 for a bare timestamp, so
# 6 is the default and adds no "(6)"; 0 to 5 can only have been written explicitly.
# PostgreSQL allows 0 to 6, so a larger value is a misparse and stays bare.
_PG_FRACTIONAL_TYPES = {"timestamp", "timestamptz", "time", "timetz", "interval"}
_PG_DEFAULT_FRACTIONAL_DIGITS = 6
_PG_ARRAY_HINTS = {"array"}  # information_schema says ARRAY without the element type


def _parse_pg(raw: str, max_length: int | None) -> _Parsed | None:
    text = raw.strip()
    arrays = 0
    if text.startswith("_"):  # udt_name of an array: _int4, _varchar
        text, arrays = text[1:], 1
    split = _split(text)
    if split is None:
        return None
    words, params, more = split
    arrays += more
    name = " ".join(words)
    if name in _PG_ARRAY_HINTS:
        return None
    if name.startswith("interval "):  # interval day to second, ...
        name = "interval"
    base = _PG_ALIASES.get(name) or (name if name in _PG_VERBATIM else None)
    if base is None:
        return None
    if arrays and not params:
        # An array's udt_name carries no element length: char[] would become
        # char(1)[] and bit[] bit(1)[], truncating every element.
        base = {"char": "text", "bit": "varbit"}.get(base, base)
    elif base in _PG_LENGTH_TYPES and not params and max_length and max_length > 0:
        params = (max_length,)
    return _Parsed(base=base, params=params, arrays=arrays, raw=raw)


def _render_pg(p: _Parsed) -> str:
    name = _PG_RENDER.get(p.base, p.base.upper())
    keep_params = p.base in _PG_LENGTH_TYPES | _PG_PRECISION_TYPES or p.base in {
        "vector",
        "halfvec",
        "sparsevec",
        "geometry",
    }
    params = f"({','.join(map(str, p.params))})" if p.params and keep_params else ""
    return f"{name}{params}{'[]' * p.arrays}"


# --- MySQL -----------------------------------------------------------------

_MYSQL_ALIASES = {
    "tinyint": "tinyint",
    "smallint": "smallint",
    "mediumint": "mediumint",
    "int": "int",
    "integer": "int",
    "bigint": "bigint",
    "decimal": "decimal",
    "dec": "decimal",
    "numeric": "decimal",
    "fixed": "decimal",
    "float": "float",
    "double": "double",
    "double precision": "double",
    "real": "double",
    "bit": "bit",
    "bool": "boolean",
    "boolean": "boolean",
    "date": "date",
    "datetime": "datetime",
    "timestamp": "timestamp",
    "time": "time",
    "year": "year",
    "char": "char",
    "nchar": "char",
    "national char": "char",
    "varchar": "varchar",
    "nvarchar": "varchar",
    "national varchar": "varchar",
    "binary": "binary",
    "varbinary": "varbinary",
    "tinyblob": "tinyblob",
    "blob": "blob",
    "mediumblob": "mediumblob",
    "longblob": "longblob",
    "tinytext": "tinytext",
    "text": "text",
    "mediumtext": "mediumtext",
    "longtext": "longtext",
    "json": "json",
}
_MYSQL_SPATIAL = frozenset(
    """geometry point linestring polygon multipoint multilinestring multipolygon
    geometrycollection""".split()
)
_MYSQL_INTEGERS = {"tinyint", "smallint", "mediumint", "int", "bigint"}
_MYSQL_NUMERIC_SIGN = _MYSQL_INTEGERS | {"decimal", "float", "double"}
_MYSQL_ENUM = re.compile(r"(?P<kind>enum|set)\s*\((?P<body>.*)\)", re.IGNORECASE | re.DOTALL)


def _parse_mysql(raw: str, max_length: int | None) -> _Parsed | None:
    text = " ".join(raw.strip().split())
    enum = _MYSQL_ENUM.fullmatch(text)
    if enum:
        labels = tuple(m.replace("''", "'") for m in _LITERAL.findall(enum.group("body")))
        return _Parsed(base=enum.group("kind").lower(), params=(), labels=labels, raw=text)
    split = _split(text)
    if split is None:
        return None
    words, params, arrays = split
    if arrays:
        return None
    flags = {w for w in words if w in ("unsigned", "signed", "zerofill")}
    name = " ".join(w for w in words if w not in flags)
    base = _MYSQL_ALIASES.get(name) or (name if name in _MYSQL_SPATIAL else None)
    if base is None:
        return None
    if base in ("char", "varchar", "binary", "varbinary") and not params:
        if max_length and max_length > 0:
            params = (max_length,)
    return _Parsed(
        base=base,
        params=params,
        unsigned="unsigned" in flags or "zerofill" in flags,
        zerofill="zerofill" in flags,
        raw=text,
    )


def _render_mysql(p: _Parsed) -> str | None:
    if p.base in ("enum", "set"):
        return p.raw[: len(p.base)].upper() + p.raw[len(p.base) :] if p.labels else None
    if p.base in ("varchar", "varbinary") and not p.params:
        return None  # MySQL requires a length
    name = p.base.upper()
    params = p.params
    if p.base in _MYSQL_INTEGERS:
        # Display widths are deprecated; tinyint(1) keeps its boolean convention.
        params = (1,) if p.base == "tinyint" and params == (1,) else ()
    elif p.base in ("float", "double") and len(params) == 2:
        params = ()  # FLOAT(M,D)/DOUBLE(M,D) are deprecated
    elif p.base == "boolean" or p.base in _MYSQL_SPATIAL or p.base.endswith(("blob", "text")):
        params = ()
    suffix = ""
    if p.base in _MYSQL_NUMERIC_SIGN and p.unsigned:
        suffix = " UNSIGNED ZEROFILL" if p.zerofill else " UNSIGNED"
    rendered = f"({','.join(map(str, params))})" if params else ""
    return f"{name}{rendered}{suffix}"


# --- Cross engine -----------------------------------------------------------

_MYSQL_VARCHAR_MAX = 16383  # utf8mb4 characters in a 65,535-byte row
_PG_TO_MYSQL_FIXED = {
    "smallint": "SMALLINT",
    "integer": "INT",
    "bigint": "BIGINT",
    "real": "FLOAT",
    "double precision": "DOUBLE",
    "money": "DECIMAL(19,2)",
    "boolean": "BOOLEAN",
    "date": "DATE",
    "json": "JSON",
    "jsonb": "JSON",
    "hstore": "JSON",
    "uuid": "CHAR(36)",
    "inet": "VARCHAR(43)",
    "cidr": "VARCHAR(43)",
    "macaddr": "VARCHAR(17)",
    "macaddr8": "VARCHAR(23)",
    "oid": "INT UNSIGNED",
    "geometry": "GEOMETRY",
    "geography": "GEOMETRY",
}
_PG_TO_MYSQL_LONG = {"text": "LONGTEXT", "citext": "LONGTEXT", "xml": "LONGTEXT"}


def _residual(fallback: str, reason: str) -> TypeResolution:
    return TypeResolution(aurora_type=fallback, needs_judgment=True, reason=reason)


# Aurora MySQL types that cannot be (fully) indexed and take no literal DEFAULT
# (MySQL 8 accepts only an expression default on them).
_MYSQL_UNINDEXABLE = ("LONGTEXT", "LONGBLOB", "JSON", "GEOMETRY")
_UTC_NOTE = (
    "Aurora MySQL DATETIME has no time zone; the application must write and read "
    "these values in UTC (PostgreSQL {kind} converted them on the way in)."
)


def _pg_to_mysql_type(p: _Parsed, indexed: bool) -> TypeResolution | str | None:
    if p.arrays:
        return "JSON"
    if p.base in _PG_TO_MYSQL_FIXED:
        return _PG_TO_MYSQL_FIXED[p.base]
    if p.base == "numeric":
        if p.params and p.params[0] <= 65 and (len(p.params) < 2 or p.params[1] <= 30):
            return f"DECIMAL({','.join(map(str, p.params))})"
        return _residual(
            "DECIMAL(38,10)",
            "PostgreSQL numeric has no precision/scale that fits Aurora MySQL; "
            "confirm DECIMAL(p,s).",
        )
    if p.base == "varchar":
        if not p.params or p.params[0] > _MYSQL_VARCHAR_MAX:
            return "LONGTEXT"
        # #2614: the length the source states is kept, also in a key; a key over the
        # 3,072-byte limit keys a prefix of it (ddl_generator.mysql_key_plan).
        return f"VARCHAR({p.params[0]})"
    if p.base == "char":
        n = p.params[0] if p.params else 1
        return f"CHAR({n})" if n <= 255 else f"VARCHAR({n})"
    if p.base in _PG_TO_MYSQL_LONG:
        return _PG_TO_MYSQL_LONG[p.base]
    if p.base == "bytea":
        return "LONGBLOB"
    if p.base in ("timestamp", "timestamptz", "time", "timetz"):
        precision = min(p.params[0], 6) if p.params else 6
        name = "DATETIME" if p.base.startswith("timestamp") else "TIME"
        if p.base in ("timestamptz", "timetz"):
            return TypeResolution(
                f"{name}({precision})", needs_judgment=False, note=_UTC_NOTE.format(kind=p.base)
            )
        return f"{name}({precision})"
    if p.base == "bit" and (not p.params or p.params[0] <= 64):
        return f"BIT({p.params[0] if p.params else 1})"
    return None


def _mysql_lob_guard(
    result: TypeResolution | str | None,
    what: str,
    indexed: bool,
    has_default: bool,
    stated_length: bool = False,
) -> TypeResolution | str | None:
    """A residual for an Aurora MySQL LOB/JSON/GEOMETRY column in a key or index (no full
    index key, ERROR 1170) or with a DEFAULT (an expression default only). ``what`` names
    the source column ("PostgreSQL text"); a reason already given is kept in front."""
    aurora_type = result.aurora_type if isinstance(result, TypeResolution) else result
    if aurora_type not in _MYSQL_UNINDEXABLE:
        return result
    before = result.reason + " " if isinstance(result, TypeResolution) and result.reason else ""
    if indexed:
        return TypeResolution(
            "VARCHAR(255)",
            needs_judgment=True,
            reason=f"{before}{what} column is part of a key or index, but its Aurora MySQL "
            f"type {aurora_type} cannot be indexed directly; confirm a VARCHAR(n) length, a "
            "generated column or a prefix/functional index.",
            # #2614: only a length nobody stated may be sized to share a key.
            key_length_guess=not stated_length,
        )
    if has_default:
        return _residual(
            aurora_type,
            f"{before}{what} column has a DEFAULT, but Aurora MySQL {aurora_type} columns "
            "take only an expression default; confirm DEFAULT (expr) or drop it.",
        )
    return result


def _pg_to_mysql(p: _Parsed, indexed: bool, has_default: bool) -> TypeResolution | str | None:
    what = "array" if p.arrays else p.base
    stated = p.base in ("varchar", "char") and bool(p.params)
    return _mysql_lob_guard(
        _pg_to_mysql_type(p, indexed), f"PostgreSQL {what}", indexed, has_default, stated
    )


def _mysql_to_pg(p: _Parsed, indexed: bool) -> str | None:
    if p.base in ("tinyint", "smallint"):
        return "INTEGER" if p.base == "smallint" and p.unsigned else "SMALLINT"
    if p.base == "mediumint":
        return "INTEGER"
    if p.base == "int":
        return "BIGINT" if p.unsigned else "INTEGER"
    if p.base == "bigint":
        # Keys stay BIGINT (identity columns and foreign keys need an integer
        # type); other unsigned values keep their full range.
        return "NUMERIC(20,0)" if p.unsigned and not indexed else "BIGINT"
    if p.base == "decimal":
        return f"NUMERIC({','.join(map(str, p.params))})" if p.params else "NUMERIC(10,0)"
    if p.base == "float":
        return "REAL"
    if p.base == "double":
        return "DOUBLE PRECISION"
    if p.base == "bit":
        return f"BIT({p.params[0] if p.params else 1})"
    if p.base == "boolean":
        return "BOOLEAN"
    if p.base in ("char", "varchar"):
        if not p.params:
            return "TEXT" if p.base == "varchar" else "CHAR(1)"
        return f"{p.base.upper()}({p.params[0]})"
    if p.base.endswith("text"):
        return "TEXT"
    if p.base in ("binary", "varbinary") or p.base.endswith("blob"):
        return "BYTEA"
    if p.base in ("date", "json"):
        return "JSONB" if p.base == "json" else "DATE"
    if p.base in ("datetime", "timestamp", "time"):
        name = {"datetime": "TIMESTAMP", "timestamp": "TIMESTAMPTZ", "time": "TIME"}[p.base]
        return f"{name}({p.params[0]})" if p.params else name
    if p.base == "year":
        return "SMALLINT"
    if p.base == "enum":
        longest = max((len(label) for label in p.labels), default=1)
        return f"VARCHAR({max(longest, 1)})"
    if p.base == "set":
        return "TEXT"
    return None


# --- Oracle and SQL Server (#2219) -------------------------------------------
#
# Only the date/time, large-object and binary types; every other Oracle or SQL Server
# type returns None and keeps the normalized mapping. The collectors report the
# type three ways: live and offline Oracle rows read ``LOWER(DATA_TYPE)``
# (``timestamp(6) with time zone``) with the fractional digits also in
# ``numeric_scale`` (DATA_SCALE); SQL Server rows read the bare ``sys.types``
# name (``datetime2``) with the digits in ``numeric_scale`` (``sys.columns.scale``)
# and no ``max_length`` for a ``(max)`` type; in a DDL upload, ``ddl_parser`` keeps
# the base name in ``data_type`` and the type as written in ``column_type``, which
# ``mysql_collector._native_type`` promotes (``DATETIME2(7)``, ``nvarchar(MAX)``,
# ``RAW(16)``). A LOB's ``max_length`` (Oracle 4000, SQL Server 16) is its locator,
# not a bound. A (max) type is unflagged only when the type says so (``(max)``) or
# ``max_length`` is -1. The contract has no -1 length, so the live and offline
# collectors write the type as ``nvarchar(max)`` (``src/tools/database/sqlserver_max.py``)
# and a DDL upload already does. An absent length with no suffix (a trimmed collection,
# a bare T-SQL ``varchar``, which is length 1, or a collection saved before the
# collectors kept the suffix) is a residual with the LOB as its fallback (ADR-028
# Decision 1: never a silent guess).

_FRACTIONAL_MAX = 6  # both Aurora engines keep at most microseconds
_MAX_LENGTH = re.compile(r"\(\s*max\s*\)\s*$")
# base -> (kind, default fractional digits); kind decides each target's type.
_ORACLE_NATIVE = {
    "date": ("date0", 0),
    "timestamp": ("timestamp", 6),
    "timestamp with time zone": ("offset", 6),
    "timestamp with local time zone": ("instant", 6),
    "clob": ("text", None),
    "nclob": ("text", None),
    "long": ("text", None),
    "blob": ("blob", None),
    "long raw": ("blob", None),
    "raw": ("varbinary", None),
    "bfile": ("bfile", None),
}
_SQLSERVER_NATIVE = {
    "datetime": ("datetime3", 3),
    "smalldatetime": ("date0", 0),
    "datetime2": ("timestamp", 7),
    "datetimeoffset": ("offset", 7),
    "time": ("time", 7),
    "text": ("text", None),
    "ntext": ("text", None),
    "image": ("blob", None),
    "varchar": ("max_text", None),
    "nvarchar": ("max_text", None),
    "varbinary": ("varbinary", None),
    "binary": ("binary", None),
    "uniqueidentifier": ("uuid", None),
}
_NATIVE_LABEL = {"oracle": "Oracle", "sqlserver": "SQL Server"}
# SQL Server's own varbinary(n) ceiling. Aurora MySQL shares 65,535 bytes across a
# whole row, so a wider column (Oracle extended RAW, up to 32767) goes off-row as
# LONGBLOB: two VARBINARY(32767) columns would fail CREATE TABLE (ERROR 1118).
_MYSQL_INLINE_VARBINARY_MAX = 8000
# Aurora MySQL BINARY(n) stops at 255 bytes; SQL Server binary(n) goes to 8000.
_MYSQL_BINARY_MAX = 255
_BFILE_REASON = (
    "Oracle BFILE points to a file outside the database, so {target} has no equivalent: "
    "load the file contents into this {aurora_type} column, or keep the files in storage "
    "outside the database and store each file's location, and change the code that "
    "opens them."
)
_SQLSERVER_NO_LENGTH = (
    "SQL Server reports a (max) column with no length, so it may be (max); confirm (max) "
    "or the column's length. A collection made with scripts/collect-sqlserver.sql before "
    "it wrote metadata.script_version (#2239) has no length on any (max) column. Run the "
    "current script again to have each one read as (max), which clears this flag."
)

# A SQL Server alias type a DDL upload names with its schema (``dbo.Phone``, #2594).
_ALIAS_TYPE = re.compile(r"[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*")
_ALIAS_REASON = (
    "SQL Server alias type: its base type is set by a CREATE TYPE the collection does not "
    "carry, so the draft cannot tell what the column holds. Confirm the column's type from "
    "the alias type's definition."
)


def _native_digits(
    explicit: tuple[int, ...], default: int, *candidates: int | None
) -> tuple[int, bool]:
    """The type's fractional-second digits, written in the type or else collected, and
    True; else the source's default and False (not collected)."""
    for value in (explicit[0] if explicit else None, *candidates):
        if value is not None and 0 <= value <= 9:
            return value, True
    return default, False


def _lost_digits_reason(source: str, digits: int, collected: bool, target: str) -> str:
    """Why a type keeping more than 6 fractional-second digits is flagged."""
    held = (
        f"{source} keeps {digits} fractional-second digits"
        if collected
        else f"{source}'s fractional-second digits were not collected; the source "
        f"default, if the column left them unset, is {digits}"
    )
    return (
        f"{held}, and {display_engine(target)} keeps at most {_FRACTIONAL_MAX}: any extra "
        "digits are lost on load, and values that differ only there collide in a key or "
        "join. Confirm 6 digits are enough."
    )


# Oracle INTERVAL DAY [(p)] TO SECOND [(s)] and INTERVAL YEAR [(p)] TO MONTH (#2606), as
# a DDL upload writes them or the live reader's LOWER(DATA_TYPE) does
# (``interval day(2) to second(6)``). The leading precision bounds the days or years,
# which both targets hold anyway.
_ORACLE_INTERVAL = re.compile(
    r"interval (?:day(?: ?\(\d+\))? to second(?: ?\((?P<s>\d+)\))?|(?P<ym>year)(?: ?\(\d+\))? "
    r"to month)"
)
_NO_MYSQL_INTERVAL = (
    "Aurora MySQL has no interval type, so the draft holds Oracle {source} as {aurora_type}: "
    "{held}. Convert the values on load and in the code that reads and writes them, or "
    "keep the interval as text in a VARCHAR column."
)


def _oracle_interval(
    match: re.Match[str], target: str, numeric_scale: int | None
) -> TypeResolution | str:
    """An Oracle interval's type (#2606): an interval of the same fields on Aurora
    PostgreSQL, its fractional seconds kept up to 6; a flagged integer on Aurora MySQL."""
    pg = target == "aurora_postgresql"
    if match.group("ym"):
        if pg:
            return "INTERVAL YEAR TO MONTH"
        return _residual(
            "INT",
            _NO_MYSQL_INTERVAL.format(
                source="INTERVAL YEAR TO MONTH",
                aurora_type="INT",
                held="the interval as a whole number of months",
            ),
        )
    written = (int(match.group("s")),) if match.group("s") else ()
    digits, collected = _native_digits(written, _FRACTIONAL_MAX, numeric_scale)
    source = "Oracle INTERVAL DAY TO SECOND"
    lost = (
        [_lost_digits_reason(source, digits, collected, target)] if digits > _FRACTIONAL_MAX else []
    )
    if pg:
        aurora_type = f"INTERVAL DAY TO SECOND({min(digits, _FRACTIONAL_MAX)})"
        return _residual(aurora_type, lost[0]) if lost else aurora_type
    reason = _NO_MYSQL_INTERVAL.format(
        source="INTERVAL DAY TO SECOND",
        aurora_type="BIGINT",
        held="the interval as a whole number of microseconds",
    )
    return _residual("BIGINT", " ".join([reason, *lost]))


def _hetero_type(
    data_type: str,
    *,
    source_family: str,
    target: str,
    max_length: int | None,
    numeric_scale: int | None,
    datetime_precision: int | None,
    indexed: bool = False,
    has_default: bool = False,
) -> TypeResolution | str | None:
    result = _hetero_base_type(
        data_type,
        source_family=source_family,
        target=target,
        max_length=max_length,
        numeric_scale=numeric_scale,
        datetime_precision=datetime_precision,
    )
    if target != "aurora_mysql" or result is None:
        return result
    base = data_type.strip().split("(")[0].lower()
    return _mysql_lob_guard(result, f"{_NATIVE_LABEL[source_family]} {base}", indexed, has_default)


def _hetero_base_type(
    data_type: str,
    *,
    source_family: str,
    target: str,
    max_length: int | None,
    numeric_scale: int | None,
    datetime_precision: int | None,
) -> TypeResolution | str | None:
    text = " ".join(data_type.strip().lower().split())
    interval = _ORACLE_INTERVAL.fullmatch(text) if source_family == "oracle" else None
    if interval is not None:
        return _oracle_interval(interval, target, numeric_scale)
    if source_family == "sqlserver" and _ALIAS_TYPE.fullmatch(text):
        return _residual("TEXT" if target == "aurora_postgresql" else "LONGTEXT", _ALIAS_REASON)
    unbounded = bool(_MAX_LENGTH.search(text))
    split = _split(_MAX_LENGTH.sub("", text) if unbounded else text)
    table = _ORACLE_NATIVE if source_family == "oracle" else _SQLSERVER_NATIVE
    if split is None:
        return _unreadable_params(
            text,
            table,
            source_family=source_family,
            target=target,
            numeric_scale=numeric_scale,
            datetime_precision=datetime_precision,
        )
    if split[2]:
        return None
    words, params, _ = split
    name = " ".join(words)
    if name not in table:
        return None
    kind, default = table[name]
    pg = target == "aurora_postgresql"
    if kind == "text":
        return "TEXT" if pg else "LONGTEXT"
    if kind == "blob":
        return "BYTEA" if pg else "LONGBLOB"
    if kind == "bfile":
        aurora_type = "BYTEA" if pg else "LONGBLOB"
        return _residual(
            aurora_type,
            _BFILE_REASON.format(target=display_engine(target), aurora_type=aurora_type),
        )
    unbounded = unbounded or max_length == -1
    length = params[0] if params else (max_length if max_length and max_length > 0 else None)
    if kind == "max_text":
        # (n)varchar(n) keeps the normalized VARCHAR(n); only (max) is a LOB.
        if length and not unbounded:
            return None
        lob = "TEXT" if pg else "LONGTEXT"
        if unbounded:
            return lob
        return _residual(
            lob, f"SQL Server {name} column has no known length. {_SQLSERVER_NO_LENGTH}"
        )
    if kind == "varbinary":
        if pg:
            return "BYTEA"  # BYTEA holds any length: nothing is guessed
        if unbounded:
            return "LONGBLOB"
        if not length:
            label = "Oracle RAW" if source_family == "oracle" else "SQL Server varbinary"
            more = "" if source_family == "oracle" else f" {_SQLSERVER_NO_LENGTH}"
            return _residual(
                "LONGBLOB", f"{label} column has no known length; confirm VARBINARY(n).{more}"
            )
        return f"VARBINARY({length})" if length <= _MYSQL_INLINE_VARBINARY_MAX else "LONGBLOB"
    if kind == "binary":
        return _binary_type(length, pg)
    if kind == "uuid":
        # #2614: a 16-byte value, written as 36 characters; CHAR(36) can be a key, where
        # the normalized fallback (TEXT) cannot (ERROR 1170).
        return "UUID" if pg else "CHAR(36)"
    if kind == "date0":
        return "TIMESTAMP(0)" if pg else "DATETIME"
    if kind == "datetime3":
        return "TIMESTAMP(3)" if pg else "DATETIME(3)"
    assert default is not None  # nosec B101 -- every temporal kind has a default
    digits, collected = _native_digits(params, default, datetime_precision, numeric_scale)
    kept = min(digits, _FRACTIONAL_MAX)
    source = f"{_NATIVE_LABEL[source_family]} {name}"
    reasons = []
    if digits > _FRACTIONAL_MAX:
        reasons.append(_lost_digits_reason(source, digits, collected, target))
    if kind == "time":
        aurora_type = f"TIME({kept})"
    elif kind in ("offset", "instant") and pg:
        aurora_type = "TIMESTAMPTZ"
    elif pg:
        aurora_type = f"TIMESTAMP({kept})"
    else:
        aurora_type = f"DATETIME({kept})"
    if kind == "offset" and not pg:
        reasons.append(
            f"{source} stores a time-zone offset and Aurora MySQL DATETIME stores none: "
            "convert the values to UTC on load, and keep the offset in its own column if "
            "the application reads it."
        )
    if reasons:
        return _residual(aurora_type, " ".join(reasons))
    if kind == "instant" and not pg:
        return TypeResolution(
            aurora_type,
            needs_judgment=False,
            note=(
                "Aurora MySQL DATETIME has no time zone; the application must write and read "
                "these values in UTC (Oracle TIMESTAMP WITH LOCAL TIME ZONE converted them "
                "on the way in)."
            ),
        )
    return aurora_type


# A type whose parameter list _SHAPE cannot read (``binary(-5)``, ``datetime2(x)``,
# ``TIMESTAMP(6; DROP) WITH TIME ZONE``): the name around one parenthesised part.
_AROUND_PARAMS = re.compile(
    r"([a-z][a-z0-9_]*(?: [a-z][a-z0-9_]*)*?) ?\([^()]*\)((?: [a-z][a-z0-9_]*)*)"
)


def _unreadable_params(
    text: str,
    table: dict[str, tuple[str, int | None]],
    *,
    source_family: str,
    target: str,
    numeric_scale: int | None,
    datetime_precision: int | None,
) -> TypeResolution | None:
    """A mapped type written with parameters it cannot read (#2231): the type as if it
    had none, flagged. The reason never repeats the written text. Other types: None."""
    m = _AROUND_PARAMS.fullmatch(text)
    if m is None:
        return None
    name = " ".join((m.group(1) + m.group(2)).split())
    if name not in table:
        return None
    bare = _hetero_base_type(
        name,
        source_family=source_family,
        target=target,
        max_length=None,
        numeric_scale=numeric_scale,
        datetime_precision=datetime_precision,
    )
    if bare is None:
        return None
    aurora_type = bare.aurora_type if isinstance(bare, TypeResolution) else bare
    first = (
        f"{_NATIVE_LABEL[source_family]} {name} column's type parameters could not be read, "
        f"so it is drafted as {aurora_type}, the type with none; confirm them."
    )
    before = bare.reason if isinstance(bare, TypeResolution) and bare.reason else ""
    return _residual(aurora_type, f"{first} {before}".strip())


def _binary_type(length: int | None, pg: bool) -> TypeResolution | str:
    """SQL Server binary(n) (#2231). It pads every value to n bytes; BYTEA never pads, nor
    does VARBINARY, so both are flagged. Past SQL Server's own 8000 the length is not one a
    real column has (the upload is untrusted): LONGBLOB, flagged, as varbinary does."""
    declared = f"binary({length})" if length else "binary"
    if pg:
        return _residual(
            "BYTEA",
            f"SQL Server {declared} pads every value to its declared length, and Aurora "
            "PostgreSQL BYTEA does not pad: a value the application writes shorter than that "
            "is stored as written. Confirm the code does not rely on the padding.",
        )
    if not length:
        return _residual(
            "LONGBLOB",
            "SQL Server binary column has no known length (a bare binary in T-SQL DDL is "
            "binary(1)); confirm BINARY(n).",
        )
    if length <= _MYSQL_BINARY_MAX:
        return f"BINARY({length})"
    if length > _MYSQL_INLINE_VARBINARY_MAX:
        return _residual(
            "LONGBLOB",
            f"SQL Server {declared} is longer than SQL Server's own "
            f"{_MYSQL_INLINE_VARBINARY_MAX}-byte limit for binary, so the length is not one a "
            "column can have; confirm it. Drafted as LONGBLOB, which does not pad.",
        )
    return _residual(
        f"VARBINARY({length})",
        f"SQL Server {declared} pads every value to {length} bytes, and Aurora MySQL "
        f"BINARY stops at {_MYSQL_BINARY_MAX} bytes, so this is VARBINARY({length}): a "
        "value the application writes shorter than that is stored as written, not padded. "
        "Confirm the code does not rely on the padding.",
    )


# --- Entry point ------------------------------------------------------------


def _checked(aurora_type: str, target: str) -> TypeResolution | None:
    """Only allowlisted types reach DDL; anything else falls back to the normalized type."""
    try:
        if is_enum_type(aurora_type) and target != "aurora_mysql":
            return None
        return TypeResolution(validate_aurora_type(aurora_type, target), needs_judgment=False)
    except ValueError:
        return None


def resolve_source_type(
    data_type: str | None,
    *,
    source_family: str,
    target: str,
    max_length: int | None = None,
    indexed: bool = False,
    has_default: bool = False,
    numeric_precision: int | None = None,
    numeric_scale: int | None = None,
    datetime_precision: int | None = None,
) -> TypeResolution | None:
    """Aurora type for a PostgreSQL/MySQL source ``data_type``, or ``None`` if unmapped.

    ``indexed`` says the column is part of the primary key, an index or a
    foreign key (Aurora MySQL cannot index unbounded text); ``has_default``
    that it has a DEFAULT (Aurora MySQL TEXT/BLOB/JSON/GEOMETRY take none).

    ``numeric_precision``/``numeric_scale`` matter for PostgreSQL only (#156):
    ``information_schema.columns`` never embeds them in ``data_type``/
    ``udt_name`` (always the bare ``numeric``, unlike MySQL's ``column_type``,
    which already reads ``decimal(10,2)``), so without them this function
    would otherwise answer from the bare name alone before the collector's
    own precision columns are ever consulted. Only the Aurora MySQL target
    is a residual when precision is genuinely unknown (a bare MySQL
    ``DECIMAL`` is lossy ``(10,0)``); unconstrained PostgreSQL ``NUMERIC`` is
    arbitrary-precision and exact, so staying on PostgreSQL is a confident,
    lossless carry-over either way (I2, #156).

    ``datetime_precision`` (#292) fills in ``timestamp``/``timestamptz``/``time``/
    ``timetz``/``interval`` for the same reason: ``udt_name`` is the bare name. A value of 6
    is PostgreSQL's default and is left bare, as an unconstrained ``numeric`` is;
    Aurora MySQL already renders 6 for a bare type, and an interval stays a residual there.
    A value above 6 counts as unknown.

    ``oracle`` and ``sqlserver`` sources map only their date/time and large-object
    types (#2219, see the section above); a precision above 6 digits, and an offset
    Aurora MySQL cannot keep, are residuals with the reason.
    """
    if not data_type or source_family not in ("postgresql", "mysql", "oracle", "sqlserver"):
        return None
    result: TypeResolution | str | None
    if source_family in ("oracle", "sqlserver"):
        result = _hetero_type(
            data_type,
            source_family=source_family,
            target=target,
            max_length=max_length,
            numeric_scale=numeric_scale,
            datetime_precision=datetime_precision,
            indexed=indexed,
            has_default=has_default,
        )
    elif source_family == "postgresql":
        parsed = _parse_pg(data_type, max_length)
        if parsed is None:
            return None
        if parsed.base == "numeric" and not parsed.params:
            resolved = normalize_precision_scale(numeric_precision, numeric_scale)
            if resolved is not None:
                parsed = replace(parsed, params=resolved)
        if (
            parsed.base in _PG_FRACTIONAL_TYPES
            and not parsed.params
            and datetime_precision is not None
            and 0 <= datetime_precision < _PG_DEFAULT_FRACTIONAL_DIGITS
        ):
            parsed = replace(parsed, params=(datetime_precision,))
        if target == "aurora_postgresql":
            result = _render_pg(parsed)
        else:
            result = _pg_to_mysql(parsed, indexed, has_default)
    else:
        parsed = _parse_mysql(data_type, max_length)
        if parsed is None:
            return None
        if target == "aurora_mysql":
            result = _render_mysql(parsed)
        else:
            result = _mysql_to_pg(parsed, indexed)
    if result is None:
        return None
    if isinstance(result, TypeResolution):
        if result.needs_judgment:
            return result
        checked = _checked(result.aurora_type, target)
        return checked and TypeResolution(checked.aurora_type, False, note=result.note)
    return _checked(result, target)
