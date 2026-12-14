from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('scraper', '0062_teams_webhook_and_delivery_log'),
    ]

    operations = [
        migrations.AddField(
            model_name='scrapejob',
            name='reuse_consent',
            field=models.BooleanField(default=None, null=True),
        ),
    ]
