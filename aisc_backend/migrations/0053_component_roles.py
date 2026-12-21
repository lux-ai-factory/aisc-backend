# Component roles (ADR 0024): multi-valued role rows replace the system FK split.
import uuid
import django.db.models.deletion
from django.db import migrations, models


def _backfill_roles(apps, schema_editor):
    AIComponent = apps.get_model("aisc_backend", "AIComponent")
    AIComponentRole = apps.get_model("aisc_backend", "AIComponentRole")
    rows = []
    for component in AIComponent.objects.all().iterator():
        role = "assessed" if component.system_id is not None else "tool"
        rows.append(AIComponentRole(
            component_id=component.pk,
            role=role,
            name=role,
            description="",
        ))
    if rows:
        AIComponentRole.objects.bulk_create(rows, ignore_conflicts=True)


def _unbackfill(apps, schema_editor):
    AIComponentRole = apps.get_model("aisc_backend", "AIComponentRole")
    AIComponentRole.objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ('aisc_backend', '0052_system_version_revision'),
    ]

    operations = [
        migrations.CreateModel(
            name='AIComponentRole',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('pid', models.UUIDField(default=uuid.uuid4, editable=False)),
                ('name', models.CharField(max_length=255)),
                ('description', models.CharField(max_length=255)),
                ('role', models.CharField(max_length=64)),
                ('component', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='role_rows', to='aisc_backend.aicomponent')),
            ],
            options={
                'indexes': [models.Index(fields=['role'], name='aisc_comp_role_idx')],
                'constraints': [models.UniqueConstraint(fields=('component', 'role'), name='ai_component_role_component_role_uniq')],
            },
        ),
        migrations.RunPython(_backfill_roles, _unbackfill),
        migrations.RemoveField(
            model_name='aicomponent',
            name='system',
        ),
    ]
