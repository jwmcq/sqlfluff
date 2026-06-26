"""Tests for the dataform templater."""

import pytest

from sqlfluff.core import FluffConfig, Linter
from sqlfluff.core.templaters import DataformTemplater


@pytest.mark.parametrize(
    "in_str, expected",
    [
        # Nothing to strip — body passes through unchanged.
        (
            "SELECT a FROM b\n",
            "SELECT a FROM b\n",
        ),
        # Leading config block is removed, along with trailing blank lines.
        (
            'config {\n  type: "table"\n}\n\nSELECT a FROM b\n',
            "SELECT a FROM b\n",
        ),
        # js / pre_operations / post_operations are all removed.
        (
            "js { const x = 1; }\n\n"
            "pre_operations { GRANT SELECT ON x TO `g` }\n\n"
            "SELECT a FROM b\n\n"
            "post_operations { GRANT SELECT ON x TO `g` }\n",
            "SELECT a FROM b\n\n",
        ),
        # Nested braces and braces inside strings don't confuse block matching.
        (
            'config {\n  opts: { nested: "}" }\n}\nSELECT a FROM b\n',
            "SELECT a FROM b\n",
        ),
        # Inline refs become placeholder identifiers, numbered in order.
        (
            'SELECT a FROM ${ref("x")} JOIN ${ref("y")}\n',
            "SELECT a FROM _df_ref_0 JOIN _df_ref_1\n",
        ),
        # Object-form refs (with inner braces and strings) are handled.
        (
            'SELECT a FROM ${ref({schema: "s", name: "n}"})}\n',
            "SELECT a FROM _df_ref_0\n",
        ),
        # Refs inside string literals are still replaced (Dataform interpolates
        # them) and remain valid strings.
        (
            "SELECT '${self()}' AS x\n",
            "SELECT '_df_ref_0' AS x\n",
        ),
        # Refs inside a stripped block are not separately counted.
        (
            'config { schema: ${dataform.projectConfig.defaultSchema} }\n'
            'SELECT ${ref("x")} AS a\n',
            "SELECT _df_ref_0 AS a\n",
        ),
    ],
)
def test__templater_dataform_output(in_str, expected):
    """The templated output strips blocks and replaces inline references."""
    templater = DataformTemplater()
    templated_file, violations = templater.process(in_str=in_str, fname="test.sqlx")
    assert not violations
    assert str(templated_file) == expected


def test__templater_dataform_source_roundtrips():
    """The raw slices always reconstruct the original source exactly."""
    in_str = (
        'config {\n  type: "table"\n}\n\n'
        'js { const x = "}"; }\n\n'
        'SELECT ${ref("t")}.a, b FROM x WHERE y = \'${self()}\'\n'
    )
    templater = DataformTemplater()
    templated_file, violations = templater.process(in_str=in_str, fname="test.sqlx")
    assert not violations
    assert "".join(rs.raw for rs in templated_file.raw_sliced) == in_str


def test__templater_dataform_slices():
    """The slice mapping correctly distinguishes literal and templated spans."""
    in_str = 'config {\n  type: "table"\n}\nSELECT ${ref("x")} AS a\n'
    templater = DataformTemplater()
    templated_file, _ = templater.process(in_str=in_str, fname="test.sqlx")

    slice_types = [
        (s.slice_type, in_str[s.source_slice]) for s in templated_file.sliced_file
    ]
    # The config block (plus its trailing newline) is a templated span that
    # renders to nothing; the ref is a templated span that renders to a
    # placeholder; the surrounding SQL is literal.
    assert ("templated", 'config {\n  type: "table"\n}\n') in slice_types
    assert ("templated", '${ref("x")}') in slice_types
    assert ("literal", "SELECT ") in slice_types

    # The block contributes nothing to the templated output, and the ref's
    # templated text is the placeholder.
    for s in templated_file.sliced_file:
        rendered = str(templated_file)[s.templated_slice]
        if in_str[s.source_slice].startswith("config"):
            assert rendered == ""
        if in_str[s.source_slice] == '${ref("x")}':
            assert rendered == "_df_ref_0"


def test__templater_dataform_unbalanced_braces():
    """An unterminated block is reported as a violation rather than crashing."""
    in_str = 'config {\n  type: "table"\nSELECT a FROM b\n'
    templater = DataformTemplater()
    _, violations = templater.process(in_str=in_str, fname="test.sqlx")
    assert len(violations) == 1
    assert "closing brace" in violations[0].desc()


def test__templater_dataform_fix_roundtrip():
    """sqlfluff fix reformats the body while preserving blocks and refs.

    This is the core requirement: the fixed output must remain a valid `.sqlx`
    file with the Dataform constructs preserved verbatim.
    """
    in_str = 'config {\n  type: "table"\n}\n\nSELECT  ${ref("t")}.a,b   FROM x\n'
    config = FluffConfig(
        overrides={"templater": "dataform", "dialect": "bigquery"}
    )
    linter = Linter(config=config)
    result = linter.lint_string(in_str, fix=True)
    fixed, _ = result.fix_string()

    # Dataform constructs are preserved byte-for-byte.
    assert 'config {\n  type: "table"\n}' in fixed
    assert '${ref("t")}' in fixed
    # The SQL body was actually reformatted (extra spaces collapsed).
    assert "SELECT  " not in fixed
    assert "   FROM" not in fixed
