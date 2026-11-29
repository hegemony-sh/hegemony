# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Attachment-backed option source: options parsed from a CSV-style flow file.

``attachment.csv`` populates a select field from a delimited (CSV/TSV) file
attached to the flow. The field's ``option_source.config`` names the attachment
and the columns to use::

    "option_source": {
        "kind": "attachment.csv",
        "config": {
            "filename": "data/locations.csv",
            "value_column": "code",         # optional; defaults to first column
            "label_column": "datacenter",   # optional; defaults to value_column
            "description_column": "region", # optional
            "delimiter": ",",               # optional; defaults to ","
            "has_header": true               # optional; defaults to true
        }
    }

Cascading (one field filtering another) works by treating every non-reserved
filter key as a **column name**: an ``options_filter`` edge whose relation value
is a column name keeps only the rows whose value in that column equals the
parent field's current value. Options are de-duplicated by value so a column
used as a parent select (e.g. distinct regions) yields clean choices.
"""

from __future__ import annotations

import csv
import io
import logging
from collections import OrderedDict
from typing import Any

from ....schemas import InterfaceOptionItem, OptionSourceManifest
from ..base import OptionSource, OptionSourceFetchResult, RequestContext

logger = logging.getLogger(__name__)

# Reserved filter keys injected by the options endpoint (never treated as CSV
# columns for cascading).
_RESERVED_FILTER_PREFIX = "__"

# Parse limits. Only the first ``MAX_CSV_COLUMNS`` header columns are used,
# and parsing stops once ``_MAX_PARSED_CELLS`` cells have been read (later rows
# are left out). Absent cells in short rows stay absent rather than padded.
MAX_CSV_COLUMNS = 1_000
_MAX_PARSED_CELLS = 500_000

# Parsed-row LRU cache keyed by (content_hash, delimiter, has_header).
# Content-addressed, so entries never go stale. Bounded by entry count and by
# an estimate of the memory the parsed rows take.
_PARSE_CACHE: OrderedDict[tuple[str | None, str, bool], tuple[list[dict[str, str]], list[str]]] = (
    OrderedDict()
)
_PARSE_CACHE_SIZES: dict[tuple[str | None, str, bool], int] = {}
_PARSE_CACHE_MAX = 64
_PARSE_CACHE_MAX_BYTES = 64 * 1024 * 1024
# Rough overhead of a dict entry plus its str object, and of one row dict, for
# the estimate.
_CELL_OVERHEAD_BYTES = 100
_ROW_OVERHEAD_BYTES = 64


def _column_name(value: Any) -> str | None:
    """Return a usable column name from config, or ``None`` for anything else."""
    return value.strip() if isinstance(value, str) and value.strip() else None


def _allowed_filter_values(value: Any) -> set[str] | None:
    """Normalize a cascading filter value to the set of matching cell texts.

    Multi-select parents submit lists, so a filter value may be a scalar or a
    collection; collection values match any element (IN semantics). Returns
    ``None`` when the filter is absent/empty and should be skipped.
    """
    if isinstance(value, (list, tuple, set)):
        allowed = {str(item).strip() for item in value if item not in (None, "")}
        return allowed or None
    if value in (None, ""):
        return None
    return {str(value).strip()}


def coerce_has_header(value: Any) -> bool:
    """Interpret the ``has_header`` config strictly (default True).

    Graph configs are hand-editable JSON, so string forms of false must not be
    truthy. Shared with the validate endpoint's attachment checks.
    """
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "off")
    return value is not False and value != 0


def csv_header_columns(content: str, delimiter: str = ",") -> list[str]:
    """Return the header column names of a CSV text (empty for a blank file).

    Shared with the validate endpoint so authoring-time column checks match
    runtime parsing.
    """
    reader = csv.reader(io.StringIO(content), delimiter=delimiter)
    try:
        return [column.strip() for column in next(reader)[:MAX_CSV_COLUMNS]]
    except StopIteration:
        return []


class AttachmentCsvOptionSource(OptionSource):
    """Serves options parsed from a CSV-style attachment on the flow."""

    kind_id = "attachment.csv"

    def manifest(self) -> OptionSourceManifest:
        """Return the manifest: a "File"-category source supporting cascading and search."""
        return OptionSourceManifest(
            kind=self.kind_id,
            label="File attachment (CSV)",
            category="File",
            supports_cascading=True,
            supports_search=True,
        )

    def validate_config(self, config: dict[str, Any] | None) -> list[str]:
        """Require ``filename``; check ``delimiter`` is one character and column keys are strings.

        Whether the attachment and its columns actually exist is checked by the
        validate endpoint instead — this hook must stay DB-free.
        """
        if not isinstance(config, dict) or not str(config.get("filename") or "").strip():
            return ["attachment.csv needs a configured attachment filename"]
        problems: list[str] = []
        delimiter = config.get("delimiter")
        if delimiter not in (None, "") and (not isinstance(delimiter, str) or len(delimiter) != 1):
            problems.append("delimiter must be a single character")
        for config_key in ("value_column", "label_column", "description_column"):
            value = config.get(config_key)
            if value not in (None, "") and not isinstance(value, str):
                problems.append(f"{config_key} must be a column name (string)")
        return problems

    async def fetch(
        self,
        filters: dict[str, Any],
        search: str | None,
        limit: int,
        context: RequestContext,
    ) -> OptionSourceFetchResult:
        """Serve the parsed, column-filtered attachment rows as options.

        ``search`` is a case-insensitive substring match over label and value;
        ``total``/``truncated`` describe the match count before ``limit`` is
        applied. An unconfigured source or missing flow/DB context yields an
        empty result.
        """
        items = await self._collect_items(filters, context)
        if items is None:
            return OptionSourceFetchResult(options=[], total=0, truncated=False)

        if search:
            q = search.lower()
            items = [i for i in items if q in i.label.lower() or q in i.value.lower()]

        total = len(items)
        return OptionSourceFetchResult(
            options=items[:limit],
            total=total,
            truncated=total > limit,
        )

    async def contains(
        self,
        value: str,
        filters: dict[str, Any],
        context: RequestContext,
    ) -> bool | None:
        """Delegate to :meth:`contains_many` for the single ``value``."""
        return (await self.contains_many([value], filters, context))[value]

    async def contains_many(
        self,
        values: list[str],
        filters: dict[str, Any],
        context: RequestContext,
    ) -> dict[str, bool | None]:
        """Answer membership for all ``values`` from one parse of the attachment.

        Every value maps to ``None`` (unknown) when the source is unconfigured
        or lacks flow/DB context; a missing or empty file fails closed, so
        every value is reported as a non-member.
        """
        items = await self._collect_items(filters, context)
        if items is None:
            # Unconfigured source or no flow/db context — cannot determine.
            return {value: None for value in values}
        # A missing/empty file yields an empty item list: the form offers no
        # options, so no submitted value is a member (fail closed).
        members = {item.value for item in items}
        return {value: value in members for value in values}

    async def _collect_items(
        self,
        filters: dict[str, Any],
        context: RequestContext,
    ) -> list[InterfaceOptionItem] | None:
        """Load, parse, and column-filter the configured attachment.

        Returns the deduplicated option items before search/limit are applied,
        an empty list when the file is missing or has no usable rows, or
        ``None`` when the source is unconfigured / lacks flow context.
        """
        cfg = filters.get("__source_config")
        if not isinstance(cfg, dict):
            return None

        filename = cfg.get("filename")
        if not filename or context.db is None or context.flow_id is None:
            return None

        loaded = await self._load_attachment_content(context, str(filename))
        if loaded is None:
            # Attachment not found: fail soft with no options.
            return []
        content, content_hash = loaded

        delimiter = cfg.get("delimiter") or ","
        if not isinstance(delimiter, str) or len(delimiter) != 1:
            delimiter = ","
        has_header = coerce_has_header(cfg.get("has_header", True))

        rows, columns = self._parse_rows(content, delimiter, has_header, content_hash)

        # Column names come from hand-editable graph JSON: only non-empty
        # strings may reach row.get() (an unhashable value would raise).
        value_column = _column_name(cfg.get("value_column")) or (columns[0] if columns else "0")
        label_column = _column_name(cfg.get("label_column")) or value_column
        description_column = _column_name(cfg.get("description_column"))

        # Column filters (cascading): every non-reserved, non-empty filter is a
        # column-name → allowed-values constraint (lists from multi-select
        # parents match any element).
        column_filters: dict[str, set[str]] = {}
        for key, value in filters.items():
            if key.startswith(_RESERVED_FILTER_PREFIX):
                continue
            allowed = _allowed_filter_values(value)
            if allowed is not None:
                column_filters[key] = allowed

        items: list[InterfaceOptionItem] = []
        seen_values: set[str] = set()
        for row in rows:
            if any(
                str(row.get(col, "")).strip() not in allowed
                for col, allowed in column_filters.items()
            ):
                continue

            raw_value = row.get(value_column)
            if raw_value is None or str(raw_value).strip() == "":
                continue
            value = str(raw_value).strip()
            if value in seen_values:
                continue
            seen_values.add(value)

            label = str(row.get(label_column) or value).strip()
            description = None
            if description_column:
                desc_val = row.get(description_column)
                description = str(desc_val).strip() if desc_val not in (None, "") else None

            items.append(InterfaceOptionItem(value=value, label=label, description=description))

        return items

    async def _load_attachment_content(
        self, context: RequestContext, filename: str
    ) -> tuple[str, str] | None:
        """Read an attachment's text content + hash, version-consistently.

        When ``context.flow_version`` is set, read the immutable per-version
        snapshot (``FlowAttachmentVersion``) so a pinned form resolves against
        its own file; otherwise read the live draft (``FlowAttachment``).
        Returns ``(content, content_hash)`` or ``None`` when absent.
        """
        from sqlalchemy import select

        from ....models import FlowAttachment, FlowAttachmentVersion

        if context.flow_version is not None:
            stmt = select(FlowAttachmentVersion.content, FlowAttachmentVersion.content_hash).where(
                FlowAttachmentVersion.flow_id == context.flow_id,
                FlowAttachmentVersion.version == context.flow_version,
                FlowAttachmentVersion.filename == filename,
            )
        else:
            stmt = select(FlowAttachment.content, FlowAttachment.content_hash).where(
                FlowAttachment.flow_id == context.flow_id,
                FlowAttachment.filename == filename,
            )

        result = await context.db.execute(stmt)
        row = result.first()
        if row is None:
            return None
        return (row[0], row[1])

    @classmethod
    def _parse_rows(
        cls, content: str, delimiter: str, has_header: bool, content_hash: str | None = None
    ) -> tuple[list[dict[str, str]], list[str]]:
        """Parse CSV text into row dicts keyed by column name (or index-string).

        With a header, keys are the header names; without, keys are the
        positional index as a string (``"0"``, ``"1"``, ...). Returns the rows
        and the ordered list of column keys (used to default ``value_column``).

        Results are memoized by ``(content_hash, delimiter, has_header)`` when a
        hash is provided: the cache is content-addressed, so entries can never
        go stale, and the entry cap plus the estimated-size cap bound memory.
        Cached values must be treated as read-only.
        """
        cache_key = (content_hash, delimiter, has_header) if content_hash else None
        if cache_key is not None:
            cached = _PARSE_CACHE.get(cache_key)
            if cached is not None:
                _PARSE_CACHE.move_to_end(cache_key)
                return cached

        parsed = cls._parse_rows_uncached(content, delimiter, has_header)
        if cache_key is not None:
            cells = sum(len(row) for row in parsed[0])
            size = (
                len(content) + cells * _CELL_OVERHEAD_BYTES + len(parsed[0]) * _ROW_OVERHEAD_BYTES
            )
            if size <= _PARSE_CACHE_MAX_BYTES:
                _PARSE_CACHE[cache_key] = parsed
                _PARSE_CACHE_SIZES[cache_key] = size
                while (
                    len(_PARSE_CACHE) > _PARSE_CACHE_MAX
                    or sum(_PARSE_CACHE_SIZES.values()) > _PARSE_CACHE_MAX_BYTES
                ):
                    evicted, _ = _PARSE_CACHE.popitem(last=False)
                    _PARSE_CACHE_SIZES.pop(evicted, None)
        return parsed

    @staticmethod
    def _parse_rows_uncached(
        content: str, delimiter: str, has_header: bool
    ) -> tuple[list[dict[str, str]], list[str]]:
        reader = csv.reader(io.StringIO(content), delimiter=delimiter)
        columns: list[str] | None = None
        if has_header:
            header = next(reader, None)
            columns = [c.strip() for c in (header or [])[:MAX_CSV_COLUMNS]]
            if not columns:
                # No header columns: no row can carry a value.
                return [], []
            if header is not None and len(header) > MAX_CSV_COLUMNS:
                logger.warning(
                    "CSV attachment header has %d columns; using the first %d",
                    len(header),
                    MAX_CSV_COLUMNS,
                )
        rows: list[dict[str, str]] = []
        max_cols = 0
        cells = 0
        for record in reader:
            if not record:
                continue  # blank line
            record = record[:MAX_CSV_COLUMNS]
            cells += len(record)
            if cells > _MAX_PARSED_CELLS:
                logger.warning(
                    "CSV attachment has more than %d cells; ignoring rows from row %d on",
                    _MAX_PARSED_CELLS,
                    len(rows) + 1,
                )
                break
            if columns is not None:
                # zip stops at the shorter side: cells beyond the header are
                # dropped and missing trailing cells stay absent.
                rows.append(dict(zip(columns, record, strict=False)))
            else:
                rows.append({str(i): cell for i, cell in enumerate(record)})
                max_cols = max(max_cols, len(record))
        if columns is None:
            columns = [str(i) for i in range(max_cols)]
        return rows, columns
