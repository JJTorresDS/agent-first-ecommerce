import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """A listing group's item is a product or a combo."""

    dependencies = [
        ("catalog", "0007_model_meli_category"),
        ("meli", "0033_listing_groups"),
    ]

    operations = [
        migrations.AlterField(
            model_name="listinggroupitem",
            name="product",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name="+",
                to="catalog.masterproduct",
            ),
        ),
        migrations.AddField(
            model_name="listinggroupitem",
            name="combo",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name="+",
                to="catalog.combo",
            ),
        ),
        migrations.AddConstraint(
            model_name="listinggroupitem",
            constraint=models.UniqueConstraint(fields=("group", "combo"), name="uniq_meli_group_combo"),
        ),
        migrations.AddConstraint(
            model_name="listinggroupitem",
            constraint=models.CheckConstraint(
                condition=models.Q(("combo__isnull", True), ("product__isnull", False))
                | models.Q(("combo__isnull", False), ("product__isnull", True)),
                name="meli_group_item_product_or_combo",
            ),
        ),
    ]
