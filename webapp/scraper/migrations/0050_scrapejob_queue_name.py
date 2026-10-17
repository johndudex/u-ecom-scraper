from django.db import migrations, models


class Migration(migrations.Migration):
    """[wave-67 Q3] Broker-queue stamp for the micro-lane consumer guard.

    The watchdog's micro-stranded rescue needs to know which queue a
    PENDING row's task was published to; the stamp rides the same atomic
    update as celery_task_id so the "never dispatched" invariants stay
    intact.
    """

    dependencies = [
        ("scraper", "0049_wave67_q4_parked_status"),
    ]

    operations = [
        migrations.AddField(
            model_name="scrapejob",
            name="queue_name",
            field=models.CharField(blank=True, default="", max_length=32),
        ),
    ]
