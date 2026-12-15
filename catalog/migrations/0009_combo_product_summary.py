from django.db import migrations, models


class Migration(migrations.Migration):
    """A combo's product summary: one bullet per product, added after the description in new listings."""

    dependencies = [
        ("catalog", "0008_combo_images"),
    ]

    operations = [
        migrations.AddField(
            model_name="combo",
            name="product_summary",
            field=models.TextField(
                blank=True,
                help_text="One bullet per product in the kit, from its own description. New listings add it after the description.",
            ),
        ),
    ]
