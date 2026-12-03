from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("scraper", "0059_scrapejob_triage_lane"),
    ]

    operations = [
        migrations.AddField(
            model_name="apikey",
            name="admin_read",
            field=models.BooleanField(default=False),
        ),
    ]
