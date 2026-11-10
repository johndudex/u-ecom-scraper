from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("scraper", "0054_remove_global_proxy_fallback"),
    ]

    operations = [
        migrations.AddField(
            model_name="scrapejob",
            name="fields_unavailable",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
