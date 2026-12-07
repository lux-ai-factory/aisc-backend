"""One URL source (ADR 0018): merge the ``http`` bytes source into ``url``.

``http`` (a URL + optional token) and ``url`` (a URL + optional credential) are
the same source; the merged ``url`` source yields **both** bytes (a reader fetches
them) and an address (a translator connects). A data component's origin therefore
becomes ``source="url"``; its ``source_config`` is unchanged (both used
``{"url": ...}``), so only the ``source`` value moves. Endpoints already use
``source="url"`` (0050).
"""
from django.db import migrations


def _http_to_url(apps, schema_editor):
    AIComponent = apps.get_model("aisc_backend", "AIComponent")
    AIComponent.objects.filter(
        component_type__in=("dataset", "model"), source="http"
    ).update(source="url")


def _restore(apps, schema_editor):
    AIComponent = apps.get_model("aisc_backend", "AIComponent")
    AIComponent.objects.filter(
        component_type__in=("dataset", "model"), source="url"
    ).update(source="http")


class Migration(migrations.Migration):

    dependencies = [
        ("aisc_backend", "0050_endpoint_address_source"),
    ]

    operations = [
        migrations.RunPython(_http_to_url, _restore),
    ]
