"""Drop the ``resource`` component type (ADR 0012).

A generic reference is not a component kind: it is a data-adapter concern. The
plugin-shipped ``remote`` adapter reads a reference descriptor (``format``
``hf``/``url``, the descriptor in ``json_value``) and produces the value the slot
accepts, so a model/dataset component covers what ``resource`` used to.

Existing ``resource`` rows carry no file and no adapter; delete them (and any
evaluation inputs that still reference them, which are PROTECTed) so the choices
change applies cleanly. A standard installation has none.
"""
from django.db import migrations, models


def _drop_resource_components(apps, schema_editor):
    AIComponent = apps.get_model("aisc_backend", "AIComponent")
    resource = AIComponent.objects.filter(component_type="resource")
    try:
        EvaluationInput = apps.get_model("aisc_evaluation", "EvaluationInput")
    except LookupError:  # pragma: no cover - evaluation app always installed here
        EvaluationInput = None
    if EvaluationInput is not None:
        EvaluationInput.objects.filter(component__in=resource).delete()
    resource.delete()


def _restore(apps, schema_editor):
    # No-op: a deleted resource row cannot be reconstructed.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("aisc_backend", "0046_clear_removed_adapter_ids"),
    ]

    operations = [
        migrations.RunPython(_drop_resource_components, _restore),
        migrations.AlterField(
            model_name="aicomponent",
            name="component_type",
            field=models.CharField(
                choices=[
                    ("dataset", "Dataset"),
                    ("model", "Model / file-backed artifact"),
                    ("datashape", "DataShape (derived from a dataset)"),
                    ("endpoint", "Endpoint"),
                ],
                default="model",
                max_length=50,
            ),
        ),
    ]
