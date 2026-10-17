from django.db import migrations, models


class Migration(migrations.Migration):
    """[wave-67 T1] claimed_at — task-receipt stamp (the claim→graph gap is
    the silent window the queue watchdogs need to see)."""

    dependencies = [
        ("scraper", "0046_site_slug_unique"),
    ]

    operations = [
        migrations.AddField(
            model_name="scrapejob",
            name="claimed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
