"""Defines the dataform templater.

Dataform ``.sqlx`` files are BigQuery SQL wrapped with Dataform-specific
constructs:

- Named blocks at the top level: ``config { ... }``, ``js { ... }``,
  ``pre_operations { ... }`` and ``post_operations { ... }``.
- Inline JavaScript references, e.g. ``${ref("my_table")}`` or
  ``${self()}``, which may appear anywhere in the SQL body.

For linting we only care about the SQL body. This templater therefore strips
the named blocks and replaces each inline ``${ ... }`` with a placeholder
identifier so that the remaining text parses as BigQuery SQL.

Both the blocks and the ``${ ... }`` references are emitted as *templated*
slices. SQLFluff only applies fixes to *literal* slices and reconstructs
templated slices from the original source, so ``sqlfluff fix`` reformats only
the SQL body while preserving the blocks and references verbatim — producing a
valid ``.sqlx`` file with identical semantics.

Select it via ``.sqlfluff``::

    [sqlfluff]
    templater = dataform
    dialect = bigquery
    sql_file_exts = .sql,.sqlx
"""

import logging
from typing import Optional

import regex

from sqlfluff.core.config import FluffConfig
from sqlfluff.core.errors import SQLTemplaterError
from sqlfluff.core.formatter import FormatterInterface
from sqlfluff.core.helpers.slice import offset_slice
from sqlfluff.core.templaters.base import (
    RawFileSlice,
    RawTemplater,
    TemplatedFile,
    TemplatedFileSlice,
    large_file_check,
)

# Instantiate the templater logger
templater_logger = logging.getLogger("sqlfluff.templater")

# The named, brace-delimited blocks that wrap a Dataform model. They appear at
# the top level (anchored to the start of a line, allowing leading whitespace).
_BLOCK_RE = regex.compile(
    r"(?m)^[ \t]*(?:config|js|pre_operations|post_operations)\b[ \t\r\n]*\{",
    regex.UNICODE,
)

# The start of an inline reference, e.g. ``${ref("x")}``.
_REF_RE = regex.compile(r"\$\{", regex.UNICODE)

# Prefix used for the identifiers that replace inline ``${ ... }`` references.
_REF_PLACEHOLDER_PREFIX = "_df_ref_"


def _skip_string(in_str: str, idx: int) -> int:
    """Return the index just past the string literal starting at ``idx``.

    ``in_str[idx]`` is assumed to be the opening quote (``'``, ``"`` or
    a backtick). Backslash escapes are respected. If the string is
    unterminated the end of the input is returned.
    """
    quote = in_str[idx]
    n = len(in_str)
    i = idx + 1
    while i < n:
        char = in_str[i]
        if char == "\\":
            # Skip the escaped character.
            i += 2
            continue
        if char == quote:
            return i + 1
        i += 1
    return n


def _find_block_end(in_str: str, open_idx: int) -> int:
    """Find the index just past the brace matching the one at ``open_idx``.

    The scan is string- and comment-aware so that braces appearing inside
    JavaScript strings (``'`` / ``"`` / backtick) or comments (``//`` and
    ``/* */``) do not affect the brace depth. Returns ``-1`` if the braces are
    unbalanced.
    """
    n = len(in_str)
    depth = 0
    i = open_idx
    while i < n:
        char = in_str[i]
        if char in "'\"`":
            i = _skip_string(in_str, i)
            continue
        if char == "/" and i + 1 < n and in_str[i + 1] == "/":
            newline = in_str.find("\n", i)
            i = n if newline == -1 else newline
            continue
        if char == "/" and i + 1 < n and in_str[i + 1] == "*":
            close = in_str.find("*/", i + 2)
            i = n if close == -1 else close + 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return -1


class _Replacement:
    """A span of source to replace, with its templated output."""

    __slots__ = ("source_slice", "replacement", "is_ref")

    def __init__(self, source_slice: slice, replacement: str, is_ref: bool) -> None:
        self.source_slice = source_slice
        self.replacement = replacement
        self.is_ref = is_ref


class DataformTemplater(RawTemplater):
    """A templater for Dataform ``.sqlx`` files."""

    name = "dataform"

    def _collect_replacements(
        self, in_str: str
    ) -> tuple[list[_Replacement], list[SQLTemplaterError]]:
        """Find the block and inline-reference spans to strip from ``in_str``."""
        violations: list[SQLTemplaterError] = []
        block_spans: list[tuple[int, int]] = []
        replacements: list[_Replacement] = []

        # 1. Named blocks. Strip the block and any trailing whitespace so the
        #    SQL body doesn't begin with blank lines left behind by a block.
        for match in _BLOCK_RE.finditer(in_str):
            open_idx = match.end() - 1
            end = _find_block_end(in_str, open_idx)
            if end == -1:
                violations.append(
                    SQLTemplaterError(
                        "Unable to find the closing brace for a Dataform block "
                        f"starting at index {match.start()}.",
                    )
                )
                continue
            # Consume trailing whitespace (including newlines) after the block.
            while end < len(in_str) and in_str[end] in " \t\r\n":
                end += 1
            block_spans.append((match.start(), end))
            replacements.append(_Replacement(slice(match.start(), end), "", False))

        # 2. Inline ``${ ... }`` references, ignoring any inside a stripped
        #    block (the whole block is already being removed).
        ref_counter = 0
        for match in _REF_RE.finditer(in_str):
            start = match.start()
            if any(b_start <= start < b_end for b_start, b_end in block_spans):
                continue
            end = _find_block_end(in_str, start + 1)
            if end == -1:
                violations.append(
                    SQLTemplaterError(
                        "Unable to find the closing brace for a Dataform "
                        f"reference starting at index {start}.",
                    )
                )
                continue
            placeholder = f"{_REF_PLACEHOLDER_PREFIX}{ref_counter}"
            ref_counter += 1
            replacements.append(_Replacement(slice(start, end), placeholder, True))

        replacements.sort(key=lambda r: r.source_slice.start)
        return replacements, violations

    @large_file_check
    def process(
        self,
        *,
        in_str: str,
        fname: str,
        config: Optional[FluffConfig] = None,
        formatter: Optional[FormatterInterface] = None,
    ) -> tuple[TemplatedFile, list[SQLTemplaterError]]:
        """Process a Dataform ``.sqlx`` string into a TemplatedFile.

        The named blocks are removed and inline ``${ ... }`` references are
        replaced with placeholder identifiers. Both are recorded as templated
        slices so that the original text is restored on fix.
        """
        replacements, violations = self._collect_replacements(in_str)

        template_slices: list[TemplatedFileSlice] = []
        raw_slices: list[RawFileSlice] = []
        out_str = ""
        last_pos_raw = 0
        last_pos_templated = 0

        for rep in replacements:
            start = rep.source_slice.start
            end = rep.source_slice.stop
            # The literal section before this replacement.
            literal_length = start - last_pos_raw
            template_slices.append(
                TemplatedFileSlice(
                    slice_type="literal",
                    source_slice=slice(last_pos_raw, start),
                    templated_slice=offset_slice(last_pos_templated, literal_length),
                )
            )
            raw_slices.append(
                RawFileSlice(
                    raw=in_str[last_pos_raw:start],
                    slice_type="literal",
                    source_idx=last_pos_raw,
                )
            )
            out_str += in_str[last_pos_raw:start]
            # The replacement itself.
            start_template_pos = last_pos_templated + literal_length
            template_slices.append(
                TemplatedFileSlice(
                    slice_type="templated",
                    source_slice=slice(start, end),
                    templated_slice=offset_slice(
                        start_template_pos, len(rep.replacement)
                    ),
                )
            )
            raw_slices.append(
                RawFileSlice(
                    raw=in_str[start:end],
                    slice_type="templated",
                    source_idx=start,
                    # References sit in real SQL positions, so tag them as
                    # semantically literal to retain overlapping violations.
                    # Blocks are fully ignored and need no tag.
                    tag="literal" if rep.is_ref else None,
                )
            )
            out_str += rep.replacement
            last_pos_raw = end
            last_pos_templated = start_template_pos + len(rep.replacement)

        # The final literal section, if any.
        if len(in_str) > last_pos_raw:
            template_slices.append(
                TemplatedFileSlice(
                    slice_type="literal",
                    source_slice=slice(last_pos_raw, len(in_str)),
                    templated_slice=offset_slice(
                        last_pos_templated, len(in_str) - last_pos_raw
                    ),
                )
            )
            raw_slices.append(
                RawFileSlice(
                    raw=in_str[last_pos_raw:],
                    slice_type="literal",
                    source_idx=last_pos_raw,
                )
            )
            out_str += in_str[last_pos_raw:]

        return (
            TemplatedFile(
                source_str=in_str,
                templated_str=out_str,
                fname=fname,
                sliced_file=template_slices,
                raw_sliced=raw_slices,
            ),
            violations,
        )
