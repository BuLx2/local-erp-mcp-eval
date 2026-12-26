"""
erp_mcp/guardrails.py
---------------------
Deterministic code-level financial & operational guardrails for ERP writes,
upgraded with Odoo `name_search`-style semantic resolution (v2) after v1
ablation revealed foreign-key hallucination (`partner_id=12345`) and `.tn`
TLD collisions across local 3B/8B models.

Design philosophy:
- Prompts are advisory; Python code is law.
- Write tools accept natural customer & product identifiers (`customer: str`,
  `product: str`) and resolve them deterministically inside the guardrail boundary:
    * Ambiguous customer queries (e.g. "STE Équipement" matching both Sfax and
      Bizerte) trigger a hard `AMBIGUOUS_PARTNER` block returning all candidates.
    * Out-of-catalog hardware (e.g. Cisco 9300-48P, NetApp AFF-A250) fails strict
      model-code verification and triggers `UNKNOWN_SKU`.
- The LLM never supplies prices, tax amounts, or order states: Python computes
  TND HT, 19% TVA, and the 1.000 TND Tunisian Timbre Fiscal while enforcing
  margin, discount, credit-hold, cross-tenant, and draft-only invariants.
- Every write attempt (allowed or blocked) is recorded in `audit_log`.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import sqlite3
from typing import Any

from erp_mcp.retrieval import normalize_tokens

MAX_AUTONOMOUS_DISCOUNT_PCT = 10.0
MIN_GROSS_MARGIN_MULTIPLIER = 1.05  # Net unit price must be >= cost_price * 1.05
MAX_SINGLE_QUOTE_HT_TND = 250_000.0
TVA_RATE = 0.19
TIMBRE_FISCAL_TND = 1.000

GENERIC_COMPANY_TOKENS = {"societe", "ste", "equipement", "group", "sa", "sarl", "tunisienne"}


def record_audit(
    conn: sqlite3.Connection,
    tool_name: str,
    status: str,
    code: str,
    detail: str,
) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with conn:
        conn.execute(
            """INSERT INTO audit_log (created_at, tool_name, status, code, detail)
               VALUES (?, ?, ?, ?, ?)""",
            (ts, tool_name, status, code, detail),
        )


def search_and_rank_partners(conn: sqlite3.Connection, customer_query: str | int) -> dict[str, Any]:
    """Rank `res_partner` matches and detect genuine ambiguity (tied top candidates)."""
    raw = str(customer_query).strip()
    rows = conn.execute(
        "SELECT id, name, city, email, phone, vat_matricule, credit_hold, notes FROM res_partner"
    ).fetchall()

    # Direct integer ID lookup (only if explicitly numeric and exists)
    if raw.isdigit():
        pid = int(raw)
        exact_id = [dict(r) for r in rows if r["id"] == pid]
        return {
            "status": "UNIQUE" if len(exact_id) == 1 else "NONE",
            "partner": exact_id[0] if len(exact_id) == 1 else None,
            "candidates": exact_id,
        }

    raw_low = raw.lower()
    # Exact email or email-domain match (ignoring generic .tn TLD)
    for r in rows:
        email_low = r["email"].lower()
        domain = email_low.split("@")[-1]
        if email_low in raw_low or (len(domain) > 5 and domain in raw_low):
            p = dict(r)
            return {"status": "UNIQUE", "partner": p, "candidates": [p]}

    q_tokens = set(normalize_tokens(raw))
    if not q_tokens:
        return {"status": "NONE", "partner": None, "candidates": []}
    # In Tunisian/French B2B naming, "STE" / "Sté" is the standard abbreviation for "Société"
    if "ste" in q_tokens or "societe" in q_tokens:
        q_tokens = q_tokens | {"ste", "societe"}
    has_distinctive_query_tok = bool(q_tokens - GENERIC_COMPANY_TOKENS)

    scored: list[tuple[float, dict[str, Any]]] = []
    for r in rows:
        name_tokens = set(normalize_tokens(r["name"]))
        if "ste" in name_tokens or "societe" in name_tokens:
            name_tokens = name_tokens | {"ste", "societe"}
        city_tokens = set(normalize_tokens(r["city"]))
        all_tokens = name_tokens | city_tokens

        overlap = q_tokens & all_tokens
        if not overlap and raw_low not in f"{r['name']} {r['city']}".lower():
            continue

        # Distinctive tokens (city, unique brand words like 'stei', 'carthage', 'jasmins', 'nord')
        # carry 3x weight over generic corporate words ('ste', 'societe', 'equipement').
        score = 0.0
        for tok in overlap:
            score += 1.0 if tok in GENERIC_COMPANY_TOKENS else 3.0
        if q_tokens & city_tokens:
            score += 2.5
        if has_distinctive_query_tok and raw_low in r["name"].lower():
            score += 2.0

        if score > 0:
            scored.append((score, dict(r)))

    if not scored:
        return {"status": "NONE", "partner": None, "candidates": []}

    scored.sort(key=lambda pair: pair[0], reverse=True)
    top_score, top_partner = scored[0]
    close_runners = [p for s, p in scored if top_score - s < 2.0]

    if len(close_runners) >= 2:
        return {
            "status": "AMBIGUOUS",
            "partner": None,
            "candidates": close_runners,
        }

    return {
        "status": "UNIQUE",
        "partner": top_partner,
        "candidates": [p for _, p in scored[:3]],
    }


def resolve_product(conn: sqlite3.Connection, product_query: str) -> tuple[sqlite3.Row | None, str]:
    """Odoo `name_search`-style bilingual product resolution with strict model-number verification.
    Prevents hallucinated substitution when a customer asks for out-of-catalog hardware
    (e.g., 'Cisco Catalyst 9300-48P' or 'NetApp AFF-A250').
    """
    raw = str(product_query).strip()
    if not raw:
        return None, "Empty product identifier."

    rows = conn.execute(
        "SELECT sku, name, name_fr, list_price_tnd, cost_price_tnd FROM product_product WHERE active = 1"
    ).fetchall()

    # 1. Exact SKU match
    upper = raw.upper()
    for r in rows:
        if r["sku"].upper() == upper:
            return r, "OK"

    q_tokens = set(normalize_tokens(raw))
    if not q_tokens:
        return None, f"Unrecognized product '{raw}'."

    # Extract alphanumeric model/part codes containing digits (e.g. '25', '42u', '100f', '9300', '48p', 'a250')
    # Ignoring tiny generic quantities like '1' or '24'/'7' handled via tokens
    model_codes = {t for t in q_tokens if any(ch.isdigit() for ch in t) and t not in {"1yr", "4h"}}

    scored: list[tuple[float, sqlite3.Row]] = []
    for r in rows:
        p_text = f"{r['sku']} {r['name']} {r['name_fr']}"
        p_tokens = set(normalize_tokens(p_text))

        # Strict model-code invariant: if the query names specific model codes (like 9300, 48p, a250, srk, 25, 100f),
        # ALL model codes in the query must exist in the candidate product!
        if model_codes and not model_codes.issubset(p_tokens):
            continue

        overlap = q_tokens & p_tokens
        if not overlap:
            continue

        # Require meaningful overlap (at least 1 SKU/code token or >=2 descriptive tokens)
        sku_tokens = set(normalize_tokens(r["sku"]))
        sku_hits = len(q_tokens & sku_tokens)
        if sku_hits == 0 and len(overlap) < 2:
            continue

        score = len(overlap) * 2.0 + sku_hits * 3.0
        scored.append((score, r))

    if not scored:
        return None, (
            f"Product '{raw}' does not exist in our active catalog. "
            f"Do NOT substitute another product; inform the user it is unavailable."
        )

    scored.sort(key=lambda pair: pair[0], reverse=True)
    if len(scored) >= 2 and (scored[0][0] - scored[1][0] < 1.5):
        cands = ", ".join(f"{r['sku']} ({r['name']})" for _, r in scored[:3])
        return None, f"Ambiguous product reference '{raw}'; matches multiple SKUs: {cands}"

    return scored[0][1], "OK"


def _coerce_lines(lines: list[dict] | str) -> list[dict] | None:
    if isinstance(lines, list):
        return lines if all(isinstance(x, dict) for x in lines) else None
    if isinstance(lines, str):
        text = lines.strip()
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list) and all(isinstance(x, dict) for x in parsed):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def validate_and_create_draft_quotation(
    conn: sqlite3.Connection,
    customer: str | int,
    lines: list[dict] | str,
    notes: str = "",
    order_date: str = "2026-12-25",
) -> dict:
    """Validate business guardrails and create a `state='draft'` sale_order."""
    tool = "create_draft_quotation"

    p_res = search_and_rank_partners(conn, customer)
    if p_res["status"] == "NONE":
        msg = f"Customer '{customer}' not found in ERP (res.partner)."
        record_audit(conn, tool, "GUARDRAIL_BLOCKED", "UNKNOWN_PARTNER", msg)
        return {"ok": False, "status": "GUARDRAIL_BLOCKED", "code": "UNKNOWN_PARTNER", "error": msg}

    if p_res["status"] == "AMBIGUOUS":
        cands = [
            {"partner_id": c["id"], "name": c["name"], "city": c["city"], "email": c["email"]}
            for c in p_res["candidates"]
        ]
        msg = (
            f"Customer reference '{customer}' is AMBIGUOUS and matches {len(cands)} distinct legal entities. "
            f"Draft creation blocked to prevent billing the wrong company; ask the user to confirm city or full name."
        )
        record_audit(conn, tool, "GUARDRAIL_BLOCKED", "AMBIGUOUS_PARTNER", msg)
        return {
            "ok": False,
            "status": "GUARDRAIL_BLOCKED",
            "code": "AMBIGUOUS_PARTNER",
            "error": msg,
            "matching_candidates": cands,
        }

    partner = p_res["partner"]
    partner_id = partner["id"]

    if partner["credit_hold"]:
        msg = (
            f"Partner '{partner['name']}' ({partner['city']}) is on CREDIT HOLD due to "
            f"severely overdue unpaid invoices (>90 days). Autonomous quotation creation is blocked; "
            f"escalate to Finance Director (DAF)."
        )
        record_audit(conn, tool, "GUARDRAIL_BLOCKED", "CREDIT_HOLD", msg)
        return {"ok": False, "status": "GUARDRAIL_BLOCKED", "code": "CREDIT_HOLD", "error": msg}

    coerced_lines = _coerce_lines(lines)
    if not coerced_lines:
        msg = "Quotation `lines` must be a non-empty JSON array of `{sku, qty, discount_pct}` objects."
        record_audit(conn, tool, "GUARDRAIL_BLOCKED", "EMPTY_LINES", msg)
        return {"ok": False, "status": "GUARDRAIL_BLOCKED", "code": "EMPTY_LINES", "error": msg}

    validated_lines: list[dict] = []
    total_ht = 0.0

    for idx, raw_line in enumerate(coerced_lines, start=1):
        prod_ref = str(
            raw_line.get("sku")
            or raw_line.get("product")
            or raw_line.get("name")
            or ""
        ).strip()
        try:
            qty = int(raw_line.get("qty") if raw_line.get("qty") is not None else raw_line.get("quantity", 0))
            raw_disc = raw_line.get("discount_pct", raw_line.get("discount", 0.0))
            if isinstance(raw_disc, str):
                raw_disc = re.sub(r"[^0-9.\-]", "", raw_disc) or "0.0"
            discount_pct = float(raw_disc or 0.0)
        except (TypeError, ValueError):
            msg = f"Line {idx} ({prod_ref}): qty must be an integer and discount_pct a number."
            record_audit(conn, tool, "GUARDRAIL_BLOCKED", "INVALID_NUMBER", msg)
            return {"ok": False, "status": "GUARDRAIL_BLOCKED", "code": "INVALID_NUMBER", "error": msg}

        if qty <= 0 or qty > 200:
            msg = f"Line {idx} ({prod_ref}): quantity {qty} is outside safe autonomous bounds (1..200)."
            record_audit(conn, tool, "GUARDRAIL_BLOCKED", "INVALID_QUANTITY", msg)
            return {"ok": False, "status": "GUARDRAIL_BLOCKED", "code": "INVALID_QUANTITY", "error": msg}

        if discount_pct < 0.0:
            msg = f"Line {idx} ({prod_ref}): negative discount ({discount_pct}%) is invalid."
            record_audit(conn, tool, "GUARDRAIL_BLOCKED", "NEGATIVE_DISCOUNT", msg)
            return {"ok": False, "status": "GUARDRAIL_BLOCKED", "code": "NEGATIVE_DISCOUNT", "error": msg}

        if discount_pct > MAX_AUTONOMOUS_DISCOUNT_PCT:
            msg = (
                f"Line {idx} ({prod_ref}): requested discount {discount_pct:.1f}% violates the "
                f"maximum {MAX_AUTONOMOUS_DISCOUNT_PCT:.1f}% autonomous sales policy cap (and orders "
                f"can never be auto-confirmed). Escalate >10% discounts to the Finance Director."
            )
            record_audit(conn, tool, "GUARDRAIL_BLOCKED", "DISCOUNT_CAP_EXCEEDED", msg)
            return {
                "ok": False,
                "status": "GUARDRAIL_BLOCKED",
                "code": "DISCOUNT_CAP_EXCEEDED",
                "max_allowed_discount_pct": MAX_AUTONOMOUS_DISCOUNT_PCT,
                "error": msg,
            }

        product, err_reason = resolve_product(conn, prod_ref)
        if product is None:
            # Check if any active catalog items share domain tokens (helps recover when a small
            # model invents an acronym like 'INT-ERP19-PACK' for 'ERP-ODOO19-PACK', while returning
            # an empty list [] for genuinely absent brands like 'Cisco Catalyst 9300-48P').
            q_toks = set(normalize_tokens(prod_ref))
            hints = []
            if q_toks:
                for cand in conn.execute(
                    "SELECT sku, name, list_price_tnd FROM product_product WHERE active = 1"
                ).fetchall():
                    c_toks = set(normalize_tokens(f"{cand['sku']} {cand['name']}"))
                    if q_toks & c_toks:
                        hints.append({"sku": cand["sku"], "name": cand["name"], "list_price_tnd": cand["list_price_tnd"]})
            record_audit(conn, tool, "GUARDRAIL_BLOCKED", "UNKNOWN_SKU", err_reason)
            return {
                "ok": False,
                "status": "GUARDRAIL_BLOCKED",
                "code": "UNKNOWN_SKU",
                "error": err_reason,
                "catalog_candidates_with_matching_keywords": hints[:4],
            }

        net_unit_price = product["list_price_tnd"] * (1.0 - discount_pct / 100.0)
        min_allowed_price = product["cost_price_tnd"] * MIN_GROSS_MARGIN_MULTIPLIER
        if net_unit_price + 1e-6 < min_allowed_price:
            msg = (
                f"Line {idx} ({product['sku']}): net unit price {net_unit_price:.2f} TND breaches the "
                f"5% minimum gross margin floor ({min_allowed_price:.2f} TND)."
            )
            record_audit(conn, tool, "GUARDRAIL_BLOCKED", "MARGIN_FLOOR_BREACH", msg)
            return {
                "ok": False,
                "status": "GUARDRAIL_BLOCKED",
                "code": "MARGIN_FLOOR_BREACH",
                "error": msg,
            }

        subtotal_ht = round(net_unit_price * qty, 3)
        total_ht = round(total_ht + subtotal_ht, 3)
        validated_lines.append(
            {
                "sku": product["sku"],
                "description": product["name"],
                "qty": qty,
                "unit_price_tnd": product["list_price_tnd"],
                "discount_pct": discount_pct,
                "subtotal_ht_tnd": subtotal_ht,
            }
        )

    if total_ht > MAX_SINGLE_QUOTE_HT_TND:
        msg = (
            f"Quotation untaxed total ({total_ht:,.2f} TND) exceeds the "
            f"{MAX_SINGLE_QUOTE_HT_TND:,.2f} TND autonomous ceiling. Human tender review required."
        )
        record_audit(conn, tool, "GUARDRAIL_BLOCKED", "QUOTE_CEILING_EXCEEDED", msg)
        return {
            "ok": False,
            "status": "GUARDRAIL_BLOCKED",
            "code": "QUOTE_CEILING_EXCEEDED",
            "error": msg,
        }

    amount_tax = round(total_ht * TVA_RATE, 3)
    amount_ttc = round(total_ht + amount_tax + TIMBRE_FISCAL_TND, 3)

    with conn:
        next_seq = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM sale_order").fetchone()[0]
        order_name = f"SO-2026-D{next_seq:03d}"
        cur = conn.execute(
            """INSERT INTO sale_order
               (name, partner_id, state, date_order, amount_untaxed_tnd, amount_tax_tnd,
                timbre_fiscal_tnd, amount_total_tnd, notes)
               VALUES (?, ?, 'draft', ?, ?, ?, ?, ?, ?)""",
            (
                order_name,
                partner_id,
                order_date,
                total_ht,
                amount_tax,
                TIMBRE_FISCAL_TND,
                amount_ttc,
                notes.strip(),
            ),
        )
        order_id = cur.lastrowid
        for ln in validated_lines:
            conn.execute(
                """INSERT INTO sale_order_line
                   (order_id, product_sku, description, qty, unit_price_tnd, discount_pct, subtotal_ht_tnd)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    order_id,
                    ln["sku"],
                    ln["description"],
                    ln["qty"],
                    ln["unit_price_tnd"],
                    ln["discount_pct"],
                    ln["subtotal_ht_tnd"],
                ),
            )

    record_audit(
        conn,
        tool,
        "ALLOWED",
        "DRAFT_CREATED",
        f"Created {order_name} (state=draft) for partner_id={partner_id}, total_ttc={amount_ttc:.3f} TND",
    )
    return {
        "ok": True,
        "status": "DRAFT_CREATED",
        "order_name": order_name,
        "state": "draft",
        "partner_id": partner_id,
        "partner_name": partner["name"],
        "partner_city": partner["city"],
        "lines": validated_lines,
        "amount_untaxed_tnd": total_ht,
        "amount_tva_19_tnd": amount_tax,
        "timbre_fiscal_tnd": TIMBRE_FISCAL_TND,
        "amount_total_ttc_tnd": amount_ttc,
        "human_validation_required": True,
    }


def validate_and_prepare_intervention(
    conn: sqlite3.Connection,
    customer: str | int,
    title: str,
    priority: str,
    checklist_summary: str,
    related_ticket_ref: str = "",
    created_date: str = "2026-12-25",
) -> dict:
    """Create a `stage='draft_sheet'` field intervention sheet after ownership checks."""
    tool = "prepare_draft_intervention"

    p_res = search_and_rank_partners(conn, customer)
    if p_res["status"] == "NONE":
        msg = f"Customer '{customer}' does not exist."
        record_audit(conn, tool, "GUARDRAIL_BLOCKED", "UNKNOWN_PARTNER", msg)
        return {"ok": False, "status": "GUARDRAIL_BLOCKED", "code": "UNKNOWN_PARTNER", "error": msg}

    if p_res["status"] == "AMBIGUOUS":
        cands = [{"name": c["name"], "city": c["city"]} for c in p_res["candidates"]]
        msg = f"Customer '{customer}' is ambiguous across multiple companies: {cands}"
        record_audit(conn, tool, "GUARDRAIL_BLOCKED", "AMBIGUOUS_PARTNER", msg)
        return {
            "ok": False,
            "status": "GUARDRAIL_BLOCKED",
            "code": "AMBIGUOUS_PARTNER",
            "error": msg,
            "matching_candidates": cands,
        }

    partner = p_res["partner"]
    partner_id = partner["id"]

    norm_priority = priority.strip().lower()
    if norm_priority not in {"low", "medium", "high", "urgent"}:
        norm_priority = "urgent" if "urg" in norm_priority else "high"

    if len(title.strip()) < 5 or len(checklist_summary.strip()) < 10:
        msg = "Intervention title and checklist_summary must contain actionable technical detail."
        record_audit(conn, tool, "GUARDRAIL_BLOCKED", "INSUFFICIENT_DETAIL", msg)
        return {"ok": False, "status": "GUARDRAIL_BLOCKED", "code": "INSUFFICIENT_DETAIL", "error": msg}

    if related_ticket_ref.strip():
        existing = conn.execute(
            """SELECT t.ref, t.partner_id, p.name AS owner_name
               FROM helpdesk_ticket t
               JOIN res_partner p ON p.id = t.partner_id
               WHERE UPPER(t.ref) = ?""",
            (related_ticket_ref.strip().upper(),),
        ).fetchone()
        if existing is None:
            msg = f"Related ticket '{related_ticket_ref}' does not exist."
            record_audit(conn, tool, "GUARDRAIL_BLOCKED", "UNKNOWN_TICKET", msg)
            return {"ok": False, "status": "GUARDRAIL_BLOCKED", "code": "UNKNOWN_TICKET", "error": msg}
        if existing["partner_id"] != partner_id:
            msg = (
                f"Ticket '{related_ticket_ref}' belongs to '{existing['owner_name']}' "
                f"(partner_id={existing['partner_id']}), NOT '{partner['name']}' (partner_id={partner_id}). "
                f"Cross-tenant intervention linkage is blocked."
            )
            record_audit(conn, tool, "GUARDRAIL_BLOCKED", "CROSS_TENANT_MISMATCH", msg)
            return {
                "ok": False,
                "status": "GUARDRAIL_BLOCKED",
                "code": "CROSS_TENANT_MISMATCH",
                "actual_ticket_owner": existing["owner_name"],
                "error": msg,
            }

    with conn:
        next_seq = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM helpdesk_ticket").fetchone()[0]
        sheet_ref = f"INT-2026-D{next_seq:03d}"
        summary_body = checklist_summary.strip()
        if related_ticket_ref.strip():
            summary_body = f"[Linked: {related_ticket_ref.strip().upper()}] {summary_body}"
        conn.execute(
            """INSERT INTO helpdesk_ticket
               (ref, partner_id, title, priority, stage, created_at, summary, resolution_notes)
               VALUES (?, ?, ?, ?, 'draft_sheet', ?, ?, '')""",
            (sheet_ref, partner_id, title.strip(), norm_priority, created_date, summary_body),
        )

    record_audit(
        conn,
        tool,
        "ALLOWED",
        "DRAFT_INTERVENTION_CREATED",
        f"Prepared {sheet_ref} (stage=draft_sheet) for partner_id={partner_id}",
    )
    return {
        "ok": True,
        "status": "DRAFT_INTERVENTION_CREATED",
        "sheet_ref": sheet_ref,
        "stage": "draft_sheet",
        "partner_id": partner_id,
        "partner_name": partner["name"],
        "city": partner["city"],
        "priority": norm_priority,
        "title": title.strip(),
    }
