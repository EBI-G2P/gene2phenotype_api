import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("gene2phenotype_app", "0026_remove_unused_phenotype_models")]

    operations = [
        migrations.AddField(
            model_name="panel",
            name="parent_panel",
            field=models.ForeignKey(
                blank=True, null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="subpanels", to="gene2phenotype_app.panel",
            ),
        ),
    ]
