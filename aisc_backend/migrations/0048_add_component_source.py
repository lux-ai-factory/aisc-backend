"""A data component has an origin: add ``AIComponent.source`` (ADR 0013).

A dataset/model is either an **upload** (the stored artifact in ``data``) or a
**remote URL** (the worker downloads ``url`` at run time, with an optional
``secret_key`` bearer token). The origin is independent of the format adapter.

Existing references (the removed ``remote`` adapter, or the old ``hf``/``url``
formats) are converted: ``source=url``, the descriptor's URL moved into ``url``
(a Hugging Face ``repo_id`` + ``filename`` becomes the resolve URL),
``secret_key`` from ``token_env``, ``format`` from the filename/URL extension, and
``adapter``/``adapter_config``/``json_value`` cleared. The running stack has no
such rows, so this is a no-op there.
"""
from django.db import migrations, models


def _extension(value: str) -> str:
    if not value:
        return ""
    path = value.split("?", 1)[0].split("#", 1)[0]
    name = path.rstrip("/").rsplit("/", 1)[-1]
    if "." not in name:
        return ""
    ext = name.rsplit(".", 1)[-1].lower()
    return ext if ext.isalnum() and 1 <= len(ext) <= 32 else ""


def _references_to_url(apps, schema_editor):
    AIComponent = apps.get_model("aisc_backend", "AIComponent")
    qs = AIComponent.objects.filter(
        component_type__in=("dataset", "model"), data="",
    ).filter(
        models.Q(adapter__in=("remote", "hf-onnx", "download-onnx"))
        | models.Q(format__in=("hf", "url"))
    )
    for component in qs:
        descriptor = dict(component.json_value or {}) or dict(component.adapter_config or {})
        url = str(descriptor.get("url") or "")
        repo_id = str(descriptor.get("repo_id") or "")
        filename = str(descriptor.get("filename") or "")
        if not url and repo_id and filename:
            url = f"https://huggingface.co/{repo_id}/resolve/main/{filename}"
        token_env = str(descriptor.get("token_env") or "")
        component.source = "url"
        component.url = url[:500]
        component.format = (_extension(filename) or _extension(url))[:32]
        component.adapter = ""
        component.adapter_config = {}
        component.json_value = {}
        if token_env and not component.secret_key:
            component.secret_key = token_env[:255]
        component.save(
            update_fields=[
                "source", "url", "format", "adapter", "adapter_config",
                "json_value", "secret_key",
            ]
        )


def _restore(apps, schema_editor):
    # No-op: the previous descriptor cannot be reconstructed.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("aisc_backend", "0047_remove_component_resource"),
    ]

    operations = [
        migrations.AddField(
            model_name="aicomponent",
            name="source",
            field=models.CharField(
                choices=[("upload", "Uploaded file"), ("url", "Remote URL")],
                default="upload",
                max_length=16,
            ),
        ),
        migrations.RunPython(_references_to_url, _restore),
    ]
