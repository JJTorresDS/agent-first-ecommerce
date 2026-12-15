import django.core.validators
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """A combo's pictures, up to 10, like a product's. Combos without rows keep their image_url."""

    dependencies = [
        ("accounts", "0009_organizationapikey"),
        ("catalog", "0007_model_meli_category"),
    ]

    operations = [
        migrations.CreateModel(
            name="ComboImage",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("url", models.URLField(max_length=1024, validators=[django.core.validators.URLValidator(schemes=["http", "https"])])),
                ("position", models.PositiveSmallIntegerField(default=0)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("combo", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="images", to="catalog.combo")),
                ("organization", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="%(app_label)s_%(class)s_set", to="accounts.organization")),
            ],
            options={
                "db_table": "catalog_combo_image",
                "ordering": ["position"],
                "constraints": [models.UniqueConstraint(fields=("combo", "position"), name="uniq_catalog_combo_image_position")],
            },
        ),
    ]
