"""The .docx builders the prefill document tests use.

They are kept here so the document tests do not have to pull in the whole
form-file suite.
"""
import io

import pytest


def docx_bomb(total_mib: int = 51) -> bytes:
    """A real .docx plus one highly compressible member, declaring total_mib MiB unpacked."""
    import zipfile

    docx = pytest.importorskip("docx")
    document = docx.Document()
    document.add_paragraph("Who signs off a model release?")
    base = io.BytesIO()
    document.save(base)
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(base.getvalue())) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            dst.writestr(item, src.read(item.filename))
        dst.writestr("word/media/zeros.bin", b"\0" * (total_mib * 1024 * 1024))
    return out.getvalue()


def small_docx() -> bytes:
    docx = pytest.importorskip("docx")
    document = docx.Document()
    document.add_paragraph("Who audits?")
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


EXPANDS = "this .docx expands to more than {} bytes when unpacked; remove embedded media or split it"
