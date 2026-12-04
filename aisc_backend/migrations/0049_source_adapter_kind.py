"""A source is an adapter kind (ADR 0014).

The component's origin becomes ``source`` (a **source-adapter** id) plus a
``source_config`` descriptor, composing with a reader (`adapter`/`format`). Widen
``source`` from the fixed ``upload``/``url`` choices and move an existing ``url``
origin to the built-in ``http`` source (``source_config={"url": ...}``); an
``upload`` origin is unchanged. The running stack has no data components with a
``url`` source, so the data step is a no-op there.
"""
from django.db import migrations, models


def _url_to_http(apps, schema_editor):
    AIComponent = apps.get_model("aisc_backend", "AIComponent")
    qs = AIComponent.objects.filter(component_type__in=("dataset", "model"), source="url")
    for component in qs:
        session_config = dict(component.source_config or {})
        if component.url and "url" not in session_config:
            session_config["url"] = component.url
        component.source = "http"
        component.source_config = session_config
        component.url = ""
        component.save(update_fields=["source", "source_config", "url"])


def _restore(apps, schema_editor):
    AIComponent = apps.get_model("aisc_backend", "AIComponent")
    for component in AIComponent.objects.filter(
        component_type__in=("dataset", "model"), source="http"
    ):
        component.url = str((component.source_config or {}).get("url") or "")[:500]
        component.source = "url"
        component.save(update_fields=["source", "url"])


class Migration(migrations.Migration):

    dependencies = [
        ("aisc_backend", "0048_add_component_source"),
    ]

    operations = [
        migrations.AlterField(
            model_name="aicomponent",
            name="source",
            field=models.CharField(blank=True, default="upload", max_length=64),
        ),
        migrations.AddField(
            model_name="aicomponent",
            name="source_config",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.RunPython(_url_to_http, _restore),
    ]
