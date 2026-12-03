"""Clear adapter ids that ADR 0011 removed from the standard library.

A component's stored ``adapter`` may name a built-in that no longer exists
(``jsonl``/``json``/``file`` data adapters, and the plugin examples ``hf-onnx`` /
``download-onnx`` / ``long-csv``). Clear the id so the format-driven auto rule
applies again; map ``long-csv`` to ``csv`` (it read csv and pivoted). The adapter
config is cleared with it, since the replacement adapter's config differs.

``oip`` is NOT cleared: it moved to the sibling ``aisc-plugin-example`` as a custom
adapter with the same id, so stored components still resolve.
"""
from django.db import migrations

#: Removed adapter id -> replacement ("" = let the auto rule pick by format).
_REPLACEMENTS = {
    "jsonl": "",
    "json": "",
    "file": "",
    "hf-onnx": "",
    "download-onnx": "",
    "long-csv": "csv",
}


def _clear_removed_adapters(apps, schema_editor):
    AIComponent = apps.get_model("aisc_backend", "AIComponent")
    for removed, replacement in _REPLACEMENTS.items():
        AIComponent.objects.filter(adapter=removed).update(
            adapter=replacement, adapter_config={}
        )


def _restore(apps, schema_editor):
    # No-op: the previous ids cannot be reconstructed (the config is gone).
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("aisc_backend", "0045_alter_aicomponent_component_type"),
    ]

    operations = [
        migrations.RunPython(_clear_removed_adapters, _restore),
    ]
