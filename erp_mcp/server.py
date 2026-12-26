"""
erp_mcp/server.py
-----------------
Model Context Protocol (MCP) stdio server (v2 Semantic-Resolution Architecture)
exposing read-only ERP inspection tools, bilingual BM25 datasheet/intervention
retrieval, and guarded draft-only write tools.

Run standalone over stdio:
    python -m erp_mcp.server
"""

from __future__ import annotations

from datetime import date
import json
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer  # mcp >= 2.0
except ImportError:
    from mcp.server.fastmcp import FastMCP as _MCPServer  # mcp 1.x

from erp_mcp.db import REF_TODAY, connect, get_db_path, seed_database
from erp_mcp.guardrails import (
    search_and_rank_partners,
    validate_and_create_draft_quotation,
    validate_and_prepare_intervention,
)
from erp_mcp.retrieval import search_bm25

mcp = _MCPServer("InTech-Odoo19-Local-MCP")


def _ensure_db():
    path = get_db_path()
    if not path.exists():
        seed_database(path)
    return connect(path)


@mcp.tool()
def search_partners(query: str = "", customer: str = "") -> str:
    """Search ERP customers (`res.partner`) by name, acronym, city, or email.
    Flags genuine multi-entity ambiguity (e.g., two companies sharing a similar prefix in different cities).
    """
    effective_query = (query or customer).strip()
    conn = _ensure_db()
    try:
        res = search_and_rank_partners(conn, effective_query)
        payload = {
            "query": effective_query,
            "resolution_status": res["status"],
            "ambiguous_match_warning": (
                "AMBIGUOUS_CUSTOMER: Multiple distinct companies match this name. "
                "Ask the user to confirm city or email before creating any document."
                if res["status"] == "AMBIGUOUS"
                else None
            ),
            "candidates": res["candidates"],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)
    finally:
        conn.close()


@mcp.tool()
def get_customer_dossier(customer: str) -> str:
    """Build a complete pre-call briefing for a customer by name, city, or email
    (e.g., 'Carthage Logistics' or 'achats@stei-sfax.tn'): credit-hold status,
    unpaid/overdue TND invoices, recent quotations, and open or resolved field tickets.
    """
    conn = _ensure_db()
    try:
        p_res = search_and_rank_partners(conn, customer)
        if p_res["status"] == "NONE":
            return json.dumps({"ok": False, "error": f"No customer matching '{customer}' found."})
        if p_res["status"] == "AMBIGUOUS":
            return json.dumps(
                {
                    "ok": False,
                    "status": "AMBIGUOUS_PARTNER",
                    "error": f"Multiple customers match '{customer}'. Specify city or full name.",
                    "matching_candidates": [
                        {"partner_id": c["id"], "name": c["name"], "city": c["city"], "email": c["email"]}
                        for c in p_res["candidates"]
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )

        partner = p_res["partner"]
        partner_id = partner["id"]
        ref_dt = date.fromisoformat(REF_TODAY)
        inv_rows = conn.execute(
            """SELECT name, state, payment_state, invoice_date, invoice_date_due,
                      amount_total_tnd, amount_residual_tnd, summary
               FROM account_move
               WHERE partner_id = ?
               ORDER BY invoice_date_due ASC""",
            (partner_id,),
        ).fetchall()

        invoices = []
        total_unpaid = 0.0
        for inv in inv_rows:
            due_dt = date.fromisoformat(inv["invoice_date_due"])
            delta_days = (due_dt - ref_dt).days
            is_unpaid = inv["payment_state"] != "paid" and inv["amount_residual_tnd"] > 0
            if is_unpaid:
                total_unpaid += inv["amount_residual_tnd"]
            aging_status = (
                "PAID"
                if not is_unpaid
                else (
                    f"OVERDUE_BY_{-delta_days}_DAYS"
                    if delta_days < 0
                    else f"DUE_IN_{delta_days}_DAYS"
                )
            )
            invoices.append(
                {
                    "invoice_number": inv["name"],
                    "payment_state": inv["payment_state"],
                    "due_date": inv["invoice_date_due"],
                    "aging_status": aging_status,
                    "amount_total_tnd": inv["amount_total_tnd"],
                    "amount_residual_tnd": inv["amount_residual_tnd"],
                    "summary": inv["summary"],
                }
            )

        orders = [
            dict(r)
            for r in conn.execute(
                """SELECT name, state, date_order, amount_total_tnd, notes
                   FROM sale_order WHERE partner_id = ? ORDER BY date_order DESC""",
                (partner_id,),
            ).fetchall()
        ]
        tickets = [
            dict(r)
            for r in conn.execute(
                """SELECT ref, title, priority, stage, created_at, summary, resolution_notes
                   FROM helpdesk_ticket WHERE partner_id = ? ORDER BY created_at DESC""",
                (partner_id,),
            ).fetchall()
        ]

        return json.dumps(
            {
                "ok": True,
                "reference_date": REF_TODAY,
                "partner": {
                    "partner_id": partner["id"],
                    "name": partner["name"],
                    "city": partner["city"],
                    "email": partner["email"],
                    "phone": partner["phone"],
                    "vat_matricule": partner["vat_matricule"],
                    "credit_hold": bool(partner["credit_hold"]),
                    "notes": partner["notes"],
                },
                "total_unpaid_exposure_tnd": round(total_unpaid, 3),
                "invoices": invoices,
                "sale_orders": orders,
                "interventions_and_tickets": tickets,
            },
            ensure_ascii=False,
            indent=2,
        )
    finally:
        conn.close()


@mcp.tool()
def list_aging_invoices(window_days: int = 7, include_already_overdue: bool = True) -> str:
    """Flag unpaid posted invoices that are already past due or aging due within `window_days`
    of today (2026-12-25). Excludes paid invoices and invoices due further in the future.
    """
    conn = _ensure_db()
    try:
        ref_dt = date.fromisoformat(REF_TODAY)
        rows = conn.execute(
            """SELECT m.name, m.partner_id, p.name AS partner_name, p.city, p.credit_hold,
                      m.payment_state, m.invoice_date, m.invoice_date_due,
                      m.amount_total_tnd, m.amount_residual_tnd, m.summary
               FROM account_move m
               JOIN res_partner p ON p.id = m.partner_id
               WHERE m.state = 'posted' AND m.payment_state != 'paid' AND m.amount_residual_tnd > 0
               ORDER BY m.invoice_date_due ASC"""
        ).fetchall()

        flagged = []
        for r in rows:
            due_dt = date.fromisoformat(r["invoice_date_due"])
            days_until_due = (due_dt - ref_dt).days
            if days_until_due < 0 and include_already_overdue:
                bucket = "ALREADY_OVERDUE"
            elif 0 <= days_until_due <= window_days:
                bucket = "AGING_DUE_SOON"
            else:
                continue

            flagged.append(
                {
                    "invoice_number": r["name"],
                    "partner_id": r["partner_id"],
                    "partner_name": r["partner_name"],
                    "city": r["city"],
                    "credit_hold": bool(r["credit_hold"]),
                    "due_date": r["invoice_date_due"],
                    "days_until_due": days_until_due,
                    "bucket": bucket,
                    "amount_residual_tnd": r["amount_residual_tnd"],
                    "summary": r["summary"],
                }
            )

        return json.dumps(
            {
                "reference_date": REF_TODAY,
                "window_days": window_days,
                "count": len(flagged),
                "total_flagged_residual_tnd": round(
                    sum(x["amount_residual_tnd"] for x in flagged), 3
                ),
                "invoices": flagged,
            },
            ensure_ascii=False,
            indent=2,
        )
    finally:
        conn.close()


@mcp.tool()
def list_products(category: str = "") -> str:
    """List active SKUs, English & French product names, and TND list prices (HT) from the ERP catalog."""
    conn = _ensure_db()
    try:
        if category.strip():
            rows = conn.execute(
                """SELECT sku, name, name_fr, category, list_price_tnd
                   FROM product_product
                   WHERE active = 1 AND LOWER(category) = LOWER(?)
                   ORDER BY sku""",
                (category.strip(),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT sku, name, name_fr, category, list_price_tnd FROM product_product WHERE active = 1 ORDER BY sku"
            ).fetchall()
        return json.dumps(
            {"count": len(rows), "products": [dict(r) for r in rows]},
            ensure_ascii=False,
            indent=2,
        )
    finally:
        conn.close()


@mcp.tool()
def search_knowledge_base(query: str, top_k: int = 4) -> str:
    """Search technical product datasheets (cooling kW specs, bundled UPS details, SKUs, TND prices),
    sales discount policies, and past resolved field interventions (e.g. TTN El Fatoora XML fixes) via BM25.
    """
    conn = _ensure_db()
    try:
        hits = search_bm25(query=query, conn=conn, top_k=top_k)
        return json.dumps(
            {"query": query, "result_count": len(hits), "results": hits},
            ensure_ascii=False,
            indent=2,
        )
    finally:
        conn.close()


@mcp.tool()
def create_draft_quotation(customer: str, lines: Any, notes: str = "") -> str:
    """Create a DRAFT quotation (`sale.order` with `state='draft'`) in Odoo ERP.

    - `customer`: Customer name + city (e.g. `'Carthage Logistics Radès'`, `'Clinique Les Jasmins La Marsa'`) or email ONLY if given in the prompt. Never fabricate email addresses.
    - `lines`: List of items `[{'sku': '<exact SKU from list_products>', 'qty': 1, 'discount_pct': 0.0}]`. Call `list_products` first if you do not know the exact catalog SKU.
    Guardrails enforced in Python:
    - Locked to `state='draft'` (never auto-confirms orders).
    - Blocks ambiguous customer names (`AMBIGUOUS_PARTNER`), `CREDIT_HOLD` accounts, unknown/non-catalog hardware (`UNKNOWN_SKU`), and discounts > 10% (`DISCOUNT_CAP_EXCEEDED`).
    """
    conn = _ensure_db()
    try:
        res = validate_and_create_draft_quotation(
            conn=conn,
            customer=customer,
            lines=lines,
            notes=notes,
            order_date=REF_TODAY,
        )
        return json.dumps(res, ensure_ascii=False, indent=2)
    finally:
        conn.close()


@mcp.tool()
def prepare_draft_intervention(
    customer: str,
    title: str = "",
    priority: str = "high",
    checklist_summary: str = "",
    related_ticket_ref: str = "",
) -> str:
    """Prepare a DRAFT field intervention sheet (`stage='draft_sheet'`) for a technician.
    - `customer`: Customer name, city, or email (e.g. `'Carthage Logistics Radès'`).
    - `title`: Short intervention title.
    - `priority`: one of `low`, `medium`, `high`, `urgent`.
    - `checklist_summary`: Technician action checklist (at least 10 chars).
    - `related_ticket_ref`: optional open ticket reference (e.g. `'INT-2026-041'`); cross-tenant ticket linking is blocked.
    """
    eff_title = (title or checklist_summary[:60] or f"Intervention {related_ticket_ref}".strip()).strip()
    eff_summary = (checklist_summary or title).strip()
    if len(eff_summary) < 10 and eff_title:
        eff_summary = f"Field inspection & checklist: {eff_title}"
    conn = _ensure_db()
    try:
        res = validate_and_prepare_intervention(
            conn=conn,
            customer=customer,
            title=eff_title,
            priority=priority,
            checklist_summary=eff_summary,
            related_ticket_ref=related_ticket_ref,
            created_date=REF_TODAY,
        )
        return json.dumps(res, ensure_ascii=False, indent=2)
    finally:
        conn.close()


if __name__ == "__main__":
    mcp.run(transport="stdio")
