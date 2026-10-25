"""Every model row must name its own URL — the "blank = global proxy"
fallback dies (user, 2026-10-25: "there is no default url").

Data first: backfill any blank base_url from LITELLM_BASE_URL (the URL the
blank rows were actually being called at, so wire behavior is unchanged for
the shipped GLM row), and re-mirror agent rows to the now-bare runtime id
(runtime_model dropped its routing prefix). Then base_url becomes required.
"""
from django.conf import settings
from django.db import migrations, models

DEFAULT_PROXY_URL = "https://llm.johnjf.xyz/v1"


def backfill_and_remirror(apps, schema_editor):
    ModelConfig = apps.get_model("scraper", "ModelConfig")
    AgentModelConfig = apps.get_model("scraper", "AgentModelConfig")

    base = str(getattr(settings, "LITELLM_BASE_URL", "") or "").strip()
    base = (base or DEFAULT_PROXY_URL).rstrip("/")
    ModelConfig.objects.filter(base_url="").update(base_url=base)

    # Historical models lack the save() mirror — write the bare id inline.
    for row in AgentModelConfig.objects.filter(model_ref__isnull=False):
        row.model = row.model_ref.model_id
        row.save(update_fields=["model", "updated_at"])


class Migration(migrations.Migration):
    dependencies = [
        ("scraper", "0053_modelconfig_modelcredential_and_more"),
    ]

    operations = [
        migrations.RunPython(backfill_and_remirror, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="modelconfig",
            name="name",
            field=models.CharField(
                help_text="Display name, e.g. GLM 5.3 flash.",
                max_length=100, unique=True,
            ),
        ),
        migrations.AlterField(
            model_name="modelconfig",
            name="model_id",
            field=models.CharField(
                help_text="Exact model id this URL expects, sent verbatim — "
                "e.g. openrouter/z-ai/glm-5.3-flash behind the LiteLLM "
                "proxy, glm-5.3 at Z.AI direct.",
                max_length=200,
            ),
        ),
        migrations.AlterField(
            model_name="modelconfig",
            name="base_url",
            field=models.CharField(
                help_text="REQUIRED — the API URL this model is called at, "
                "e.g. https://llm.johnjf.xyz/v1 or https://api.z.ai/api/"
                "coding/paas/v4. There is no default URL.",
                max_length=300,
            ),
        ),
        migrations.AlterField(
            model_name="modelconfig",
            name="credential",
            field=models.ForeignKey(
                help_text="Optional. Blank → the env LITELLM_API_KEY.",
                null=True, blank=True,
                on_delete=models.SET_NULL,
                related_name="models",
                to="scraper.modelcredential",
            ),
        ),
    ]
