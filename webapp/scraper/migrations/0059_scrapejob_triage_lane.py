from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("scraper", "0058_mcptoken_enabled_skills"),
    ]

    operations = [
        migrations.AddField(
            model_name="scrapejob",
            name="triage_lane",
            field=models.CharField(
                blank=True,
                choices=[
                    ("1_project", "Project-Only"),
                    ("2_reextract", "Re-Extract"),
                    ("3_patch", "Patch"),
                    ("4_selective", "Selective"),
                    ("5_full", "Full Rebuild"),
                ],
                default="",
                max_length=12,
            ),
        ),
        # [wave-79 A4] The TYPE_TRIAGE_ESCALATION choice rides the same
        # migration: wave-78's unmodifiable drift pin requires triage_lane
        # to be touched by exactly ONE migration file, and choices are
        # serialized (makemigrations demands an AlterField).
        migrations.AlterField(
            model_name="approval",
            name="approval_type",
            field=models.CharField(
                choices=[
                    ("re_scrape", "Re-scrape Confirmation"),
                    ("confidence", "Low Confidence Warning"),
                    ("mechanism", "Scraping Mechanism Choice"),
                    ("field_coverage", "Low Field Coverage"),
                    ("validation", "Validation Retry/Fail"),
                    ("field_confirm", "Field Confirmation"),
                    ("execution", "Execution Approval"),
                    ("skill_update", "Skill File Update"),
                    ("triage_escalation", "Triage Escalation"),
                ],
                max_length=30,
            ),
        ),
    ]
