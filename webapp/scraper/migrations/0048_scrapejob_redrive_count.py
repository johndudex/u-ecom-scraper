from django.db import migrations, models


class Migration(migrations.Migration):
    """[wave-67 Q5] redrive_count — pre-graph dead-child re-drives spent by
    the stuck-job watchdog (cap 2, then honest FAILED; reset at graph start)."""

    dependencies = [
        ("scraper", "0047_scrapejob_claimed_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="scrapejob",
            name="redrive_count",
            field=models.IntegerField(default=0),
        ),
    ]
