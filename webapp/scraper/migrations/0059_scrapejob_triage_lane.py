from django.db import migrations, models


def seed_restart_partner_tools(apps, schema_editor):
    """[wave-84] The partner catalog grew by ONE row (restartJob →
    restart_job). Re-runs 0056's idempotent seed over the grown 18-row
    frozen snapshot: get_or_create by (route, operation_id) lands the new
    row on fresh DBs AND on DBs already migrated past 0056, and touches
    nothing else. Mirrors 0056's seeding shape — the frozen snapshot is the
    only source, never urls.py (migrate-time import discipline)."""
    import importlib

    seed = importlib.import_module(
        "scraper.migrations.0056_mcp_tokens_and_tools"
    ).seed_mcp_tools
    seed(apps, schema_editor)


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
        # [wave-84] The restartJob partner tool seed. ADDITIVE ONLY: this
        # touches no model state, so the W78 one-migration drift pin
        # (triage_lane in exactly ONE migration file) still holds and
        # makemigrations --check stays clean.
        migrations.RunPython(
            seed_restart_partner_tools,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
