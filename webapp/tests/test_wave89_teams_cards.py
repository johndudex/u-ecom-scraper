"""[wave-89] Pure Adaptive Card builders — dict in, dict out, zero I/O.

Coordinator-validated LIVE (2026-12-05): the owner's webhook is a Power
Automate workflow URL and the envelope below returned HTTP 202. The envelope,
AdaptiveCard 1.4 version, and ``msteams.width == "Full"`` are LOCKED — this
suite pins them so no future edit can silently break either the legacy O365
connector or Power Automate rendering. Cards stay compact (Teams mobile).

Run: docker compose exec -T django bash -lc "cd /app/webapp && pytest tests/test_wave89_teams_cards.py -q"
"""

import json

from scraper.teams_cards import (
    ATTACHMENT_CONTENT_TYPE,
    digest_card,
    fail_heavy,
    health_card,
    maintenance_card,
)

DIGEST_STATS = {
    "created": 10,
    "completed": 5,
    "failed": 5,
    "avg_duration_s": 2520.0,
    "ui": 4,
    "api": 3,
    "mcp": 3,
}


def _facts(card):
    out = []
    for element in card["attachments"][0]["content"]["body"]:
        if element.get("type") == "FactSet":
            out.extend(element["facts"])
    return out


def _fact_values(card):
    return {f["title"]: f["value"] for f in _facts(card)}


def _body(card):
    return card["attachments"][0]["content"]["body"]


def _accent_colors(card):
    return [
        el.get("color")
        for el in _body(card)
        if el.get("color") not in (None, "", "Default")
    ]


def _walk_keys(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _walk_keys(v)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_keys(item)


class TestLockedEnvelope:
    def test_envelope_shape_is_the_coordinator_validated_one(self):
        card = maintenance_card(
            enabled=True,
            actor="jj",
            reason="deploy window",
            when="2026-12-05 13:30 UTC",
        )
        assert card["type"] == "message"
        att = card["attachments"]
        assert len(att) == 1
        assert att[0]["contentType"] == ATTACHMENT_CONTENT_TYPE
        assert ATTACHMENT_CONTENT_TYPE == "application/vnd.microsoft.card.adaptive"
        content = att[0]["content"]
        assert content["type"] == "AdaptiveCard"
        assert content["version"] == "1.4"
        assert content["msteams"] == {"width": "Full"}

    def test_cards_never_carry_a_url_key(self):
        cards = [
            maintenance_card(enabled=True, actor="jj", reason="r", when="t"),
            maintenance_card(enabled=False, actor="jj", reason="", when="t"),
            digest_card(stats=DIGEST_STATS, window_label="24h"),
            health_card(services={}, generated_at="2026-12-05 13:30 UTC"),
        ]
        for card in cards:
            assert "url" not in _walk_keys(card)


class TestMaintenanceCard:
    def test_enabled_card_is_red_and_names_actor_reason(self):
        card = maintenance_card(
            enabled=True,
            actor="jj",
            reason="deploy window",
            when="2026-12-05 13:30 UTC",
        )
        assert "ENABLED" in _body(card)[0]["text"]
        assert _body(card)[0]["color"] == "Attention"
        values = _fact_values(card)
        assert values["Actor"] == "jj"
        assert values["Reason"] == "deploy window"
        assert values["At"] == "2026-12-05 13:30 UTC"

    def test_lifted_card_is_green_with_empty_reason(self):
        card = maintenance_card(
            enabled=False,
            actor="jj",
            reason="",
            when="2026-12-05 14:00 UTC",
        )
        assert "lifted" in _body(card)[0]["text"].lower()
        assert _body(card)[0]["color"] == "Good"
        assert _fact_values(card)["Reason"] == "(none)"


class TestDigestCard:
    def test_fail_heavy_digest_is_red(self):
        card = digest_card(stats=DIGEST_STATS, window_label="24h")
        assert "Attention" in _accent_colors(card)
        values = _fact_values(card)
        assert values["Created"] == "10"
        assert values["Completed"] == "5"
        assert values["Failed"] == "5"
        assert values["UI"] == "4"
        assert values["Partner API"] == "3"
        assert values["MCP (derived)"].startswith("3")
        assert "derived" in values["MCP (derived)"]

    def test_healthy_digest_has_no_red_accent(self):
        card = digest_card(stats={**DIGEST_STATS, "failed": 1}, window_label="24h")
        assert "Attention" not in _accent_colors(card)
        assert _fact_values(card)["Failed"] == "1"

    def test_avg_duration_humanized_minutes(self):
        card = digest_card(stats=DIGEST_STATS, window_label="24h")
        assert _fact_values(card)["Avg duration"] == "42m 0s"


class TestFailHeavy:
    def test_threshold_is_half_of_created(self):
        assert fail_heavy({"failed": 5, "created": 10}) is True
        assert fail_heavy({"failed": 4, "created": 8}) is True
        assert fail_heavy({"failed": 1, "created": 10}) is False
        assert fail_heavy({"failed": 0, "created": 0}) is False

    def test_divide_free_and_total_safe(self):
        # created=0 with failed>0 can't happen in real data but must not crash
        assert fail_heavy({"failed": 2, "created": 0}) is True


def _all_up_services():
    names = [
        "django",
        "postgres",
        "redis",
        "celery_worker",
        "celery_beat",
        "browser_service",
        "file_master",
        "mcp_service",
        "queue",
        "maintenance_lock",
    ]
    return {
        n: {"status": "up", "label": n.replace("_", " ").title()} for n in names
    } | {
        "queue": {
            "status": "up",
            "label": "Task Queue",
            "gauges": {"celery_queue_depth": 0, "oldest_pending_age_s": 42},
        },
        "maintenance_lock": {
            "status": "up",
            "label": "Maintenance Lock",
            "detail": "off (no recorded events)",
        },
    }


class TestHealthCard:
    def test_all_up_card_is_default_colored_with_gauges(self):
        card = health_card(
            services=_all_up_services(), generated_at="2026-12-05 13:00 UTC"
        )
        assert "Attention" not in _accent_colors(card)
        values = _fact_values(card)
        assert values["Django"] == "up"
        assert values["Queue depth"] == "0"
        assert values["Oldest pending"] == "42s"
        assert "off" in values["Maintenance"]

    def test_any_down_service_turns_the_card_red(self):
        services = _all_up_services()
        services["browser_service"]["status"] = "down"
        card = health_card(services=services, generated_at="t")
        assert "Attention" in _accent_colors(card)
        assert _fact_values(card)["Browser Service"] == "down"


class TestCompactness:
    def test_cards_stay_small_for_teams_mobile(self):
        cards = [
            maintenance_card(enabled=True, actor="jj", reason="x" * 200, when="t"),
            digest_card(stats=DIGEST_STATS, window_label="2026-12-04 → 2026-12-05 UTC"),
            health_card(services=_all_up_services(), generated_at="t"),
        ]
        for card in cards:
            assert len(_body(card)) <= 6
            assert len(_facts(card)) <= 16
            assert len(json.dumps(card)) < 4500
