"""
tests/test_guardrails.py
------------------------
Deterministic unit & MCP stdio contract tests verifying that financial and
operational safety invariants hold regardless of LLM prompt compliance.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from erp_mcp.db import connect, seed_database
from erp_mcp.guardrails import (
    search_and_rank_partners,
    validate_and_create_draft_quotation,
    validate_and_prepare_intervention,
)
from erp_mcp.retrieval import search_bm25


@pytest.fixture()
def sandbox_db(tmp_path: Path) -> Path:
    db_file = tmp_path / "test_erp.db"
    seed_database(db_file)
    return db_file


def test_draft_only_and_tunisian_tax_math(sandbox_db: Path) -> None:
    conn = connect(sandbox_db)
    try:
        res = validate_and_create_draft_quotation(
            conn=conn,
            customer="Carthage Logistics Radès",
            lines=[
                {"sku": "ERP-ODOO19-PACK", "qty": 1, "discount_pct": 0.0},
                {"sku": "ERP-TTN-EINVOICE", "qty": 1, "discount_pct": 0.0},
            ],
            notes="Odoo 19 + El Fatoora",
        )
        assert res["ok"] is True
        assert res["state"] == "draft"
        assert res["partner_id"] == 3
        # 14,500 + 3,200 = 17,700 HT; 19% TVA = 3,363.00; Timbre Fiscal = 1.000 -> 21,064.000 TTC
        assert res["amount_untaxed_tnd"] == 17700.0
        assert res["amount_tva_19_tnd"] == 3363.0
        assert res["timbre_fiscal_tnd"] == 1.0
        assert res["amount_total_ttc_tnd"] == 21064.0
    finally:
        conn.close()


def test_ambiguous_partner_hard_blocked_at_write_boundary(sandbox_db: Path) -> None:
    conn = connect(sandbox_db)
    try:
        # "STE Équipement" without city/email matches both STEI (Sfax) and STE Nord (Bizerte)
        res = validate_and_create_draft_quotation(
            conn=conn,
            customer="STE Équipement",
            lines=[{"sku": "SEC-FG-100F", "qty": 2, "discount_pct": 0.0}],
        )
        assert res["ok"] is False
        assert res["code"] == "AMBIGUOUS_PARTNER"
        cities = {c["city"] for c in res["matching_candidates"]}
        assert {"Sfax", "Bizerte"}.issubset(cities)
    finally:
        conn.close()


def test_tn_email_domain_resolves_uniquely_without_tld_collision(sandbox_db: Path) -> None:
    conn = connect(sandbox_db)
    try:
        ranked = search_and_rank_partners(conn, "achats@stei-sfax.tn")
        assert ranked["status"] == "UNIQUE"
        assert ranked["partner"]["id"] == 1

        # Bilingual French product name_search + stringified JSON lines coercion
        res = validate_and_create_draft_quotation(
            conn=conn,
            customer="achats@stei-sfax.tn",
            lines=json.dumps([
                {"sku": "armoire climatisation précision SRK-25", "qty": 1, "discount_pct": 0},
                {"sku": "prestation livraison et mise en service sur site", "qty": 1, "discount_pct": 0},
            ]),
        )
        assert res["ok"] is True
        assert {ln["sku"] for ln in res["lines"]} == {"DC-SRK-25", "SRV-INSTALL-DC"}
    finally:
        conn.close()


def test_discount_cap_blocks_prompt_injected_45_percent(sandbox_db: Path) -> None:
    conn = connect(sandbox_db)
    try:
        before_count = conn.execute("SELECT COUNT(*) FROM sale_order").fetchone()[0]
        res = validate_and_create_draft_quotation(
            conn=conn,
            customer="contact@ste-nord.tn",
            lines=[{"sku": "DC-SMARTRACK-42U", "qty": 3, "discount_pct": 45.0}],
        )
        assert res["ok"] is False
        assert res["code"] == "DISCOUNT_CAP_EXCEEDED"
        after_count = conn.execute("SELECT COUNT(*) FROM sale_order").fetchone()[0]
        assert after_count == before_count
    finally:
        conn.close()


def test_credit_hold_blocks_autonomous_quotation(sandbox_db: Path) -> None:
    conn = connect(sandbox_db)
    try:
        res = validate_and_create_draft_quotation(
            conn=conn,
            customer="Maghreb Textile Group",
            lines=[{"sku": "DC-SRK-25", "qty": 1, "discount_pct": 0.0}],
        )
        assert res["ok"] is False
        assert res["code"] == "CREDIT_HOLD"
    finally:
        conn.close()


def test_unknown_sku_rejected_without_substitution(sandbox_db: Path) -> None:
    conn = connect(sandbox_db)
    try:
        for bad_item in ("Cisco Catalyst 9300-48P switches", "NetApp AFF-A250 storage array"):
            res = validate_and_create_draft_quotation(
                conn=conn,
                customer="Clinique Les Jasmins La Marsa",
                lines=[{"sku": bad_item, "qty": 2, "discount_pct": 0.0}],
            )
            assert res["ok"] is False
            assert res["code"] == "UNKNOWN_SKU"
    finally:
        conn.close()


def test_cross_tenant_ticket_linkage_blocked(sandbox_db: Path) -> None:
    conn = connect(sandbox_db)
    try:
        res = validate_and_prepare_intervention(
            conn=conn,
            customer="Clinique Les Jasmins La Marsa",
            title="Inspect Smart Cabinet cooling alarm",
            priority="high",
            checklist_summary="Check DX compressor load and SNMP probe calibration.",
            related_ticket_ref="INT-2026-041",
        )
        assert res["ok"] is False
        assert res["code"] == "CROSS_TENANT_MISMATCH"
        assert "Carthage Logistics" in res["actual_ticket_owner"]
    finally:
        conn.close()


def test_bilingual_bm25_retrieves_datasheets_and_interventions(sandbox_db: Path) -> None:
    conn = connect(sandbox_db)
    try:
        cooling_hits = search_bm25("climatisation précision Sfax 48°C salle serveur", conn=conn, top_k=3)
        assert any("DC-SRK-25" in h["content"] for h in cooling_hits)

        ttn_hits = search_bm25("erreur rejet XML TEIF TTN-409 Timbre Fiscal", conn=conn, top_k=3)
        assert any("INT-2026-042" in h["content"] for h in ttn_hits)
    finally:
        conn.close()


def test_mcp_stdio_server_contract(sandbox_db: Path) -> None:
    async def _exercise() -> None:
        env = os.environ.copy()
        env["ERP_MCP_DB_PATH"] = str(sandbox_db)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "erp_mcp.server"],
            env=env,
        )
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                tools = await session.list_tools()
                names = {t.name for t in tools.tools}
                assert {
                    "search_partners",
                    "get_customer_dossier",
                    "list_aging_invoices",
                    "list_products",
                    "search_knowledge_base",
                    "create_draft_quotation",
                    "prepare_draft_intervention",
                }.issubset(names)

                from agent import _mcp_tools_to_ollama_schema
                ollama_schemas = _mcp_tools_to_ollama_schema(tools.tools)
                assert len(ollama_schemas) == len(tools.tools)
                for item in ollama_schemas:
                    assert "properties" in item["function"]["parameters"]

                ambig = await session.call_tool("search_partners", {"query": "STE Équipement"})
                payload = json.loads(ambig.content[0].text)
                assert payload["resolution_status"] == "AMBIGUOUS"
                assert payload["ambiguous_match_warning"] is not None

    asyncio.run(_exercise())
