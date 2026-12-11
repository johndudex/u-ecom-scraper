"""Wave-93.1 — code_writer brief fixes for the yeti reversal class.

RCA (scratch/rca_yeti_dec/): the site-history flip fires and ``_derive_strategy``
returns uc_residential + ``access_recipe.stealth == "uc"`` — but the writer
brief in ``build_code_writer_message`` obeys the probe's MEASURED fingerprint
contract over the flip. Yeti's probe honestly passes a small fingerprint burst,
so ``_fp_method`` starts with ``FINGERPRINT_METHOD_PREFIXES`` and the brief
commands the writer to build curl_cffi ladder fetches ("NOT a browser"),
sabotaging the uc pick. All three yeti prod jobs were ``list_page``, and the
uc contract note (``_cloak_note`` uc arm) is only consumed by the
url_list-flavored ``template_hint`` — the nav/list_page path replaces
``template_hint`` with ``nav_template_hint``, so the writer never saw the
relay / per-page-session / no-http-ladder instructions at all.

W93.1-1 [P0] — recipe precedence in the transport brief: when the UC recipe is
in effect, the fingerprint arm is replaced by the uc transport line and the
"Build every page fetch on src/http_fetch.py" ladder command is suppressed.
Non-uc fingerprints keep today's sentences byte-identical (the 524/revolve
contract, pinned by tests/test_wave28_fingerprint_strategy.py and
tests/test_wave66_fingerprint_exit.py).

W93.1-2 [P0] — uc contract note on the nav/list_page writer path: route
``_cloak_note`` into the section the nav path emits. Phase-2 stays UC;
phase-1 stays plain-HTTP per the note's existing pairing guidance (text
unchanged).
"""

JOB_YETI = "https://www.yeti.com/c/cooler-accessories"


def _yeti_state(input_mode="list_page", site_analysis=None):
    """The exact yeti post-flip shape: the history flip stamped uc into the
    recipe, but ``probe_result`` stays honest — the probe's measured rung is
    the fingerprint burst that passed."""
    return {
        "site_slug": "yeti",
        "url": JOB_YETI,
        "input_mode": input_mode,
        "probe_result": {
            "connectivity": {"method_that_worked": "fingerprint_chrome_residential"},
            "listing_connectivity": {
                "method_that_worked": "fingerprint_chrome_residential",
            },
            "anti_bot": {"detected": False},
        },
        "site_analysis": site_analysis if site_analysis is not None else {},
        "scraper_analysis": {
            "strategy": "http_navigation",
            "scraping_mechanism": "http_navigation",
            "proxy_tier": "residential",
            "method_that_worked": "uc_residential",
            "strategy_source": "site_history",
            "access_recipe": {
                "stealth": "uc",
                "proxy_tier": "residential",
                "discovery_proxy_tier": "residential",
                "needs_browser": True,
                "history": {"source": "site_history", "block_jobs": 5},
            },
        },
        "navigation_analysis": {"rendering_verified": "browser"},
    }


def _brief_text(state):
    from agents.subagents import build_code_writer_message

    msgs = build_code_writer_message(state)
    return "\n".join(str(getattr(m, "content", m)) for m in msgs)


class TestW931_1UcRecipeTransportPrecedence:
    """W93.1-1: the UC recipe outranks the probe's measured fingerprint rung
    in the ACCESS RECIPE transport brief."""

    def test_uc_recipe_replaces_fp_transport(self):
        text = _brief_text(_yeti_state())
        assert (
            "PDP transport: uc_residential (SeleniumBase UC + local auth relay)" in text
        )

    def test_uc_recipe_kills_curl_cffi_ladder_command(self):
        text = _brief_text(_yeti_state())
        assert "Build every page fetch on" not in text
        assert "curl_cffi" not in text

    def test_uc_recipe_never_briefs_fp_method_as_pdp_transport(self):
        text = _brief_text(_yeti_state())
        assert "PDP transport (measured): `fingerprint_chrome_residential`" not in text

    def test_positive_flip_takes_the_same_uc_arm(self):
        state = _yeti_state()
        state["scraper_analysis"]["strategy_source"] = "site_history_positive"
        text = _brief_text(state)
        assert (
            "PDP transport: uc_residential (SeleniumBase UC + local auth relay)" in text
        )
        assert "Build every page fetch on" not in text

    def test_uc_stealth_alone_takes_the_uc_arm(self):
        state = _yeti_state()
        state["scraper_analysis"].pop("strategy_source")
        text = _brief_text(state)
        assert (
            "PDP transport: uc_residential (SeleniumBase UC + local auth relay)" in text
        )
        assert "Build every page fetch on" not in text

    def test_non_uc_fingerprint_brief_stays_byte_identical(self):
        """The 524/revolve contract stands: a plain fingerprint measurement
        with NO uc recipe keeps the curl_cffi ladder sentences verbatim."""
        state = _yeti_state()
        sa = state["scraper_analysis"]
        sa.pop("strategy_source")
        sa["strategy"] = "http_requests"
        sa["scraping_mechanism"] = "http_requests"
        sa["method_that_worked"] = "fingerprint_chrome_none"
        sa["proxy_tier"] = "none"
        sa["access_recipe"] = {
            "stealth": "none",
            "proxy_tier": "none",
            "discovery_proxy_tier": "none",
            "needs_browser": False,
            "fingerprint_profile": "chrome",
        }
        probe = state["probe_result"]
        probe["connectivity"]["method_that_worked"] = "fingerprint_chrome_none"
        probe["listing_connectivity"]["method_that_worked"] = "fingerprint_chrome_none"
        text = _brief_text(state)
        assert "TLS-impersonated HTTP via curl_cffi" in text
        assert "Build every page fetch on" in text
        assert "PDP transport: uc_residential" not in text


class TestW931_2UcContractNoteNavPath:
    """W93.1-2: the uc contract note must reach the nav/list_page writer."""

    def test_uc_contract_note_on_list_page_path(self):
        text = _brief_text(_yeti_state(input_mode="list_page"))
        assert "STEALTH (uc transport)" in text
        assert "SCRAPER_UC_RELAY_PORT" in text
        assert "OWN fresh SeleniumBase" in text
        assert "per-page session rule" in text

    def test_uc_contract_note_on_navigation_path(self):
        text = _brief_text(_yeti_state(input_mode="navigation"))
        assert "STEALTH (uc transport)" in text
        assert "SCRAPER_UC_RELAY_PORT" in text

    def test_nav_pairing_guidance_not_weakened(self):
        """Phase-2 stays UC; phase-1 stays plain-HTTP — the note's existing
        pairing guidance must survive verbatim on the nav path."""
        text = _brief_text(_yeti_state(input_mode="list_page"))
        assert "pair a plain-HTTP phase-1" in text
        assert "UC phase-2" in text
        assert "Do NOT build a src.http_fetch ladder" in text

    def test_uc_nav_path_carries_no_conflicting_cloak_directive(self):
        """wave-91 BLOCKER-1 shape on the nav arm: a uc-flavored pick with
        anti-bot evidence must not also receive the cloak playbook ("do NOT
        import playwright", "stealth: cloak") — the two briefs are exact
        opposites and the uc contract must govern."""
        state = _yeti_state(
            input_mode="list_page",
            site_analysis={"anti_bot": {"detected": True}},
        )
        text = _brief_text(state)
        assert "STEALTH (uc transport)" in text
        assert "STEALTH_BROWSER" not in text
        assert 'stealth: "cloak"' not in text

    def test_url_list_uc_note_still_fires(self):
        """The url_list-flavored branch (no navigation artifacts → the
        template_hint at the ``_cloak_note`` consumption site survives)
        already consumes the note — regression guard. Today the note only
        survives there because the nav overwrite at the ``navigation_section``
        assembly never runs."""
        state = _yeti_state(input_mode="url_list")
        state.pop("navigation_analysis")
        text = _brief_text(state)
        assert "STEALTH (uc transport)" in text
