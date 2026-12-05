from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("scraper", "0060_apikey_admin_read"),
    ]

    operations = [
        # [wave-87b] hard cutover: the wave-86 admin_read flag is gone —
        # cross-user reads derive from the key OWNER's superuser role only
        # (views._wants_all_users / sse gate / gateway admin bit all read
        # the role, never this column).
        migrations.RemoveField(
            model_name="apikey",
            name="admin_read",
        ),
    ]
