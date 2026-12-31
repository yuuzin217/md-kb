#!/usr/bin/env python3
"""md-kb: Index Markdown into SQLite (daily logs or generic folders).

Source of truth stays Markdown; the database is a derived search index
(search → get two-step workflow).
"""

from __future__ import annotations

__version__ = "0.1.0"

import argparse
import fnmatch
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from urllib.parse import quote
from typing import Any

try:
    import sqlite3
except ImportError:
    sqlite3 = None  # type: ignore

SCHEMA_VERSION = 2
SNIPPET_TOKENS = 40
SYNC_BATCH_SIZE = 50
DATE_FILE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")
DATE_FROM_FILENAME = re.compile(r"^(\d{4}-\d{2}-\d{2})(?=$|[^0-9])")
DATE_FROM_FM = re.compile(r"^(\d{4}-\d{2}-\d{2})(?=$|[T ])")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SQLITE_MAGIC = b"SQLite format 3\x00"
_VALID_DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")
_SOURCE_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
_CONFIG_TOP_KEYS = frozenset({"db", "sources"})
_SOURCE_KEYS = frozenset(
    {
        "name",
        "path",
        "profile",
        "date_source",
        "include_hidden",
        "extensions",
        "include",
        "exclude",
        "optional",
    }
)
_PROFILES = frozenset({"daily", "generic", "claude-memory", "agent-docs"})
_DATE_SOURCES = frozenset({"none", "filename", "frontmatter", "auto"})
_FM_BLOCK_HEADER = re.compile(r"^([|>])([+-])?(?:\s+#.*)?$")
HARD_SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        "node_modules",
        ".system_generated",
    }
)
# Backward-compatible alias for tests that may reference old name.
SKIP_DIR_NAMES = HARD_SKIP_DIR_NAMES
_fts_probe_cached = False
# PRAGMA calls that pass an argument without using '=' (e.g. table_info('docs')).
_PRAGMA_READ_WITH_ARG = frozenset(
    {
        "table_info",
        "table_xinfo",
        "index_list",
        "index_info",
        "index_xinfo",
        "foreign_key_list",
        "foreign_key_check",
        "database_list",
        "table_list",
        "compile_options",
        "function_list",
        "module_list",
        "pragma_list",
    }
)


class MDKBError(Exception):
    """Operational error (schema mismatch, missing FTS, invalid input, etc.)."""


class CLIUsageError(MDKBError):
    """CLI argument mutual exclusion (design §5.3 → exit 2)."""


def _emit_error(message: str, as_json: bool) -> None:
    if as_json:
        sys.stderr.write(json.dumps({"error": message}, ensure_ascii=False) + "\n")
    else:
        sys.stderr.write(message + "\n")


def _argv_wants_json(argv: list[str] | None) -> bool:
    args = argv if argv is not None else sys.argv[1:]
    if "--" in args:
        args = args[: args.index("--")]
    prefix = "--json"
    for tok in args:
        if tok == prefix or (
            tok.startswith("--") and prefix.startswith(tok) and len(tok) > 2
        ):
            return True
    return False


def _require_sqlite3(*, as_json: bool = False) -> None:
    if sqlite3 is None:
        msg = (
            "This tool requires Python's sqlite3 module (SQLite with FTS5). "
            "Install a full Python build or use a standalone CPython that "
            "includes sqlite3."
        )
        _emit_error(msg, as_json)
        sys.exit(1)


def _readonly_authorizer(
    action: int, arg1: str | None, arg2: str | None, _dbname: str, _source: str
) -> int:
    assert sqlite3 is not None
    if action == sqlite3.SQLITE_PRAGMA:
        name = (arg1 or "").lower()
        if name in _PRAGMA_READ_WITH_ARG:
            return sqlite3.SQLITE_OK
        if arg2 is None:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    if action in (
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        sqlite3.SQLITE_RECURSIVE,
    ):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _reset_fts_probe_cache() -> None:
    global _fts_probe_cached
    _fts_probe_cached = False


def _check_fts_trigram() -> None:
    global _fts_probe_cached
    if _fts_probe_cached:
        return
    _require_sqlite3()
    con = sqlite3.connect(":memory:")
    try:
        con.execute(
            "CREATE VIRTUAL TABLE _fts_probe USING fts5("
            "t, tokenize='trigram')"
        )
        con.execute("INSERT INTO _fts_probe(rowid, t) VALUES (1, 'test')")
        con.execute("SELECT rowid FROM _fts_probe WHERE _fts_probe MATCH 'test'")
    except sqlite3.Error as e:
        raise MDKBError(
            "SQLite FTS5 with trigram tokenizer is required but not available: "
            + str(e)
        ) from e
    finally:
        con.close()
    _fts_probe_cached = True


def _db_uri_readonly(dbpath: str) -> str:
    path = os.path.abspath(dbpath)
    if not os.path.isfile(path):
        raise MDKBError(f"Database not found: {dbpath}")
    return "file:" + quote(path, safe="/:") + "?mode=ro"


def connect_readonly(dbpath: str) -> sqlite3.Connection:
    _require_sqlite3()
    _check_fts_trigram()
    con = sqlite3.connect(_db_uri_readonly(dbpath), uri=True)
    con.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
    con.row_factory = sqlite3.Row
    con.set_authorizer(_readonly_authorizer)
    try:
        _ensure_schema_version(con)
    except Exception:
        con.close()
        raise
    return con


def _ensure_schema_version(con: sqlite3.Connection) -> None:
    row = con.execute("PRAGMA user_version").fetchone()
    ver = row[0] if row else 0
    if ver != SCHEMA_VERSION:
        raise MDKBError(
            f"Database schema version is {ver}, expected {SCHEMA_VERSION}. "
            "Run build again to recreate the index."
        )


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _posix_rel_path(folder: str, path: str) -> str:
    rel = os.path.relpath(path, folder)
    return rel.replace(os.sep, "/")


def _segment_glob_match(
    pattern: str, segment: str, *, casefold: bool = False
) -> bool:
    if casefold:
        return fnmatch.fnmatch(segment.lower(), pattern.lower())
    return fnmatch.fnmatchcase(segment, pattern)


def _glob_path_match(
    pattern: str, rel_path: str, *, casefold: bool = False
) -> bool:
    pattern = pattern.replace("\\", "/").strip("/")
    rel_path = rel_path.replace("\\", "/").strip("/")
    if pattern == "**":
        return True
    pat_parts = pattern.split("/") if pattern else []
    path_parts = rel_path.split("/") if rel_path else []

    def match_rest(pp: list[str], tp: list[str]) -> bool:
        if not pp:
            return not tp
        head, *pp_rest = pp
        if head == "**":
            if not pp_rest:
                return True
            for i in range(len(tp) + 1):
                if match_rest(pp_rest, tp[i:]):
                    return True
            return False
        if not tp:
            return False
        if not _segment_glob_match(head, tp[0], casefold=casefold):
            return False
        return match_rest(pp_rest, tp[1:])

    return match_rest(pat_parts, path_parts)


def _exclude_matches(rel_path: str, pattern: str) -> bool:
    pattern = pattern.replace("\\", "/")
    rel_path = rel_path.replace("\\", "/")
    if any(c in pattern for c in "*?[]"):
        return _glob_path_match(pattern, rel_path)
    if "/" not in pattern:
        first = rel_path.split("/")[0] if rel_path else ""
        if first == pattern:
            return True
    return rel_path == pattern or rel_path.startswith(pattern + "/")


def _include_matches(rel_path: str, pattern: str) -> bool:
    pattern = pattern.replace("\\", "/")
    rel_path = rel_path.replace("\\", "/")
    if "/" in pattern or any(c in pattern for c in "*?[]"):
        return _glob_path_match(pattern, rel_path, casefold=True)
    return rel_path.casefold() == pattern.casefold()


def _extension_matches(name: str, extensions: list[str]) -> bool:
    lower = name.lower()
    for ext in extensions:
        if lower.endswith(ext.lower()):
            return True
    return False


def _strip_doc_extension(base: str) -> str:
    lower = base.lower()
    for ext in (".md", ".mdc"):
        if lower.endswith(ext) and len(base) > len(ext):
            return base[: -len(ext)]
    return base


def _normalize_date_string(s: str) -> str | None:
    if not _ISO_DATE.fullmatch(s):
        return None
    try:
        date.fromisoformat(s)
    except ValueError:
        return None
    return s


def _extract_date_from_filename(basename: str) -> str | None:
    stem = _strip_doc_extension(basename)
    m = DATE_FROM_FILENAME.match(stem)
    if not m:
        return None
    return _normalize_date_string(m.group(1))


def _extract_date_from_meta(meta: dict[str, Any]) -> str | None:
    for key in ("date", "updated", "created"):
        val = meta.get(key)
        if not isinstance(val, str):
            continue
        m = DATE_FROM_FM.match(val.strip())
        if m:
            norm = _normalize_date_string(m.group(1))
            if norm:
                return norm
    return None


def _resolve_doc_date(
    profile: str,
    date_source: str,
    rel_path: str,
    meta: dict[str, Any],
    *,
    daily_basename: str | None = None,
) -> str | None:
    if profile == "daily" and daily_basename is not None:
        return _normalize_date_string(daily_basename[:-3])
    ds = date_source
    if ds == "none":
        return None
    if ds == "filename":
        return _extract_date_from_filename(os.path.basename(rel_path))
    if ds == "frontmatter":
        return _extract_date_from_meta(meta)
    if ds == "auto":
        return _extract_date_from_filename(os.path.basename(rel_path)) or _extract_date_from_meta(
            meta
        )
    return None


def _validate_search_date(label: str, value: str | None) -> str | None:
    if value is None:
        return None
    if not _ISO_DATE.fullmatch(value):
        raise MDKBError(f"Invalid {label}: {value!r} (use YYYY-MM-DD)")
    try:
        date.fromisoformat(value)
    except ValueError as e:
        raise MDKBError(f"Invalid {label}: {value!r}") from e
    return value


def _expand_user_path(path: str, base_dir: str, *, resolve: bool = True) -> str:
    path = os.path.expanduser(path)
    if not os.path.isabs(path):
        path = os.path.join(base_dir, path)
    path = os.path.normpath(path)
    if resolve:
        return os.path.realpath(path)
    return path


def _validate_db_path(dbpath: str) -> None:
    lower = dbpath.lower()
    if not any(lower.endswith(s) for s in _VALID_DB_SUFFIXES):
        raise MDKBError(
            "Database path must end with .db, .sqlite, or .sqlite3"
        )


@dataclass(frozen=True)
class SourceConfig:
    name: str
    root: str
    profile: str
    date_source: str
    include_hidden: tuple[str, ...]
    extensions: tuple[str, ...]
    include: tuple[str, ...] | None
    exclude: tuple[str, ...]
    optional: bool
    config_json: str


@dataclass(frozen=True)
class Config:
    db: str
    sources: tuple[SourceConfig, ...]


def _profile_defaults(profile: str) -> dict[str, Any]:
    if profile == "daily":
        return {
            "date_source": "filename",
            "include_hidden": (),
            "extensions": (".md",),
            "include": None,
            "exclude": (),
        }
    if profile == "generic":
        return {
            "date_source": "none",
            "include_hidden": (),
            "extensions": (".md",),
            "include": None,
            "exclude": (),
        }
    if profile == "claude-memory":
        return {
            "date_source": "auto",
            "include_hidden": (),
            "extensions": (".md",),
            "include": None,
            "exclude": (),
        }
    if profile == "agent-docs":
        return {
            "date_source": "none",
            "include_hidden": (".agents", ".claude", ".cursor"),
            "extensions": (".md", ".mdc"),
            "include": (
                "AGENTS.md",
                "GEMINI.md",
                "CLAUDE.md",
                "**/AGENTS.md",
                "**/GEMINI.md",
                "**/CLAUDE.md",
                ".agents/rules/**/*.md",
                ".claude/rules/**/*.md",
                ".cursor/rules/**/*.mdc",
                "docs/**/*.md",
            ),
            "exclude": (),
        }
    raise MDKBError(f"Unknown profile: {profile!r}")


def _source_config_json_dict(src: dict[str, Any], profile: str) -> dict[str, Any]:
    defaults = _profile_defaults(profile)
    out: dict[str, Any] = {
        "profile": profile,
        "date_source": src.get("date_source", defaults["date_source"]),
        "include_hidden": list(src.get("include_hidden", defaults["include_hidden"])),
        "extensions": list(src.get("extensions", defaults["extensions"])),
        "exclude": list(src.get("exclude", defaults["exclude"])),
    }
    inc = src.get("include", defaults["include"])
    if inc is not None:
        out["include"] = list(inc)
    return out


def load_config(config_path: str) -> Config:
    path = os.path.abspath(config_path)
    if not os.path.isfile(path):
        raise MDKBError(f"Config not found: {config_path}")
    base_dir = os.path.dirname(path)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise MDKBError(f"Cannot read config {config_path}: {e}") from e
    if not isinstance(raw, dict):
        raise MDKBError("Config root must be a JSON object")
    unknown = set(raw) - _CONFIG_TOP_KEYS
    if unknown:
        raise MDKBError(f"Unknown config keys: {', '.join(sorted(unknown))}")
    if "db" not in raw or "sources" not in raw:
        raise MDKBError("Config must include 'db' and 'sources'")
    db_raw = raw["db"]
    sources_raw = raw["sources"]
    if not isinstance(db_raw, str) or not db_raw.strip():
        raise MDKBError("Config 'db' must be a non-empty string")
    if not isinstance(sources_raw, list) or not sources_raw:
        raise MDKBError("Config 'sources' must be a non-empty list")
    db_path = _expand_user_path(db_raw.strip(), base_dir, resolve=False)
    _validate_db_path(db_path)
    sources: list[SourceConfig] = []
    names_seen: set[str] = set()
    roots: list[tuple[str, str]] = []
    for i, item in enumerate(sources_raw):
        if not isinstance(item, dict):
            raise MDKBError(f"sources[{i}] must be an object")
        unknown_s = set(item) - _SOURCE_KEYS
        if unknown_s:
            raise MDKBError(
                f"sources[{i}] unknown keys: {', '.join(sorted(unknown_s))}"
            )
        for req in ("name", "path", "profile"):
            if req not in item:
                raise MDKBError(f"sources[{i}] missing required key {req!r}")
        name = item["name"]
        if not isinstance(name, str) or not _SOURCE_NAME_RE.fullmatch(name):
            raise MDKBError(f"sources[{i}] invalid name: {name!r}")
        if name == "":
            raise MDKBError("sources[].name must not be empty in config files")
        if name in names_seen:
            raise MDKBError(f"Duplicate source name: {name!r}")
        names_seen.add(name)
        path_raw = item["path"]
        if not isinstance(path_raw, str) or not path_raw.strip():
            raise MDKBError(f"sources[{i}] path must be a non-empty string")
        profile = item["profile"]
        if profile not in _PROFILES:
            raise MDKBError(f"sources[{i}] unknown profile: {profile!r}")
        defaults = _profile_defaults(profile)
        date_source = item.get("date_source", defaults["date_source"])
        if date_source not in _DATE_SOURCES:
            raise MDKBError(f"sources[{i}] invalid date_source: {date_source!r}")
        optional = item.get("optional", False)
        if not isinstance(optional, bool):
            raise MDKBError(f"sources[{i}] optional must be a boolean")
        for list_key in ("include_hidden", "extensions", "include", "exclude"):
            if list_key not in item:
                continue
            val = item[list_key]
            if not isinstance(val, list) or any(not isinstance(x, str) for x in val):
                raise MDKBError(f"sources[{i}] {list_key} must be a list of strings")
        extensions_list = list(
            item.get("extensions", defaults["extensions"])
        )
        norm_ext: list[str] = []
        for ext in extensions_list:
            e = ext.lower()
            if not e.startswith(".") or len(e) < 2:
                raise MDKBError(f"sources[{i}] invalid extension: {ext!r}")
            norm_ext.append(e)
        cfg_dict_for_json = _source_config_json_dict(item, profile)
        if "extensions" in cfg_dict_for_json:
            cfg_dict_for_json["extensions"] = norm_ext
        include_hidden = tuple(item.get("include_hidden", defaults["include_hidden"]))
        exclude = tuple(item.get("exclude", defaults["exclude"]))
        include_val = item.get("include", defaults["include"])
        include_tuple: tuple[str, ...] | None
        if include_val is None:
            include_tuple = None
        else:
            include_tuple = tuple(include_val)
        root = _expand_user_path(path_raw.strip(), base_dir)
        cfg_json = json.dumps(
            cfg_dict_for_json, sort_keys=True, ensure_ascii=False
        )
        sources.append(
            SourceConfig(
                name=name,
                root=root,
                profile=profile,
                date_source=date_source,
                include_hidden=include_hidden,
                extensions=tuple(norm_ext),
                include=include_tuple,
                exclude=exclude,
                optional=optional,
                config_json=cfg_json,
            )
        )
        roots.append((name, root))
    for i, (n1, r1) in enumerate(roots):
        for n2, r2 in roots[i + 1 :]:
            try:
                common = os.path.commonpath([r1, r2])
            except ValueError:
                continue
            if common == r1 or common == r2 or r1 == r2:
                raise MDKBError(
                    f"Source roots overlap or nest: {n1!r} and {n2!r}"
                )
    return Config(db=db_path, sources=tuple(sources))


_BUSY_TIMEOUT_MS = 5000


def _connect_rw(dbpath: str) -> sqlite3.Connection:
    _require_sqlite3()
    _check_fts_trigram()
    con = sqlite3.connect(dbpath, isolation_level=None)
    con.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
    con.execute("PRAGMA journal_mode = DELETE")
    con.execute("PRAGMA foreign_keys = ON")
    con.row_factory = sqlite3.Row
    return con


def _read_user_version(dbpath: str) -> int | None:
    if not os.path.isfile(dbpath):
        return None
    try:
        if os.path.islink(dbpath):
            raise MDKBError(f"Database path is a symlink: {dbpath}")
        with open(dbpath, "rb") as f:
            if f.read(16) != _SQLITE_MAGIC:
                raise MDKBError(f"Not a SQLite database: {dbpath}")
    except OSError as e:
        raise MDKBError(f"Cannot read database: {dbpath}: {e}") from e
    con = sqlite3.connect(dbpath)
    try:
        con.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        row = con.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.OperationalError as e:
        if "locked" in str(e).lower():
            raise MDKBError(f"Database busy: {dbpath}: {e}") from e
        raise MDKBError(f"Database is corrupt: {dbpath}: {e}") from e
    except sqlite3.DatabaseError as e:
        if "locked" in str(e).lower():
            raise MDKBError(f"Database busy: {dbpath}: {e}") from e
        raise MDKBError(f"Database is corrupt: {dbpath}: {e}") from e
    finally:
        con.close()


_FENCE_LINE = re.compile(r"^( {0,3})((?:`{3,}|~{3,}))(.*)$")


def _fence_run_info(run: str) -> tuple[str, int] | None:
    if len(run) < 3:
        return None
    ch = run[0]
    if run != ch * len(run):
        return None
    return ch, len(run)


def _in_code_fence(
    line: str, fence: tuple[str, int] | None
) -> tuple[tuple[str, int] | None, bool]:
    """Update fence state; return (new_fence, was_inside_before_processing_line)."""
    m = _FENCE_LINE.match(line)
    if not m:
        return fence, fence is not None
    _, run, after = m.groups()
    info = _fence_run_info(run)
    if fence is None:
        if info is None:
            return None, False
        ch, ln = info
        if ch == "`" and "`" in after:
            return None, False
        return (ch, ln), False
    ch, open_len = fence
    if info is None or info[0] != ch:
        return fence, True
    _, close_len = info
    if close_len < open_len:
        return fence, True
    if after.strip():
        return fence, True
    return None, True


def split_sections(
    text: str, skip_first_lines: int = 0
) -> list[tuple[str, int, int, str]]:
    """Return (title, start_line, end_line, body). Preamble uses empty title.

    Lines up to skip_first_lines (e.g. a frontmatter block) are excluded from
    every section body, while line numbers stay relative to the original file.
    """
    lines = text.splitlines()
    sections: list[tuple[str, int, int, list[str]]] = []
    cur_title = ""
    cur_start = 1
    cur_lines: list[str] = []
    fence: tuple[str, int] | None = None

    def flush(end_line: int) -> None:
        nonlocal cur_title, cur_start, cur_lines
        if cur_lines:
            sections.append((cur_title, cur_start, end_line, cur_lines))
        cur_lines = []

    for i, line in enumerate(lines, start=1):
        if i <= skip_first_lines:
            cur_start = i + 1
            continue
        inside_before = fence is not None
        fence, inside = _in_code_fence(line, fence)
        if (
            not inside_before
            and fence is None
            and line.startswith("## ")
        ):
            if cur_lines:
                flush(i - 1)
            cur_title = line[3:].strip()
            cur_start = i
            cur_lines = [line]
        else:
            cur_lines.append(line)

    if cur_lines:
        flush(len(lines))

    out: list[tuple[str, int, int, str]] = []
    for title, start, end, body_lines in sections:
        if body_lines and body_lines[0].startswith("## "):
            heading_text = body_lines[0][3:].strip()
            body_only = "\n".join(body_lines[1:])
            if not heading_text and not body_only.strip():
                continue
        body = "\n".join(body_lines)
        if body.strip():
            out.append((title, start, end, body))
    return out


def _strip_inline_yaml_comment(value: str) -> str:
    in_s: str | None = None
    i = 0
    while i < len(value):
        ch = value[i]
        if in_s:
            if ch == in_s:
                if in_s == '"' and _fm_char_is_escaped(value, i):
                    i += 1
                    continue
                in_s = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_s = ch
            i += 1
            continue
        if ch == "#" and (i == 0 or value[i - 1].isspace()):
            return value[:i].rstrip()
        i += 1
    return value


def _fm_char_is_escaped(s: str, i: int) -> bool:
    bs = 0
    j = i - 1
    while j >= 0 and s[j] == "\\":
        bs += 1
        j -= 1
    return bs % 2 == 1


def _flow_array_has_unquoted_brackets(inner: str) -> bool:
    in_s: str | None = None
    i = 0
    while i < len(inner):
        ch = inner[i]
        if in_s:
            if ch == in_s:
                if in_s == '"' and _fm_char_is_escaped(inner, i):
                    i += 1
                    continue
                in_s = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_s = ch
            i += 1
            continue
        if ch in "[]":
            return True
        i += 1
    return False


def _split_flow_array_items(inner: str) -> list[str] | None:
    items: list[str] = []
    buf: list[str] = []
    in_s: str | None = None
    i = 0
    while i < len(inner):
        ch = inner[i]
        if in_s:
            buf.append(ch)
            if ch == in_s:
                if in_s == '"' and _fm_char_is_escaped(inner, i):
                    i += 1
                    continue
                in_s = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_s = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ",":
            items.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if in_s is not None:
        return None
    items.append("".join(buf).strip())
    return items


def _parse_flow_array_scalar(value: str) -> Any:
    v = value.strip()
    if not v.startswith("[") or not v.endswith("]"):
        return _parse_scalar(value)
    inner = v[1:-1].strip()
    if inner == "":
        return []
    if _flow_array_has_unquoted_brackets(inner):
        return v
    parts = _split_flow_array_items(inner)
    if parts is None:
        return v
    return [_parse_scalar(p) for p in parts]


def _parse_scalar(value: str) -> Any:
    v = _strip_inline_yaml_comment(value.strip())
    if v.startswith("[") and v.endswith("]"):
        parsed = _parse_flow_array_scalar(v)
        if isinstance(parsed, list):
            return parsed
        return parsed
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
        inner = v[1:-1]
        if v[0] not in inner:
            return inner
    lower = v.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    if re.fullmatch(r"-?\d+\.\d+", v):
        return float(v)
    return v


def _fm_key_value_empty_for_list_accept(val: str) -> bool:
    """Whether a top-level key value is empty for block-list acceptance (strip inline # comments)."""
    v = _strip_inline_yaml_comment(val)
    return not v.strip()


def _fm_leading_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _fm_stripped_is_list_item(stripped: str) -> bool:
    if stripped.startswith("- "):
        return True
    return len(stripped) >= 2 and stripped[0] == "-" and stripped[1] == "\t"


def _fm_list_item_text(stripped: str) -> str:
    """Text after a ``- `` or ``-\t`` list marker."""
    return stripped[2:]


def _read_block_scalar(
    lines: list[str],
    start: int,
    close_idx: int,
    style: str,
    chomp: str | None,
) -> tuple[str, int]:
    indent: int | None = None
    content_lines: list[tuple[int, str]] = []
    j = start
    while j < close_idx:
        line = lines[j]
        if line.strip("\r\n").strip() == "---":
            break
        if not line.strip():
            if content_lines or chomp == "+":
                content_lines.append((0, ""))
            j += 1
            continue
        ind = _fm_leading_indent(line)
        if indent is None:
            if ind <= 0:
                break
            indent = ind
        if ind < indent:
            break
        rel_ind = ind - indent
        content_lines.append((rel_ind, line[indent:]))
        j += 1
    fold = style == ">"
    if fold:
        parts: list[str] = []
        cur: list[str] = []

        def flush_cur() -> None:
            nonlocal cur
            if cur:
                parts.append(" ".join(cur))
                cur = []

        for rel_ind, ln in content_lines:
            if ln == "":
                flush_cur()
                parts.append("")
            elif rel_ind > 0:
                flush_cur()
                parts.append(ln)
            else:
                cur.append(ln.rstrip())
        flush_cur()
        text = "\n".join(parts)
        if chomp == "+" and content_lines:
            trailing = 0
            for _, ln in reversed(content_lines):
                if ln == "":
                    trailing += 1
                else:
                    break
            if trailing:
                text += "\n"
    else:
        plain = [ln for _, ln in content_lines]
        text = "\n".join(plain)
        trailing_blanks = 0
        for ln in reversed(plain):
            if ln == "":
                trailing_blanks += 1
            else:
                break
        if chomp == "+" and trailing_blanks:
            text += "\n"
        elif chomp != "+" and plain and plain[-1] == "":
            while text.endswith("\n\n"):
                text = text[:-1]
    ch = chomp or ""
    if ch == "-":
        text = text.rstrip("\n")
    elif ch == "+":
        if text and not text.endswith("\n"):
            if fold and any(ln for _, ln in content_lines if ln):
                text += "\n"
            elif not fold:
                text += "\n"
    else:
        if not text.strip():
            text = ""
        else:
            text = text.rstrip("\n") + "\n"
    return text, j


def parse_frontmatter_and_body(text: str) -> tuple[dict[str, Any], str, int]:
    """meta, body_after_fm, fm_line_count (lines consumed at file start incl. closing ---)."""
    lines = text.splitlines()
    if not lines:
        return {}, text, 0
    if lines[0].strip("\r\n").strip() != "---":
        return {}, text, 0
    close_idx: int | None = None
    for i in range(1, len(lines)):
        if lines[i].strip("\r\n").strip() == "---":
            close_idx = i
            break
    if close_idx is None:
        return {}, text, 0

    fm_invalid = False
    seen_key = False
    accepts_top_list = False
    valid_list_indent: int | None = None
    meta: dict[str, Any] = {}
    i = 1
    while i < close_idx:
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        stripped = line.lstrip()
        if stripped.startswith("#"):
            i += 1
            continue
        indent = _fm_leading_indent(line)
        if indent > 0:
            if not seen_key:
                fm_invalid = True
                break
            if _fm_stripped_is_list_item(stripped):
                if valid_list_indent is None:
                    valid_list_indent = indent
            elif valid_list_indent != 0:
                accepts_top_list = False
            i += 1
            continue
        if _fm_stripped_is_list_item(stripped):
            fm_invalid = True
            break
        if ":" not in line:
            fm_invalid = True
            break
        k, v = line.split(":", 1)
        k = k.strip()
        if not k:
            fm_invalid = True
            break
        seen_key = True
        accepts_top_list = _fm_key_value_empty_for_list_accept(v)
        valid_list_indent = None
        if _fm_key_value_empty_for_list_accept(v):
            items: list[Any] = []
            list_indent: int | None = None
            j = i + 1
            while j < close_idx:
                nxt = lines[j]
                if not nxt.strip():
                    j += 1
                    continue
                stripped_nxt = nxt.lstrip()
                if stripped_nxt.startswith("#"):
                    j += 1
                    continue
                indent_nxt = _fm_leading_indent(nxt)
                if indent_nxt == 0:
                    if _fm_stripped_is_list_item(stripped_nxt):
                        if list_indent is not None and list_indent != 0:
                            break
                        if list_indent is None:
                            list_indent = 0
                        items.append(_parse_scalar(_fm_list_item_text(stripped_nxt)))
                        j += 1
                        continue
                    break
                if _fm_stripped_is_list_item(stripped_nxt):
                    if list_indent is None:
                        list_indent = indent_nxt
                    if indent_nxt == list_indent:
                        items.append(_parse_scalar(_fm_list_item_text(stripped_nxt)))
                    j += 1
                    continue
                if list_indent is not None:
                    j += 1
                    continue
                break
            meta[k] = items if items else _parse_scalar(v)
            i = j
            continue
        val_clean = _strip_inline_yaml_comment(v).strip()
        block_m = _FM_BLOCK_HEADER.match(val_clean)
        if block_m:
            body_text, j = _read_block_scalar(
                lines,
                i + 1,
                close_idx,
                block_m.group(1),
                block_m.group(2),
            )
            meta[k] = body_text
            i = j
            continue
        meta[k] = _parse_scalar(v)
        i += 1

    if fm_invalid or not seen_key:
        return {}, text, 0
    body = "\n".join(lines[close_idx + 1 :])
    return meta, body, close_idx + 1


def document_title(
    body: str, path: str, meta: dict[str, Any] | None = None
) -> str:
    fence: tuple[str, int] | None = None
    for line in body.splitlines():
        inside_before = fence is not None
        fence, inside = _in_code_fence(line, fence)
        if inside_before or inside:
            continue
        if line.startswith("# "):
            return line[2:].strip()
    if meta:
        name = meta.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    base = os.path.basename(path)
    return _strip_doc_extension(base)


def _source_from_profile_dict(
    name: str,
    root: str,
    profile: str,
    *,
    date_source: str | None = None,
    include_hidden: list[str] | None = None,
    extensions: list[str] | None = None,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    optional: bool = False,
) -> SourceConfig:
    defaults = _profile_defaults(profile)
    ds = date_source if date_source is not None else defaults["date_source"]
    ih = tuple(include_hidden if include_hidden is not None else defaults["include_hidden"])
    ext = tuple(
        e.lower() if e.startswith(".") else f".{e.lower()}"
        for e in (extensions if extensions is not None else defaults["extensions"])
    )
    exc = tuple(exclude if exclude is not None else defaults["exclude"])
    inc = include if include is not None else defaults["include"]
    inc_t = tuple(inc) if inc is not None else None
    cfg_dict = {
        "profile": profile,
        "date_source": ds,
        "include_hidden": list(ih),
        "extensions": list(ext),
        "exclude": list(exc),
    }
    if inc_t is not None:
        cfg_dict["include"] = list(inc_t)
    return SourceConfig(
        name=name,
        root=os.path.realpath(root),
        profile=profile,
        date_source=ds,
        include_hidden=ih,
        extensions=ext,
        include=inc_t,
        exclude=exc,
        optional=optional,
        config_json=json.dumps(cfg_dict, sort_keys=True, ensure_ascii=False),
    )


def _prune_walk_dirs(
    folder: str,
    root: str,
    dirs: list[str],
    src: SourceConfig,
) -> None:
    rel_root = _posix_rel_path(folder, root) if root != folder else ""
    kept: list[str] = []
    for d in sorted(dirs):
        if d in HARD_SKIP_DIR_NAMES:
            continue
        sub = os.path.join(root, d)
        if os.path.islink(sub):
            continue
        rel = f"{rel_root}/{d}" if rel_root else d
        parts = rel.split("/")
        top = parts[0]
        if top.startswith("."):
            if top not in src.include_hidden:
                if len(parts) == 1:
                    continue
                if len(parts) > 1:
                    continue
        if len(parts) > 1 and any(p.startswith(".") for p in parts[1:]):
            continue
        excluded = any(_exclude_matches(rel, ex) for ex in src.exclude)
        if not excluded:
            kept.append(d)
    dirs[:] = kept


def _file_allowed(rel_path: str, src: SourceConfig) -> bool:
    for ex in src.exclude:
        if _exclude_matches(rel_path, ex):
            return False
    if src.include is not None:
        if not any(_include_matches(rel_path, p) for p in src.include):
            return False
    name = os.path.basename(rel_path)
    if not _extension_matches(name, list(src.extensions)):
        return False
    return True


def _collect_files_for_source(src: SourceConfig) -> list[str]:
    folder = src.root
    if src.profile == "daily":
        if not os.path.isdir(folder):
            raise MDKBError(f"Source folder not found: {folder}")
        paths: list[str] = []
        for name in sorted(os.listdir(folder)):
            if not DATE_FILE.match(name):
                continue
            p = os.path.join(folder, name)
            if os.path.islink(p):
                continue
            if os.path.isfile(p):
                paths.append(p)
        return paths
    if not os.path.isdir(folder):
        raise MDKBError(f"Source folder not found: {folder}")
    paths = []
    for walk_root, dirs, files in os.walk(folder, topdown=True, followlinks=False):
        _prune_walk_dirs(folder, walk_root, dirs, src)
        for name in sorted(files):
            p = os.path.join(walk_root, name)
            if os.path.islink(p):
                continue
            rel = _posix_rel_path(folder, p)
            if not _file_allowed(rel, src):
                continue
            paths.append(p)
    return paths


def _collect_daily_files(folder: str) -> list[str]:
    src = _source_from_profile_dict("", folder, "daily")
    return _collect_files_for_source(src)


def _collect_generic_files(folder: str) -> list[str]:
    src = _source_from_profile_dict("", folder, "generic")
    return _collect_files_for_source(src)


def _read_file_with_stat(
    path: str, source_root: str
) -> tuple[str, int, int, str]:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        raise
    except OSError as e:
        raise MDKBError(f"Cannot read {path}: {e}") from e
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise MDKBError(f"Not a regular file: {path}")
        data = b""
        while len(data) < st.st_size:
            chunk = os.read(fd, st.st_size - len(data))
            if not chunk:
                break
            data += chunk
        real = os.path.realpath(path)
        root_real = os.path.realpath(source_root)
        try:
            common = os.path.commonpath([real, root_real])
        except ValueError as e:
            raise MDKBError(f"Path escapes source root: {path}") from e
        if common != root_real:
            raise MDKBError(f"Path escapes source root: {path}")
        digest = hashlib.sha256(data).hexdigest()
        text = data.decode("utf-8-sig", errors="replace")
        return text, st.st_mtime_ns, st.st_size, digest
    finally:
        os.close(fd)


def _read_text_file(path: str) -> str:
    text, _, _, _ = _read_file_with_stat(path, os.path.dirname(path) or ".")
    return text


def _init_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        PRAGMA journal_mode = DELETE;
        PRAGMA foreign_keys = ON;
        CREATE TABLE sources (
            id INTEGER PRIMARY KEY,
            name TEXT UNIQUE NOT NULL,
            root TEXT NOT NULL,
            profile TEXT NOT NULL,
            config_json TEXT NOT NULL,
            last_updated_at TEXT
        );
        CREATE TABLE docs (
            id INTEGER PRIMARY KEY,
            source TEXT NOT NULL DEFAULT '',
            path TEXT NOT NULL,
            title TEXT NOT NULL,
            date TEXT,
            meta TEXT,
            mtime_ns INTEGER,
            size INTEGER,
            sha256 TEXT,
            UNIQUE(source, path)
        );
        CREATE TABLE sections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            doc_id INTEGER NOT NULL REFERENCES docs(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            start_line INTEGER NOT NULL,
            end_line INTEGER NOT NULL,
            body TEXT NOT NULL
        );
        CREATE INDEX idx_sections_doc_id ON sections(doc_id);
        CREATE INDEX idx_docs_date ON docs(date);
        CREATE VIRTUAL TABLE sections_fts USING fts5(
            title, body, tokenize='trigram'
        );
        PRAGMA user_version = 2;
        """
    )


def _upsert_source_row(
    con: sqlite3.Connection,
    src: SourceConfig,
    *,
    last_updated_at: str | None = None,
) -> None:
    con.execute(
        """
        INSERT INTO sources(name, root, profile, config_json, last_updated_at)
        VALUES (?,?,?,?,?)
        ON CONFLICT(name) DO UPDATE SET
            root=excluded.root,
            profile=excluded.profile,
            config_json=excluded.config_json,
            last_updated_at=COALESCE(excluded.last_updated_at, sources.last_updated_at)
        """,
        (src.name, src.root, src.profile, src.config_json, last_updated_at),
    )


def _insert_document(
    con: sqlite3.Connection,
    source: str,
    rel_path: str,
    title: str,
    date: str | None,
    meta: dict[str, Any],
    sections: list[tuple[str, int, int, str]],
    *,
    mtime_ns: int | None = None,
    size: int | None = None,
    sha256: str | None = None,
) -> tuple[int, int]:
    meta_json = json.dumps(meta, ensure_ascii=False) if meta else None
    cur = con.execute(
        "INSERT INTO docs(source, path, title, date, meta, mtime_ns, size, sha256) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (source, rel_path, title, date, meta_json, mtime_ns, size, sha256),
    )
    doc_id = cur.lastrowid
    n_secs = 0
    for sec_title, start, end, body in sections:
        cur = con.execute(
            "INSERT INTO sections(doc_id, title, start_line, end_line, body) "
            "VALUES (?,?,?,?,?)",
            (doc_id, sec_title, start, end, body),
        )
        sid = cur.lastrowid
        fts_title = sec_title
        con.execute(
            "INSERT INTO sections_fts(rowid, title, body) VALUES (?,?,?)",
            (sid, fts_title, body),
        )
        n_secs += 1
    return 1, n_secs


def _delete_sections_for_doc(con: sqlite3.Connection, doc_id: int) -> None:
    con.execute(
        "DELETE FROM sections_fts WHERE rowid IN "
        "(SELECT id FROM sections WHERE doc_id = ?)",
        (doc_id,),
    )
    con.execute("DELETE FROM sections WHERE doc_id = ?", (doc_id,))


def _delete_doc_cascade(con: sqlite3.Connection, doc_id: int) -> None:
    _delete_sections_for_doc(con, doc_id)
    con.execute("DELETE FROM docs WHERE id = ?", (doc_id,))


def _parse_file_to_doc(
    path: str,
    folder: str,
    src: SourceConfig,
) -> tuple[str, str, str | None, dict[str, Any], list[tuple[str, int, int, str]], int, int, str]:
    text, mtime_ns, size, digest = _read_file_with_stat(path, folder)
    if src.profile == "daily":
        rel_path = os.path.basename(path)
        daily_base = rel_path
    else:
        rel_path = _posix_rel_path(folder, path)
        daily_base = None
    meta, body, fm_lines = parse_frontmatter_and_body(text)
    title = document_title(
        body, rel_path, meta if src.profile == "claude-memory" else None
    )
    doc_date = _resolve_doc_date(
        src.profile,
        src.date_source,
        rel_path,
        meta,
        daily_basename=daily_base,
    )
    sections = split_sections(text, skip_first_lines=fm_lines)
    return rel_path, title, doc_date, meta, sections, mtime_ns, size, digest


def _build_into_connection(
    con: sqlite3.Connection,
    src: SourceConfig,
    files: list[str],
    *,
    now_iso: str | None = None,
) -> dict[str, Any]:
    if src.profile not in _PROFILES:
        raise MDKBError(f"Unknown profile: {src.profile!r}")

    n_files = 0
    n_secs = 0
    folder = src.root
    ts = now_iso or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    for p in files:
        rel_path, title, doc_date, meta, sections, mtime_ns, size, digest = (
            _parse_file_to_doc(p, folder, src)
        )
        nf, ns = _insert_document(
            con,
            src.name,
            rel_path,
            title,
            doc_date,
            meta,
            sections,
            mtime_ns=mtime_ns,
            size=size,
            sha256=digest,
        )
        n_files += nf
        n_secs += ns

    _upsert_source_row(con, src, last_updated_at=ts)
    return {
        "files": n_files,
        "sections": n_secs,
        "profile": src.profile,
        "source": src.name,
    }


def _atomic_replace_db(
    tmp_path: str, dbpath: str, *, new_db_mode: int | None = 0o600
) -> None:
    db_dir = os.path.dirname(os.path.abspath(dbpath)) or "."
    os.makedirs(db_dir, exist_ok=True)
    if os.path.islink(dbpath):
        raise MDKBError(f"Refusing to replace symlink database: {dbpath}")
    if os.path.exists(dbpath):
        with open(dbpath, "rb") as f:
            if f.read(16) != _SQLITE_MAGIC:
                raise MDKBError(f"Refusing to overwrite non-SQLite file: {dbpath}")
        if new_db_mode is not None:
            mode = new_db_mode
        else:
            mode = os.stat(dbpath).st_mode & 0o777
    else:
        mode = new_db_mode if new_db_mode is not None else 0o600
    os.chmod(tmp_path, mode)
    os.replace(tmp_path, dbpath)
    for suffix in ("-journal", "-wal", "-shm"):
        side = dbpath + suffix
        if os.path.exists(side):
            try:
                os.remove(side)
            except OSError:
                pass


def _full_build_atomic(
    dbpath: str,
    sources: list[SourceConfig],
    *,
    skipped_sources: list[dict[str, str]] | None = None,
    preserve_mode: bool = False,
) -> dict[str, Any]:
    db_dir = os.path.dirname(dbpath) or "."
    os.makedirs(db_dir, exist_ok=True)
    if os.path.exists(dbpath):
        if os.path.islink(dbpath):
            raise MDKBError(f"Refusing to overwrite symlink database: {dbpath}")
        with open(dbpath, "rb") as f:
            if f.read(16) != _SQLITE_MAGIC:
                raise MDKBError(f"Refusing to overwrite non-SQLite file: {dbpath}")
    fd, tmp_path = tempfile.mkstemp(
        prefix=".md-kb.tmp.", suffix=".db", dir=db_dir
    )
    os.close(fd)
    t0 = time.perf_counter()
    try:
        con = _connect_rw(tmp_path)
        try:
            _init_schema(con)
            total_files = 0
            total_secs = 0
            profiles: list[str] = []
            scope: list[str] = []
            for src in sources:
                if not os.path.isdir(src.root):
                    raise MDKBError(f"Source folder not found: {src.root}")
                files = _collect_files_for_source(src)
                out = _build_into_connection(con, src, files)
                total_files += out["files"]
                total_secs += out["sections"]
                profiles.append(src.profile)
                scope.append(src.name)
            con.commit()
        finally:
            con.close()
        new_mode = None if preserve_mode and os.path.exists(dbpath) else 0o600
        _atomic_replace_db(tmp_path, dbpath, new_db_mode=new_mode)
        tmp_path = ""
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        result: dict[str, Any] = {
            "db": dbpath,
            "mode": "full",
            "scope_sources": scope,
            "skipped_sources": skipped_sources or [],
            "added": total_files,
            "updated": 0,
            "deleted": 0,
            "unchanged": 0,
            "files": total_files,
            "sections": total_secs,
            "elapsed_ms": elapsed_ms,
            "bytes": os.path.getsize(dbpath),
        }
        if len(sources) == 1:
            result["profile"] = profiles[0]
        return result
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _resolve_build_args(
    src: str | None,
    db: str | None,
    profile: str | None,
    config: str | Config | None,
) -> tuple[str, list[SourceConfig], list[dict[str, str]]]:
    if config is not None:
        if src is not None or db is not None or profile is not None:
            raise MDKBError(
                "Use either --config or (src, db, --profile), not both"
            )
        cfg = load_config(config) if isinstance(config, str) else config
        skipped: list[dict[str, str]] = []
        active: list[SourceConfig] = []
        for s in cfg.sources:
            if not os.path.isdir(s.root):
                if s.optional:
                    skipped.append({"name": s.name, "reason": "missing_root"})
                    continue
                raise MDKBError(f"Source folder not found: {s.name}")
            active.append(s)
        if not active:
            raise MDKBError("No available sources to build (all optional roots missing)")
        return cfg.db, active, skipped
    if src is None or db is None or profile is None:
        raise MDKBError("build requires src, db, and profile (or --config)")
    if profile not in _PROFILES:
        raise MDKBError(
            f"Unknown profile: {profile!r} "
            f"(use daily, generic, claude-memory, or agent-docs)"
        )
    folder = os.path.abspath(src)
    if not os.path.isdir(folder):
        raise MDKBError(f"Source folder not found: {folder}")
    sc = _source_from_profile_dict("", folder, profile)
    db_out = os.path.abspath(db)
    _validate_db_path(db_out)
    return db_out, [sc], []


def build(
    src: str | None = None,
    db: str | None = None,
    profile: str | None = None,
    *,
    config: str | Config | None = None,
) -> dict[str, Any]:
    _check_fts_trigram()
    dbpath, sources, skipped = _resolve_build_args(src, db, profile, config)
    preserve = os.path.isfile(dbpath) and _read_user_version(dbpath) == SCHEMA_VERSION
    out = _full_build_atomic(
        dbpath, sources, skipped_sources=skipped, preserve_mode=preserve
    )
    if len(sources) == 1 and config is None and profile is not None:
        out["profile"] = sources[0].profile
    return out


def _resolve_sync_sources(
    src: str | None,
    db: str | None,
    profile: str | None,
    config: str | Config | None,
    source_filter: str | None,
) -> tuple[str, Config | None, SourceConfig | None, list[SourceConfig]]:
    if config is not None:
        if src is not None or db is not None or profile is not None:
            raise MDKBError(
                "Use either --config or (src, db, --profile), not both"
            )
        cfg = load_config(config) if isinstance(config, str) else config
        if source_filter is not None:
            match = [s for s in cfg.sources if s.name == source_filter]
            if not match:
                raise MDKBError(f"Unknown source: {source_filter!r}")
            return cfg.db, cfg, None, match
        return cfg.db, cfg, None, list(cfg.sources)
    if source_filter is not None:
        raise MDKBError("--source requires --config")
    if src is None or db is None or profile is None:
        raise MDKBError("sync requires src, db, and profile (or --config)")
    if profile not in _PROFILES:
        raise MDKBError(f"Unknown profile: {profile!r}")
    folder = os.path.abspath(src)
    sc = _source_from_profile_dict("", folder, profile)
    return os.path.abspath(db), None, sc, [sc]


def _source_rows_for_scope(
    con: sqlite3.Connection, names: list[str]
) -> dict[str, sqlite3.Row]:
    if not names:
        return {}
    placeholders = ",".join("?" * len(names))
    rows = con.execute(
        f"SELECT name, config_json, root FROM sources WHERE name IN ({placeholders})",
        names,
    ).fetchall()
    return {r["name"]: r for r in rows}


def _apply_doc_change(
    con: sqlite3.Connection,
    source: str,
    rel_path: str,
    parsed: tuple[str, str, str | None, dict[str, Any], list, int, int, str]
    | None,
    *,
    doc_id: int | None,
    mtime_only: tuple[int, int] | None = None,
) -> None:
    if mtime_only is not None:
        mtime_ns, size = mtime_only
        con.execute(
            "UPDATE docs SET mtime_ns=?, size=? WHERE id=?",
            (mtime_ns, size, doc_id),
        )
        return
    assert parsed is not None
    _, title, doc_date, meta, sections, mtime_ns, size, digest = parsed
    meta_json = json.dumps(meta, ensure_ascii=False) if meta else None
    if doc_id is None:
        _insert_document(
            con,
            source,
            rel_path,
            title,
            doc_date,
            meta,
            sections,
            mtime_ns=mtime_ns,
            size=size,
            sha256=digest,
        )
        return
    _delete_sections_for_doc(con, doc_id)
    cur = con.execute(
        "UPDATE docs SET title=?, date=?, meta=?, mtime_ns=?, size=?, sha256=? "
        "WHERE id=?",
        (title, doc_date, meta_json, mtime_ns, size, digest, doc_id),
    )
    if cur.rowcount == 0:
        raise MDKBError(f"doc disappeared during sync: {source}/{rel_path}")
    for sec_title, start, end, body in sections:
        cur = con.execute(
            "INSERT INTO sections(doc_id, title, start_line, end_line, body) "
            "VALUES (?,?,?,?,?)",
            (doc_id, sec_title, start, end, body),
        )
        sid = cur.lastrowid
        con.execute(
            "INSERT INTO sections_fts(rowid, title, body) VALUES (?,?,?)",
            (sid, sec_title, body),
        )


def _drop_source_cascade(con: sqlite3.Connection, name: str) -> None:
    for row in con.execute(
        "SELECT id FROM docs WHERE source=?", (name,)
    ).fetchall():
        _delete_doc_cascade(con, row["id"])
    con.execute("DELETE FROM sources WHERE name=?", (name,))


def _file_stat_only(path: str) -> tuple[int, int]:
    st = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(st.st_mode):
        raise MDKBError(f"Not a regular file: {path}")
    return st.st_mtime_ns, st.st_size


SyncOp = tuple[str, str, str, Any] | tuple[str, str, str, Any, bool]


def _unpack_sync_op(op: SyncOp) -> tuple[str, str, str, Any, bool]:
    if len(op) >= 5:
        return op[0], op[1], op[2], op[3], bool(op[4])
    return op[0], op[1], op[2], op[3], False


def _sync_busy_error(e: sqlite3.OperationalError) -> MDKBError:
    if "locked" in str(e).lower():
        return MDKBError(f"Database busy during sync: {e}")
    return MDKBError(str(e))


def _diff_one_file_for_sync(
    path: str,
    rel: str,
    src: SourceConfig,
    doc_row: sqlite3.Row | None,
    *,
    force_reparse: bool,
    checksum: bool,
) -> tuple[list[SyncOp], int]:
    ops: list[SyncOp] = []
    if doc_row is None:
        parsed = _parse_file_to_doc(path, src.root, src)
        if force_reparse:
            ops.append(("add", src.name, rel, parsed, True))
        else:
            ops.append(("add", src.name, rel, parsed))
        return ops, 0
    if force_reparse:
        ops.append(
            (
                "upd",
                src.name,
                rel,
                (doc_row["id"], _parse_file_to_doc(path, src.root, src)),
                True,
            )
        )
        return ops, 0
    mtime_ns, size = _file_stat_only(path)
    if doc_row["mtime_ns"] == mtime_ns and doc_row["size"] == size:
        if checksum:
            parsed = _parse_file_to_doc(path, src.root, src)
            if doc_row["sha256"] != parsed[-1]:
                ops.append(("upd", src.name, rel, (doc_row["id"], parsed)))
            else:
                return [], 1
        else:
            return [], 1
        return ops, 0
    parsed = _parse_file_to_doc(path, src.root, src)
    if doc_row["sha256"] == parsed[-1]:
        ops.append(
            (
                "mtime",
                src.name,
                rel,
                (doc_row["id"], (mtime_ns, size)),
            )
        )
        return ops, 1
    ops.append(("upd", src.name, rel, (doc_row["id"], parsed)))
    return ops, 0


def _reconcile_meta_differs(
    con: sqlite3.Connection,
    doc_id: int,
    parsed: tuple[Any, ...],
) -> bool:
    row = con.execute(
        "SELECT title, date FROM docs WHERE id=?", (doc_id,)
    ).fetchone()
    if row is None:
        return True
    new_title, new_date = parsed[1], parsed[2]
    return row["title"] != new_title or row["date"] != new_date


def _reconcile_sync_op(
    con: sqlite3.Connection,
    op: str,
    sname: str,
    rel: str,
    payload: Any,
    *,
    force_reparse: bool = False,
) -> SyncOp | None:
    if op == "add":
        row = con.execute(
            "SELECT id, sha256, mtime_ns, size FROM docs WHERE source=? AND path=?",
            (sname, rel),
        ).fetchone()
        if row is None:
            return (op, sname, rel, payload)
        parsed = payload
        digest = parsed[-1]
        mtime_ns, size = parsed[-3], parsed[-2]
        if row["sha256"] == digest:
            if force_reparse:
                if _reconcile_meta_differs(con, row["id"], parsed):
                    return ("upd", sname, rel, (row["id"], parsed), True)
                if row["mtime_ns"] != mtime_ns or row["size"] != size:
                    return (
                        "mtime",
                        sname,
                        rel,
                        (row["id"], (mtime_ns, size)),
                    )
                return None
            if row["mtime_ns"] != mtime_ns or row["size"] != size:
                return (
                    "mtime",
                    sname,
                    rel,
                    (row["id"], (mtime_ns, size)),
                )
            return None
        return ("upd", sname, rel, (row["id"], parsed))
    if op == "upd":
        doc_id, parsed = payload
        row = con.execute(
            "SELECT id, sha256, mtime_ns, size FROM docs WHERE source=? AND path=?",
            (sname, rel),
        ).fetchone()
        if row is None:
            return ("add", sname, rel, parsed)
        digest = parsed[-1]
        if row["sha256"] == digest:
            mtime_ns, size = parsed[-3], parsed[-2]
            if force_reparse:
                if _reconcile_meta_differs(con, row["id"], parsed):
                    return ("upd", sname, rel, (row["id"], parsed), True)
                if row["mtime_ns"] != mtime_ns or row["size"] != size:
                    return (
                        "mtime",
                        sname,
                        rel,
                        (row["id"], (mtime_ns, size)),
                    )
                return None
            return (
                "mtime",
                sname,
                rel,
                (row["id"], (mtime_ns, size)),
            )
        return ("upd", sname, rel, (row["id"], parsed))
    if op == "del":
        row = con.execute(
            "SELECT id FROM docs WHERE source=? AND path=?",
            (sname, rel),
        ).fetchone()
        if row is None:
            return None
        return ("del", sname, rel, row["id"])
    return (op, sname, rel, payload)


def _plan_incremental_sync(
    dbpath: str,
    active: list[SourceConfig],
    *,
    checksum: bool,
    full_config: Config | None,
    prune_removed_sources: bool,
) -> tuple[list[SyncOp], int, set[tuple[str, str]], list[str], set[str]]:
    unchanged_keys: set[tuple[str, str]] = set()
    pending: list[SyncOp] = []
    sources_meta_dirty: set[str] = set()
    stale: list[str] = []
    con = connect_readonly(dbpath)
    try:
        if prune_removed_sources and full_config is not None:
            allowed = {s.name for s in full_config.sources}
            for row in con.execute("SELECT name FROM sources").fetchall():
                if row["name"] not in allowed:
                    stale.append(row["name"])
        for src in active:
            row = con.execute(
                "SELECT name, config_json, root FROM sources WHERE name=?",
                (src.name,),
            ).fetchone()
            force_reparse = row is None or row["config_json"] != src.config_json
            if row is not None and os.path.realpath(row["root"]) != src.root:
                force_reparse = True
            if (
                row is None
                or row["config_json"] != src.config_json
                or (
                    row is not None
                    and os.path.realpath(row["root"]) != src.root
                )
            ):
                sources_meta_dirty.add(src.name)
            db_docs = {
                r["path"]: r
                for r in con.execute(
                    "SELECT id, path, mtime_ns, size, sha256 FROM docs "
                    "WHERE source=?",
                    (src.name,),
                ).fetchall()
            }
            try:
                for path in _collect_files_for_source(src):
                    if src.profile == "daily":
                        rel = os.path.basename(path)
                    else:
                        rel = _posix_rel_path(src.root, path)
                    doc_row = db_docs.pop(rel, None)
                    try:
                        ops, u = _diff_one_file_for_sync(
                            path,
                            rel,
                            src,
                            doc_row,
                            force_reparse=force_reparse,
                            checksum=checksum,
                        )
                    except FileNotFoundError:
                        if doc_row is not None:
                            pending.append(
                                ("del", src.name, rel, doc_row["id"])
                            )
                        continue
                    if u:
                        unchanged_keys.add((src.name, rel))
                    for op in ops:
                        pending.append(op)
                for doc_row in db_docs.values():
                    pending.append(
                        ("del", src.name, doc_row["path"], doc_row["id"])
                    )
            except MDKBError:
                raise
        for name in stale:
            pending.append(("drop_src", name, "", None))
    finally:
        con.close()
    return pending, len(unchanged_keys), unchanged_keys, stale, sources_meta_dirty


def _apply_packed_sync_op(
    con: sqlite3.Connection,
    op: SyncOp,
    content_sources: set[str],
    content_touched: set[tuple[str, str]],
) -> tuple[int, int, int]:
    """Apply one reconciled op; return (add, upd, del) deltas."""
    kind, sname, rel, payload, _force = _unpack_sync_op(op)
    added = updated = deleted = 0
    if kind == "add":
        _apply_doc_change(con, sname, rel, payload, doc_id=None)
        added = 1
        content_touched.add((sname, rel))
        content_sources.add(sname)
    elif kind == "upd":
        doc_id, parsed = payload
        try:
            _apply_doc_change(con, sname, rel, parsed, doc_id=doc_id)
        except MDKBError as exc:
            if "doc disappeared" not in str(exc):
                raise
            _apply_doc_change(con, sname, rel, parsed, doc_id=None)
        updated = 1
        content_touched.add((sname, rel))
        content_sources.add(sname)
    elif kind == "mtime":
        doc_id, mt = payload
        _apply_doc_change(
            con, sname, rel, None, doc_id=doc_id, mtime_only=mt
        )
    elif kind == "del":
        _delete_doc_cascade(con, payload)
        deleted = 1
        content_touched.add((sname, rel))
        content_sources.add(sname)
    elif kind == "drop_src":
        _drop_source_cascade(con, sname)
        content_sources.add(sname)
    return added, updated, deleted


def _incremental_sync(
    dbpath: str,
    scope_sources: list[SourceConfig],
    *,
    checksum: bool,
    full_config: Config | None,
    prune_removed_sources: bool,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    skipped: list[dict[str, str]] = []
    active: list[SourceConfig] = []
    for src in scope_sources:
        if not os.path.isdir(src.root):
            if src.optional and full_config is not None:
                skipped.append({"name": src.name, "reason": "missing_root"})
                continue
            raise MDKBError(f"Source folder not found: {src.name}")
        active.append(src)
    if not active:
        raise MDKBError("No available sources to sync")

    session_added = session_updated = session_deleted = 0
    session_modified_keys: set[tuple[str, str]] = set()
    content_sources: set[str] = set()
    con: sqlite3.Connection | None = None
    try:
        for attempt in range(3):
            attempt_reconcile_unchanged = 0
            try:
                (
                    pending_ops,
                    _plan_unchanged_n,
                    plan_unchanged_keys,
                    _stale,
                    sources_meta_dirty,
                ) = _plan_incremental_sync(
                    dbpath,
                    active,
                    checksum=checksum,
                    full_config=full_config,
                    prune_removed_sources=prune_removed_sources,
                )
            except sqlite3.OperationalError as e:
                if "locked" in str(e).lower() and attempt < 2:
                    continue
                raise _sync_busy_error(e) from e

            write_needed = bool(pending_ops) or bool(sources_meta_dirty)
            unchanged_out = (
                len(plan_unchanged_keys - session_modified_keys)
                + attempt_reconcile_unchanged
            )

            if not write_needed:
                try:
                    ro = connect_readonly(dbpath)
                    try:
                        files_total = ro.execute(
                            "SELECT COUNT(*) FROM docs"
                        ).fetchone()[0]
                        secs_total = ro.execute(
                            "SELECT COUNT(*) FROM sections"
                        ).fetchone()[0]
                    finally:
                        ro.close()
                except sqlite3.OperationalError as e:
                    if "locked" in str(e).lower() and attempt < 2:
                        continue
                    raise _sync_busy_error(e) from e
                elapsed_ms = int((time.perf_counter() - t0) * 1000)
                return {
                    "db": dbpath,
                    "mode": "incremental",
                    "scope_sources": [s.name for s in active],
                    "skipped_sources": skipped,
                    "added": session_added,
                    "updated": session_updated,
                    "deleted": session_deleted,
                    "unchanged": unchanged_out,
                    "files": files_total,
                    "sections": secs_total,
                    "elapsed_ms": elapsed_ms,
                    "bytes": os.path.getsize(dbpath),
                }

            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
            try:
                con = _connect_rw(dbpath)
            except sqlite3.OperationalError as e:
                if "locked" in str(e).lower() and attempt < 2:
                    continue
                raise _sync_busy_error(e) from e

            try:
                ts = datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
                batch_failed = False
                files_total = secs_total = 0
                if not pending_ops and sources_meta_dirty:
                    meta_txn = False
                    try:
                        con.execute("BEGIN IMMEDIATE")
                        meta_txn = True
                        for src in active:
                            if src.name in sources_meta_dirty:
                                _upsert_source_row(
                                    con, src, last_updated_at=None
                                )
                        files_total = con.execute(
                            "SELECT COUNT(*) FROM docs"
                        ).fetchone()[0]
                        secs_total = con.execute(
                            "SELECT COUNT(*) FROM sections"
                        ).fetchone()[0]
                        con.execute("COMMIT")
                        meta_txn = False
                    except sqlite3.OperationalError as e:
                        if meta_txn:
                            con.execute("ROLLBACK")
                        if "locked" in str(e).lower() and attempt < 2:
                            batch_failed = True
                        else:
                            raise _sync_busy_error(e) from e
                    except Exception:
                        if meta_txn:
                            con.execute("ROLLBACK")
                        raise
                    if batch_failed:
                        continue
                    elapsed_ms = int((time.perf_counter() - t0) * 1000)
                    return {
                        "db": dbpath,
                        "mode": "incremental",
                        "scope_sources": [s.name for s in active],
                        "skipped_sources": skipped,
                        "added": session_added,
                        "updated": session_updated,
                        "deleted": session_deleted,
                        "unchanged": unchanged_out,
                        "files": files_total,
                        "sections": secs_total,
                        "elapsed_ms": elapsed_ms,
                        "bytes": os.path.getsize(dbpath),
                    }
                for i in range(0, len(pending_ops), SYNC_BATCH_SIZE):
                    batch = pending_ops[i : i + SYNC_BATCH_SIZE]
                    txn_open = False
                    try:
                        con.execute("BEGIN IMMEDIATE")
                        txn_open = True
                        reconciled_batch: list[SyncOp] = []
                        for raw in batch:
                            kind, sname, rel, payload, force = _unpack_sync_op(
                                raw
                            )
                            fixed = _reconcile_sync_op(
                                con,
                                kind,
                                sname,
                                rel,
                                payload,
                                force_reparse=force,
                            )
                            if fixed is not None:
                                reconciled_batch.append(fixed)
                                if (
                                    fixed[0] == "mtime"
                                    and kind in ("add", "upd")
                                    and (sname, rel) not in session_modified_keys
                                ):
                                    attempt_reconcile_unchanged += 1
                            elif (
                                kind != "del"
                                and (sname, rel) not in session_modified_keys
                            ):
                                attempt_reconcile_unchanged += 1
                        batch_added = batch_updated = batch_deleted = 0
                        batch_touched: set[tuple[str, str]] = set()
                        batch_content_sources: set[str] = set()
                        for packed in reconciled_batch:
                            kind, sname, rel, _payload, _force = _unpack_sync_op(
                                packed
                            )
                            ba, bu, bd = _apply_packed_sync_op(
                                con,
                                packed,
                                batch_content_sources,
                                batch_touched,
                            )
                            batch_added += ba
                            batch_updated += bu
                            batch_deleted += bd
                        is_last = i + SYNC_BATCH_SIZE >= len(pending_ops)
                        if is_last:
                            upsert_names = (
                                content_sources
                                | batch_content_sources
                                | sources_meta_dirty
                            )
                            for src in active:
                                if src.name in upsert_names:
                                    lu = (
                                        ts
                                        if src.name
                                        in (content_sources | batch_content_sources)
                                        else None
                                    )
                                    _upsert_source_row(
                                        con, src, last_updated_at=lu
                                    )
                        files_total = con.execute(
                            "SELECT COUNT(*) FROM docs"
                        ).fetchone()[0]
                        secs_total = con.execute(
                            "SELECT COUNT(*) FROM sections"
                        ).fetchone()[0]
                        con.execute("COMMIT")
                        txn_open = False
                        session_modified_keys |= batch_touched
                        session_added += batch_added
                        session_updated += batch_updated
                        session_deleted += batch_deleted
                        content_sources |= batch_content_sources
                        unchanged_out = (
                            len(plan_unchanged_keys - session_modified_keys)
                            + attempt_reconcile_unchanged
                        )
                    except sqlite3.OperationalError as e:
                        if txn_open:
                            con.execute("ROLLBACK")
                        if "locked" in str(e).lower() and attempt < 2:
                            batch_failed = True
                            break
                        raise _sync_busy_error(e) from e
                    except sqlite3.IntegrityError as e:
                        if txn_open:
                            con.execute("ROLLBACK")
                        if attempt < 2:
                            batch_failed = True
                            break
                        raise MDKBError(
                            f"Database conflict during sync: {e}"
                        ) from e
                    except Exception:
                        if txn_open:
                            con.execute("ROLLBACK")
                        raise
                if batch_failed:
                    continue
                elapsed_ms = int((time.perf_counter() - t0) * 1000)
                return {
                    "db": dbpath,
                    "mode": "incremental",
                    "scope_sources": [s.name for s in active],
                    "skipped_sources": skipped,
                    "added": session_added,
                    "updated": session_updated,
                    "deleted": session_deleted,
                    "unchanged": unchanged_out,
                    "files": files_total,
                    "sections": secs_total,
                    "elapsed_ms": elapsed_ms,
                    "bytes": os.path.getsize(dbpath),
                }
            except MDKBError:
                raise
        raise MDKBError("Database busy during sync (retries exhausted)")
    finally:
        if con is not None:
            con.close()


def sync(
    src: str | None = None,
    db: str | None = None,
    profile: str | None = None,
    *,
    config: str | Config | None = None,
    source: str | None = None,
    checksum: bool = False,
) -> dict[str, Any]:
    _check_fts_trigram()
    dbpath, cfg, _single, scope_list = _resolve_sync_sources(
        src, db, profile, config, source
    )
    ver = _read_user_version(dbpath) if os.path.isfile(dbpath) else None
    if ver is None:
        if config is not None:
            return build(config=config)
        return build(src, db, profile)
    if ver == 1:
        sources_for_build = scope_list if cfg is None else list(cfg.sources)
        active_b: list[SourceConfig] = []
        skipped_b: list[dict[str, str]] = []
        for s in sources_for_build:
            if not os.path.isdir(s.root):
                if s.optional and cfg is not None:
                    skipped_b.append({"name": s.name, "reason": "missing_root"})
                    continue
                raise MDKBError(f"Source folder not found: {s.root}")
            active_b.append(s)
        if cfg is not None and not active_b:
            raise MDKBError("No available sources to build")
        return _full_build_atomic(
            dbpath, active_b, skipped_sources=skipped_b, preserve_mode=False
        )
    if ver != SCHEMA_VERSION:
        raise MDKBError(
            f"Database schema version is {ver}, expected {SCHEMA_VERSION}. "
            "Run build again to recreate the index."
        )
    return _incremental_sync(
        dbpath,
        scope_list,
        checksum=checksum,
        full_config=cfg,
        prune_removed_sources=cfg is not None and source is None,
    )


def _display_title(sec_title: str) -> str:
    return "(preamble)" if sec_title == "" else sec_title


def _query_terms(query: str) -> list[str]:
    return [t for t in query.split() if t]


def _fts_phrase_and_match(query: str) -> str:
    parts = []
    for term in _query_terms(query):
        escaped = term.replace('"', '""')
        parts.append(f'"{escaped}"')
    return " AND ".join(parts) if parts else '""'


def _needs_like_fallback(query: str, raw: bool) -> bool:
    if raw:
        return False
    terms = _query_terms(query)
    if not terms:
        return True
    return any(len(t) <= 2 for t in terms)


def _search_filters_sql(
    *,
    source: str | None,
    date_from: str | None,
    date_to: str | None,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if source is not None:
        clauses.append("d.source = ?")
        params.append(source)
    if date_from is not None or date_to is not None:
        clauses.append("d.date IS NOT NULL")
        if date_from is not None:
            clauses.append("d.date >= ?")
            params.append(date_from)
        if date_to is not None:
            clauses.append("d.date <= ?")
            params.append(date_to)
    if not clauses:
        return "", []
    return " AND " + " AND ".join(clauses), params


def search(
    db: str,
    query: str,
    limit: int = 10,
    raw: bool = False,
    sort: str = "rank",
    *,
    source: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> list[dict[str, Any]]:
    if limit <= 0:
        raise MDKBError(f"limit must be a positive integer, got {limit}")
    if limit > _SQLITE_INT_MAX:
        raise MDKBError(
            f"limit exceeds SQLite INTEGER maximum ({_SQLITE_INT_MAX}): {limit}"
        )
    if sort not in ("rank", "date"):
        raise MDKBError(f"Invalid sort: {sort!r} (use rank or date)")
    date_from = _validate_search_date("date_from", date_from)
    date_to = _validate_search_date("date_to", date_to)
    if date_from and date_to and date_from > date_to:
        raise MDKBError("date_from must be on or before date_to")
    extra_where, extra_params = _search_filters_sql(
        source=source, date_from=date_from, date_to=date_to
    )
    con = connect_readonly(db)
    try:
        try:
            if raw and not query.strip():
                return []
            if _needs_like_fallback(query, raw):
                return _search_like(
                    con,
                    query,
                    limit,
                    sort,
                    extra_where,
                    extra_params,
                )
            match = query if raw else _fts_phrase_and_match(query)
            order = _order_clause(sort, fts=True)
            sql = f"""
                SELECT s.id, d.date, d.path, s.title, s.start_line, s.end_line,
                       snippet(sections_fts, 1, '<<', '>>', '…', {SNIPPET_TOKENS}) AS snip,
                       s.body, d.source
                FROM sections_fts f
                JOIN sections s ON s.id = f.rowid
                JOIN docs d ON d.id = s.doc_id
                WHERE sections_fts MATCH ?{extra_where}
                {order}
                LIMIT ?
            """
            rows = con.execute(sql, (match, *extra_params, limit)).fetchall()
            return [_row_to_hit(r) for r in rows]
        except sqlite3.Error as e:
            raise MDKBError(f"SQLite error: {e}") from e
    finally:
        con.close()


def _order_clause(sort: str, *, fts: bool) -> str:
    if sort == "date":
        return (
            "ORDER BY (d.date IS NULL), d.date DESC, d.source, d.path, s.start_line"
        )
    if fts:
        return "ORDER BY rank, d.source, d.path, s.start_line"
    return "ORDER BY d.source, d.path, s.start_line"


def _search_like(
    con: sqlite3.Connection,
    query: str,
    limit: int,
    sort: str,
    extra_where: str,
    extra_params: list[Any],
) -> list[dict[str, Any]]:
    terms = _query_terms(query)
    if not terms:
        return []
    clauses = []
    params: list[Any] = []
    for term in terms:
        esc = _escape_like(term)
        pattern = f"%{esc}%"
        clauses.append(
            "(s.title LIKE ? ESCAPE '\\' OR s.body LIKE ? ESCAPE '\\')"
        )
        params.extend([pattern, pattern])
    where = " AND ".join(clauses)
    order = _order_clause(sort, fts=False)
    sql = f"""
        SELECT s.id, d.date, d.path, s.title, s.start_line, s.end_line,
               NULL AS snip, s.body, d.source
        FROM sections s
        JOIN docs d ON d.id = s.doc_id
        WHERE {where}{extra_where}
        {order}
        LIMIT ?
    """
    params.extend(extra_params)
    params.append(limit)
    rows = con.execute(sql, params).fetchall()
    return [_row_to_hit(r, like_terms=terms) for r in rows]


def _row_to_hit(
    row: sqlite3.Row,
    like_terms: list[str] | None = None,
) -> dict[str, Any]:
    body = row["body"] or ""
    snip = (row["snip"] or "").replace("\n", " ")
    if not snip.strip():
        if like_terms:
            lower_body = body.lower()
            for term in like_terms:
                pos = lower_body.find(term.lower())
                if pos >= 0:
                    start = max(0, pos - 40)
                    snip = body[start : start + 120].replace("\n", " ")
                    break
        if not snip.strip():
            snip = body[:120]
    hit: dict[str, Any] = {
        "id": row["id"],
        "date": row["date"],
        "path": row["path"],
        "title": _display_title(row["title"]),
        "start_line": row["start_line"],
        "end_line": row["end_line"],
        "snippet": snip.strip(),
    }
    src_name = row["source"] if "source" in row.keys() else ""
    if src_name:
        hit["source"] = src_name
    return hit


_SQLITE_INT_MAX = 9223372036854775807
_SQLITE_INT_MIN = -9223372036854775808


def _validate_section_id(section_id: int) -> None:
    if section_id < _SQLITE_INT_MIN or section_id > _SQLITE_INT_MAX:
        raise MDKBError(
            f"section_id out of range for SQLite INTEGER: {section_id}"
        )


def get(db: str, section_id: int) -> dict[str, Any] | None:
    _validate_section_id(section_id)
    con = connect_readonly(db)
    try:
        row = con.execute(
            """
            SELECT s.id, s.title, s.start_line, s.end_line, s.body,
                   d.path, d.date, d.title AS doc_title, d.meta, d.source
            FROM sections s
            JOIN docs d ON d.id = s.doc_id
            WHERE s.id = ?
            """,
            (section_id,),
        ).fetchone()
        if not row:
            return None
        meta = json.loads(row["meta"]) if row["meta"] else {}
        out: dict[str, Any] = {
            "id": row["id"],
            "date": row["date"],
            "path": row["path"],
            "doc_title": row["doc_title"],
            "title": _display_title(row["title"]),
            "start_line": row["start_line"],
            "end_line": row["end_line"],
            "body": row["body"],
            "meta": meta,
        }
        if row["source"]:
            out["source"] = row["source"]
        return out
    finally:
        con.close()


def stats(db: str) -> dict[str, Any]:
    con = connect_readonly(db)
    try:
        files = con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
        secs = con.execute("SELECT COUNT(*) FROM sections").fetchone()[0]
        rng = con.execute(
            "SELECT MIN(date), MAX(date) FROM docs WHERE date IS NOT NULL"
        ).fetchone()
        avg_row = con.execute("SELECT AVG(LENGTH(body)) FROM sections").fetchone()[0]
        max_row = con.execute("SELECT MAX(LENGTH(body)) FROM sections").fetchone()[0]
        avg_len = int(avg_row) if avg_row is not None else 0
        max_len = int(max_row) if max_row is not None else 0
        meta_keys = con.execute(
            "SELECT DISTINCT je.key FROM docs, json_each(docs.meta) AS je "
            "WHERE docs.meta IS NOT NULL"
        ).fetchall()
        keys = [r[0] for r in meta_keys]
        sources_out: list[dict[str, Any]] = []
        for srow in con.execute(
            """
            SELECT s.name, s.profile, s.last_updated_at,
                   (SELECT COUNT(*) FROM docs d WHERE d.source = s.name) AS files,
                   (SELECT COUNT(*) FROM sections sec
                    JOIN docs d2 ON d2.id = sec.doc_id
                    WHERE d2.source = s.name) AS sections
            FROM sources s
            ORDER BY s.name
            """
        ).fetchall():
            sources_out.append(
                {
                    "name": srow["name"],
                    "profile": srow["profile"],
                    "files": srow["files"],
                    "sections": srow["sections"],
                    "last_updated_at": srow["last_updated_at"],
                }
            )
        return {
            "files": files,
            "sections": secs,
            "date_min": rng[0],
            "date_max": rng[1],
            "avg_section_chars": avg_len,
            "max_section_chars": max_len,
            "meta_keys": keys,
            "bytes": os.path.getsize(os.path.abspath(db)),
            "sources": sources_out,
        }
    finally:
        con.close()


def _sql_value_for_json(value: Any) -> Any:
    if isinstance(value, bytes):
        return value.hex()
    return value


def cli_sql(db: str, sql: str) -> list[tuple]:
    con = connect_readonly(db)
    try:
        try:
            cur = con.execute(sql)
        except sqlite3.Error as e:
            raise MDKBError(f"SQLite error: {e}") from e
        if cur.description is None:
            return []
        return [tuple(row) for row in cur.fetchall()]
    finally:
        con.close()


class _MDKBArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args: Any, json_errors: bool = False, **kwargs: Any) -> None:
        self._json_errors = json_errors
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> None:
        if self._json_errors:
            _emit_error(message, True)
            raise SystemExit(2)
        super().error(message)


def _make_argument_parser(json_errors: bool) -> type[_MDKBArgumentParser]:
    class _Parser(_MDKBArgumentParser):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault("exit_on_error", False)
            super().__init__(*args, json_errors=json_errors, **kwargs)

    return _Parser


def _plain_date_prefix(date: str | None) -> str:
    return f"{date} | " if date is not None else ""


def _plain_stats_files_line(out: dict[str, Any]) -> str:
    base = f"Files: {out['files']}"
    if out["date_min"] is not None and out["date_max"] is not None:
        return f"{base} ({out['date_min']} .. {out['date_max']})"
    return base


def _create_cli_parser(json_errors: bool) -> _MDKBArgumentParser:
    parser_cls = _make_argument_parser(json_errors)
    parser = parser_cls(
        prog="md-kb",
        description="Index Markdown into SQLite for search → get workflows.",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    sub = parser.add_subparsers(dest="command", required=True, parser_class=parser_cls)

    profiles = ("daily", "generic", "claude-memory", "agent-docs")
    p_build = sub.add_parser("build", help="Rebuild index (full rebuild only)")
    p_build.add_argument("src", nargs="?")
    p_build.add_argument("db", nargs="?")
    p_build.add_argument("--profile", choices=profiles)
    p_build.add_argument("--config")
    p_build.add_argument("--json", action="store_true")

    p_sync = sub.add_parser("sync", help="Incremental index sync")
    p_sync.add_argument("src", nargs="?")
    p_sync.add_argument("db", nargs="?")
    p_sync.add_argument("--profile", choices=profiles)
    p_sync.add_argument("--config")
    p_sync.add_argument("--source")
    p_sync.add_argument("--checksum", action="store_true")
    p_sync.add_argument("--json", action="store_true")

    p_stats = sub.add_parser("stats", help="Show index statistics")
    p_stats.add_argument("db")
    p_stats.add_argument("--json", action="store_true")

    p_search = sub.add_parser(
        "search",
        help="Search sections (default: whitespace-split AND). "
        "Terms starting with '-' must appear after '--' (end of options).",
    )
    p_search.add_argument("db")
    p_search.add_argument("query", nargs="+", metavar="TERM")
    p_search.add_argument("--limit", type=_positive_limit, default=10)
    p_search.add_argument("--raw", action="store_true")
    p_search.add_argument("--sort", choices=("rank", "date"), default="rank")
    p_search.add_argument("--source")
    p_search.add_argument("--date-from")
    p_search.add_argument("--date-to")
    p_search.add_argument("--json", action="store_true")

    p_get = sub.add_parser("get", help="Get one section body by id")
    p_get.add_argument("db")
    p_get.add_argument("section_id", type=int)
    p_get.add_argument("--json", action="store_true")

    p_sql = sub.add_parser("sql", help="Run read-only SQL")
    p_sql.add_argument("db")
    p_sql.add_argument("sql", help="SELECT statement")
    p_sql.add_argument("--json", action="store_true")
    return parser


def _dispatch_cli_command(args: argparse.Namespace) -> None:
    as_json = getattr(args, "json", False)
    if args.command == "build":
        if args.config is not None:
            if args.src or args.db or args.profile:
                raise CLIUsageError(
                    "Use either --config or (src, db, --profile), not both"
                )
            out = build(config=args.config)
        else:
            if not args.src or not args.db or not args.profile:
                raise CLIUsageError(
                    "build requires src, db, and --profile (or --config)"
                )
            out = build(args.src, args.db, args.profile)
        if as_json:
            print(json.dumps(out, ensure_ascii=False))
        else:
            print(
                f"Indexed {out['files']} files / {out['sections']} sections -> "
                f"{out['db']} ({out['bytes'] / 1e6:.1f} MB)"
            )
    elif args.command == "sync":
        if args.config is not None:
            if args.src or args.db or args.profile:
                raise CLIUsageError(
                    "Use either --config or (src, db, --profile), not both"
                )
            out = sync(
                config=args.config,
                source=args.source,
                checksum=args.checksum,
            )
        else:
            if not args.src or not args.db or not args.profile:
                raise CLIUsageError(
                    "sync requires src, db, and --profile (or --config)"
                )
            if args.source is not None:
                raise CLIUsageError("--source requires --config")
            out = sync(
                args.src,
                args.db,
                args.profile,
                checksum=args.checksum,
            )
        if as_json:
            print(json.dumps(out, ensure_ascii=False))
        else:
            print(
                f"Sync {out.get('mode', '?')}: +{out['added']} ~{out['updated']} "
                f"-{out['deleted']} ={out['unchanged']} -> {out['db']}"
            )
    elif args.command == "stats":
        out = stats(args.db)
        if as_json:
            print(json.dumps(out, ensure_ascii=False))
        else:
            print(_plain_stats_files_line(out))
            print(
                f"Sections: {out['sections']} / avg {out['avg_section_chars']} chars / "
                f"max {out['max_section_chars']} chars"
            )
            print(f"DB: {out['bytes'] / 1e6:.1f} MB")
            if out["meta_keys"]:
                print("Frontmatter keys:", ", ".join(out["meta_keys"]))
            srcs = out.get("sources") or []
            if srcs and not (len(srcs) == 1 and srcs[0]["name"] == ""):
                print("Sources:")
                for s in srcs:
                    lu = s.get("last_updated_at") or ""
                    extra = f" updated {lu}" if lu else ""
                    print(
                        f"  {s['name']} ({s['profile']}): "
                        f"{s['files']} files / {s['sections']} sections{extra}"
                    )
    elif args.command == "search":
        q = " ".join(args.query)
        out = search(
            args.db,
            q,
            limit=args.limit,
            raw=args.raw,
            sort=args.sort,
            source=args.source,
            date_from=args.date_from,
            date_to=args.date_to,
        )
        if as_json:
            print(json.dumps(out, ensure_ascii=False))
        else:
            if not out:
                print("(no matches)")
            for hit in out:
                src_pfx = f"[{hit['source']}] " if hit.get("source") else ""
                print(
                    f"#{hit['id']} | {src_pfx}{_plain_date_prefix(hit['date'])}{hit['title']} | "
                    f"{hit['path']}:L{hit['start_line']}-L{hit['end_line']}"
                )
                print(f"    …{hit['snippet']}…")
    elif args.command == "get":
        out = get(args.db, args.section_id)
        if out is None:
            _emit_error(f"No section with id {args.section_id}", as_json)
            raise SystemExit(1)
        if as_json:
            print(json.dumps(out, ensure_ascii=False))
        else:
            src_pfx = f"[{out['source']}] " if out.get("source") else ""
            print(
                f"# {src_pfx}{_plain_date_prefix(out['date'])}{out['title']} | "
                f"{out['path']}:L{out['start_line']}-L{out['end_line']}\n"
            )
            print(out["body"])
    elif args.command == "sql":
        rows = cli_sql(args.db, args.sql)
        if as_json:
            encoded = [
                [_sql_value_for_json(c) for c in row] for row in rows
            ]
            print(json.dumps(encoded, ensure_ascii=False))
        else:
            for row in rows:
                print(" | ".join(str(c) for c in row))


def _positive_limit(value: str) -> int:
    try:
        n = int(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"invalid limit value: {value!r}") from e
    if n <= 0:
        raise argparse.ArgumentTypeError("limit must be a positive integer")
    if n > _SQLITE_INT_MAX:
        raise argparse.ArgumentTypeError(
            f"limit exceeds SQLite INTEGER maximum ({_SQLITE_INT_MAX})"
        )
    return n


def main(argv: list[str] | None = None) -> None:
    argv = argv if argv is not None else sys.argv[1:]
    json_argv = _argv_wants_json(argv)
    try:
        _main_impl(argv, json_argv)
    except SystemExit:
        raise
    except CLIUsageError as e:
        _emit_error(str(e), json_argv)
        raise SystemExit(2) from e
    except MDKBError as e:
        _emit_error(str(e), json_argv)
        raise SystemExit(1) from e
    except sqlite3.Error as e:
        _emit_error(f"SQLite error: {e}", json_argv)
        raise SystemExit(1) from e
    except OSError as e:
        _emit_error(str(e), json_argv)
        raise SystemExit(1) from e
    except Exception as e:
        _emit_error(str(e) or type(e).__name__, json_argv)
        raise SystemExit(1) from e


def _main_impl(argv: list[str], json_argv: bool) -> None:
    _require_sqlite3(as_json=json_argv)
    parser = _create_cli_parser(json_argv)
    try:
        args = parser.parse_args(argv)
    except argparse.ArgumentError as e:
        _emit_error(str(e), json_argv)
        raise SystemExit(2) from e
    _dispatch_cli_command(args)


if __name__ == "__main__":
    main()