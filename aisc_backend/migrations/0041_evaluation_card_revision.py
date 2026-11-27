"""A run records the revision of the AI card it was launched on, beside the card version (system_id).

The card state is the pair (card version, revision): a correction of the card changes the revision and keeps the
version, so the version alone does not say which card a run was launched on. Null on runs launched before this
column existed: they are not backfilled, and say "card revision not recorded". Safe on an existing install: one
empty column.
"""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("aisc_backend", "0040_measurement_dimensions_referenced")]

    operations = [
        migrations.AddField(
            model_name="evaluation",
            name="card_revision",
            field=models.IntegerField(blank=True, null=True, default=None),
        ),
    ]
