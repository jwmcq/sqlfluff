.. _dataform_templater:

Dataform templater
^^^^^^^^^^^^^^^^^^

`Dataform <https://dataform.co/>`_ models are written in ``.sqlx`` files. These
are SQL files (most commonly BigQuery SQL) wrapped with Dataform-specific
constructs:

- Named, brace-delimited blocks at the top level, such as
  ``config { ... }``, ``js { ... }``, ``pre_operations { ... }`` and
  ``post_operations { ... }``.
- Inline JavaScript references such as ``${ref("my_table")}`` or
  ``${self()}``, which may appear anywhere in the SQL body.

For linting purposes only the SQL body is of interest. The dataform templater
removes the named blocks and replaces each inline ``${ ... }`` reference with a
placeholder identifier, so that the remaining text parses as ordinary SQL.

Both the blocks and the references are tracked as templated sections. Because
SQLFluff only applies fixes to literal (non-templated) sections and restores
templated sections from the original source, running ``sqlfluff fix`` reformats
only the SQL body and leaves the Dataform constructs untouched — the output
remains a valid ``.sqlx`` file with identical semantics.

The dataform templater is enabled in the config using:

.. code-block:: cfg

    [sqlfluff]
    templater = dataform
    dialect = bigquery
    sql_file_exts = .sql,.sqlx

The ``dialect`` should normally be set to ``bigquery`` (the SQL flavour Dataform
compiles to), and ``sql_file_exts`` ensures that ``.sqlx`` files are discovered
when linting a directory.

For example, the following ``.sqlx`` file:

.. code-block:: sql

    config {
      type: "table",
      schema: "analytics"
    }

    SELECT
        ${ref("source_table")}.id,
        col_a
    FROM ${ref("source_table")}

is templated to the following SQL for linting:

.. code-block:: sql



    SELECT
        _df_ref_0.id,
        col_a
    FROM _df_ref_1

.. note::

    The placeholder identifiers used to replace ``${ ... }`` references are bare
    identifiers, so they parse correctly in column and table positions. In
    contexts that require a specific literal type (for example ``LIMIT
    ${...}``), the placeholder may not parse; such cases are not currently
    supported.
