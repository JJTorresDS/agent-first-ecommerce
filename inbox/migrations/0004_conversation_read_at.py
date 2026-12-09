from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("inbox", "0003_conversation_counterpart"),
    ]

    operations = [
        migrations.AddField(
            model_name="conversation",
            name="read_at",
            field=models.DateTimeField(
                blank=True,
                help_text="Marked read in Vimple up to this time. Only the inbox reads it; Mercado Libre is not told.",
                null=True,
            ),
        ),
    ]
