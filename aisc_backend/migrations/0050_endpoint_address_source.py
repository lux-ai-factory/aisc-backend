"""An endpoint is an address source + a translator (ADR 0017).

The endpoint's address moves onto its **source**: ``source="url"`` with
``source_config={"url": <address>}`` (the ``url`` column is kept as a back-compat
mirror). The endpoint adapters (openai/a2a/rest) no longer declare ``url``/
``secret``; the built-in ``url`` source does. The running stack has no endpoint
components, so the data step is a no-op there.
"""
from django.db import migrations


def _endpoint_to_address_source(apps, schema_editor):
    AIComponent = apps.get_model("aisc_backend", "AIComponent")
    for component in AIComponent.objects.filter(component_type="endpoint"):
        config = dict(component.source_config or {})
        if component.url and "url" not in config:
            config["url"] = component.url
        component.source = "url"
        component.source_config = config
        component.save(update_fields=["source", "source_config"])


def _restore(apps, schema_editor):
    AIComponent = apps.get_model("aisc_backend", "AIComponent")
    for component in AIComponent.objects.filter(component_type="endpoint", source="url"):
        component.url = str((component.source_config or {}).get("url") or "")[:500]
        component.source = "upload"
        component.save(update_fields=["url", "source"])


class Migration(migrations.Migration):

    dependencies = [
        ("aisc_backend", "0049_source_adapter_kind"),
    ]

    operations = [
        migrations.RunPython(_endpoint_to_address_source, _restore),
    ]
