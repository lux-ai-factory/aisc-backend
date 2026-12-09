"""Pre-filling a qualification from a document somebody already wrote.

The form asks for the same things a technical documentation file already
contains. Rather than retyping them, upload the file: this reads what it can,
proposes values, and the person amends them before saving. Nothing here decides
anything on its own, and nothing is stored: the proposals go back to the form.

The modules in this package are the reading rules: `documents` reads text from
the supported file types, `fields` proposes the form's answers, `risks` reads
risk rows, `picks` reads the VAIR lists, and `merge` combines proposals with what
the form already holds. The data files are `prefill_fields.json` and
`vair_vocab.json`, plus `annexPoints.json` for the 14 Annex IV point ids.

The tests for these modules live in
`aisc_qualification/tests/pilot_prefill/`, and run against this copy:

    uv run --no-project --with pytest --with pypdf --with python-docx \
        python -m pytest aisc_qualification/tests/pilot_prefill -q

The app's own side of it (this form's fields, blocks and rows) is
`aisc_qualification/services/qualification_prefill.py`; the endpoint is
`POST /projects/{pid}/qualification/prefill`.
"""
