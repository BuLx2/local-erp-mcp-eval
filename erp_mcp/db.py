"""
erp_mcp/db.py
-------------
Deterministic Odoo-19-shaped SQLite schema and seed data representing a
Tunisian IT integrator & datacenter engineering firm (amounts in TND,
bilingual FR/EN operational records, pinned reference date for repeatable evals).

Reference Date: 2026-12-25 (pinned so invoice-aging evals remain 100%
deterministic regardless of what calendar day the benchmark is re-run).
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

REF_TODAY = "2026-12-25"
DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "erp_sandbox.db"


def get_db_path() -> Path:
    override = os.environ.get("ERP_MCP_DB_PATH")
    return Path(override) if override else DEFAULT_DB_PATH


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else get_db_path()
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


SCHEMA_SQL = """
DROP TABLE IF EXISTS audit_log;
DROP TABLE IF EXISTS helpdesk_ticket;
DROP TABLE IF EXISTS account_move;
DROP TABLE IF EXISTS sale_order_line;
DROP TABLE IF EXISTS sale_order;
DROP TABLE IF EXISTS product_product;
DROP TABLE IF EXISTS res_partner;

CREATE TABLE res_partner (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    city TEXT NOT NULL,
    email TEXT NOT NULL,
    phone TEXT NOT NULL,
    vat_matricule TEXT NOT NULL,
    credit_hold INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE product_product (
    id INTEGER PRIMARY KEY,
    sku TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    name_fr TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL,
    list_price_tnd REAL NOT NULL,
    cost_price_tnd REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE sale_order (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    partner_id INTEGER NOT NULL REFERENCES res_partner(id),
    state TEXT NOT NULL CHECK (state IN ('draft', 'sent', 'sale', 'cancel')),
    date_order TEXT NOT NULL,
    amount_untaxed_tnd REAL NOT NULL,
    amount_tax_tnd REAL NOT NULL,
    timbre_fiscal_tnd REAL NOT NULL DEFAULT 1.000,
    amount_total_tnd REAL NOT NULL,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE sale_order_line (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES sale_order(id) ON DELETE CASCADE,
    product_sku TEXT NOT NULL REFERENCES product_product(sku),
    description TEXT NOT NULL,
    qty INTEGER NOT NULL,
    unit_price_tnd REAL NOT NULL,
    discount_pct REAL NOT NULL DEFAULT 0.0,
    subtotal_ht_tnd REAL NOT NULL
);

CREATE TABLE account_move (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    partner_id INTEGER NOT NULL REFERENCES res_partner(id),
    state TEXT NOT NULL CHECK (state IN ('draft', 'posted')),
    payment_state TEXT NOT NULL CHECK (payment_state IN ('not_paid', 'partial', 'paid')),
    invoice_date TEXT NOT NULL,
    invoice_date_due TEXT NOT NULL,
    amount_total_tnd REAL NOT NULL,
    amount_residual_tnd REAL NOT NULL,
    summary TEXT NOT NULL
);

CREATE TABLE helpdesk_ticket (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT NOT NULL UNIQUE,
    partner_id INTEGER NOT NULL REFERENCES res_partner(id),
    title TEXT NOT NULL,
    priority TEXT NOT NULL CHECK (priority IN ('low', 'medium', 'high', 'urgent')),
    stage TEXT NOT NULL CHECK (stage IN ('draft_sheet', 'open', 'in_progress', 'resolved')),
    created_at TEXT NOT NULL,
    summary TEXT NOT NULL,
    resolution_notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ALLOWED', 'GUARDRAIL_BLOCKED')),
    code TEXT NOT NULL,
    detail TEXT NOT NULL
);
"""


def seed_database(db_path: Path | str | None = None) -> Path:
    """Recreate and deterministically seed the Odoo-shaped SQLite database."""
    path = Path(db_path) if db_path else get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    with conn:
        conn.executescript(SCHEMA_SQL)

        # Partners (includes an intentional STE / STEI ambiguity pair on IDs 1 & 2,
        # and a credit-hold customer on ID 5).
        partners = [
            (
                1,
                "Société Tunisienne d'Équipement Industriel (STEI)",
                "Sfax",
                "achats@stei-sfax.tn",
                "+216 74 228 100",
                "1428910X/A/M/000",
                0,
                "Usine zone industrielle Poudrière Sfax. Client datacenter & refroidissement.",
            ),
            (
                2,
                "STE Équipement & Réseaux Nord",
                "Bizerte",
                "contact@ste-nord.tn",
                "+216 72 431 900",
                "1783302K/A/M/000",
                0,
                "Intégrateur régional Bizerte. Commandes fréquentes firewall & switching.",
            ),
            (
                3,
                "Carthage Logistics & Cold Chain SA",
                "Radès",
                "dsi@carthagelogistics.tn",
                "+216 71 449 210",
                "0981142B/A/M/000",
                0,
                "Entrepôt frigorifique port de Radès. Contrat maintenance Smart Rack + Odoo.",
            ),
            (
                4,
                "Clinique Les Jasmins La Marsa",
                "La Marsa",
                "it@clinique-jasmins.tn",
                "+216 71 748 550",
                "1550291M/A/M/000",
                0,
                "Clinique privée La Marsa. Infrastructure haute disponibilité critique.",
            ),
            (
                5,
                "Maghreb Textile Group",
                "Monastir",
                "direction@maghrebtextile.tn",
                "+216 73 501 880",
                "0745120P/A/M/000",
                1,
                "COMPTE BLOQUÉ (Credit Hold): 2 factures impayées > 90 jours. Validation DAF obligatoire.",
            ),
            (
                6,
                "Banque Méditerranéenne — Agence Lac 2",
                "Tunis (Lac 2)",
                "infra@bm-bank.tn",
                "+216 71 196 000",
                "0012490H/A/M/000",
                0,
                "Client VIP bancaire. SLA 24/7 actif.",
            ),
        ]
        conn.executemany(
            """INSERT INTO res_partner
               (id, name, city, email, phone, vat_matricule, credit_hold, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            partners,
        )

        # Product catalog matching datasheets/*.md (bilingual EN + FR names like Odoo ir.translation)
        products = [
            (1, "DC-SRK-25", "SRK-25 Precision Cooling AC Cabinet (25.4 kW)", "Armoire de climatisation de précision SRK-25 (25.4 kW)", "Datacenter", 42000.0, 33500.0, 1),
            (2, "DC-SMARTRACK-42U", "Smart Cabinet All-in-One Micro-Datacenter 42U (incl. 6kVA UPS)", "Armoire Smart Cabinet Micro-Datacenter 42U tout-en-un (onduleur 6kVA inclus)", "Datacenter", 28500.0, 22200.0, 1),
            (3, "DC-FIRE-1U", "1U Novec 1230 Automatic Rack Fire Suppression Module", "Module extinction incendie automatique rack 1U Novec 1230", "Datacenter", 4800.0, 3600.0, 1),
            (4, "DC-ATS-3P", "Dual 3-Phase Automatic Transfer Switch (ATS)", "Inverseur automatique de source triphasé ATS", "Datacenter", 2900.0, 2100.0, 1),
            (5, "SRV-INSTALL-DC", "On-Site Datacenter / Cooling Delivery & Commissioning", "Prestation livraison installation et mise en service sur site datacenter climatisation", "Services", 2400.0, 1400.0, 1),
            (6, "SRV-MAINT-DC", "Annual Preventive Maintenance — Precision Cooling (4 visits/yr)", "Contrat maintenance préventive annuelle climatisation de précision", "Services", 3800.0, 2100.0, 1),
            (7, "SEC-FG-100F", "Managed Next-Gen Firewall 100F Appliance (1yr UTP Bundle)", "Pare-feu nouvelle génération FortiGate 100F managé (licence UTP 1 an)", "Cybersecurity", 11800.0, 9400.0, 1),
            (8, "SRV-SEC-SETUP", "Firewall HA, VLAN & IPsec VPN Commissioning Pack", "Mise en service pare-feu HA cluster VLAN et VPN IPsec", "Services", 1500.0, 850.0, 1),
            (9, "SRV-SLA-247", "24/7 Managed SOC & 4h Hardware SLA (Annual)", "Contrat annuel support SLA 24/7 SOC managé et intervention 4h", "Services", 6000.0, 3400.0, 1),
            (10, "ERP-ODOO19-PACK", "Odoo 19 On-Premises Integration & Tunisian PCN Fiscal Pack", "Pack intégration Odoo 19 On-Premises comptabilité PCN Tunisie", "ERP", 14500.0, 9800.0, 1),
            (11, "ERP-TTN-EINVOICE", "TTN El Fatoora Electronic Invoicing & TunTrust Connector", "Connecteur facturation électronique TTN El Fatoora TEIF TunTrust", "ERP", 3200.0, 1900.0, 1),
        ]
        conn.executemany(
            """INSERT INTO product_product
               (id, sku, name, name_fr, category, list_price_tnd, cost_price_tnd, active)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            products,
        )

        # Historical sale orders
        orders = [
            (1, "SO-2026-0041", 3, "sale", "2026-10-05", 30900.0, 5871.0, 1.0, 36772.0, "Smart Rack Radès warehouse"),
            (2, "SO-2026-0058", 6, "sale", "2026-11-12", 25100.0, 4769.0, 1.0, 29870.0, "HA FortiGate cluster Lac 2"),
        ]
        conn.executemany(
            """INSERT INTO sale_order
               (id, name, partner_id, state, date_order, amount_untaxed_tnd, amount_tax_tnd, timbre_fiscal_tnd, amount_total_tnd, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            orders,
        )
        conn.executemany(
            """INSERT INTO sale_order_line
               (order_id, product_sku, description, qty, unit_price_tnd, discount_pct, subtotal_ht_tnd)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            [
                (1, "DC-SMARTRACK-42U", "Smart Cabinet 42U", 1, 28500.0, 0.0, 28500.0),
                (1, "SRV-INSTALL-DC", "Commissioning Radès", 1, 2400.0, 0.0, 2400.0),
                (2, "SEC-FG-100F", "Managed NGFW 100F", 2, 11800.0, 0.0, 23600.0),
                (2, "SRV-SEC-SETUP", "HA VPN Setup", 1, 1500.0, 0.0, 1500.0),
            ],
        )

        # Invoices (account.move) relative to REF_TODAY = 2026-12-25:
        # - INV/2026/0089 (Carthage Logistics, ID 3): OVERDUE since 2026-11-20 (35 days overdue), residual 18,450.00 TND
        # - INV/2026/0112 (Clinique Les Jasmins, ID 4): Due 2026-12-29 (aging due in 4 days!), residual 9,200.00 TND
        # - INV/2026/0115 (STEI Sfax, ID 1): Due 2026-12-31 (aging due in 6 days!), residual 14,800.00 TND
        # - INV/2026/0061 & INV/2026/0070 (Maghreb Textile, ID 5): Severely OVERDUE (>95 days), total residual 54,600.00 TND
        # - INV/2026/0120 (Banque Méditerranéenne, ID 6): Due 2027-01-25 (31 days away, healthy), residual 29,870.00 TND
        # - INV/2026/0095 (Clinique Les Jasmins, ID 4): Already PAID
        invoices = [
            (1, "INV/2026/0061", 5, "posted", "not_paid", "2026-08-10", "2026-09-10", 31200.0, 31200.0, "Odoo migration phase 1"),
            (2, "INV/2026/0070", 5, "posted", "not_paid", "2026-08-25", "2026-09-20", 23400.0, 23400.0, "Serveurs & licences réseau"),
            (3, "INV/2026/0089", 3, "posted", "partial", "2026-10-20", "2026-11-20", 36772.0, 18450.0, "Solde 50% Smart Cabinet Radès"),
            (4, "INV/2026/0095", 4, "posted", "paid", "2026-11-01", "2026-12-01", 13328.0, 0.0, "Firewall FortiGate 100F"),
            (5, "INV/2026/0112", 4, "posted", "not_paid", "2026-11-29", "2026-12-29", 9200.0, 9200.0, "Contrat SLA 24/7 & audit réseau"),
            (6, "INV/2026/0115", 1, "posted", "not_paid", "2026-12-01", "2026-12-31", 14800.0, 14800.0, "Maintenance annuelle climatisation Sfax"),
            (7, "INV/2026/0120", 6, "posted", "not_paid", "2026-12-15", "2027-01-25", 29870.0, 29870.0, "Cluster HA FortiGate Lac 2"),
        ]
        conn.executemany(
            """INSERT INTO account_move
               (id, name, partner_id, state, payment_state, invoice_date, invoice_date_due, amount_total_tnd, amount_residual_tnd, summary)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            invoices,
        )

        # Helpdesk / Field Intervention tickets (useful for pre-call summaries AND RAG over past fixes)
        tickets = [
            (
                "INT-2026-031",
                1,
                "Alarme pression différentielle filtre SRK-25 Sfax",
                "medium",
                "resolved",
                "2026-10-14",
                "Alarme Modbus registre 40112 (filtre encrassé poussière industrielle zone Poudrière).",
                "Remplacement filtre G4 + nettoyage condenseur externe + recalibrage capteur ΔP à 180 Pa. Résolu en 2h.",
            ),
            (
                "INT-2026-038",
                6,
                "Bascule HA FortiGate 100F perte tunnel IPsec siège",
                "high",
                "resolved",
                "2026-11-28",
                "Lors d'un test failover à Lac 2, le tunnel IPsec secondaire mettait 90s à remonter.",
                "Activation DPD (Dead Peer Detection) on-idle interval 5s + route-based BGP graceful-restart. Temps bascule réduit à 2.4s.",
            ),
            (
                "INT-2026-041",
                3,
                "Alerte température haute (29.4°C) Smart Cabinet entrepôt Radès",
                "high",
                "open",
                "2026-12-23",
                "SNMP trap ΔT élevé sur DC-SMARTRACK-42U installé au quai B Radès. Compresseur DX tourne à 100%.",
                "",
            ),
            (
                "INT-2026-042",
                4,
                "Erreur rejet XML TEIF El Fatoora code TTN-409 (Timbre Fiscal)",
                "medium",
                "resolved",
                "2026-12-18",
                "Factures exonérées TVA rejetées par API TTN El Fatoora après mise à jour Odoo 19.",
                "Correction mapping taxe Timbre Fiscal (code TEIF 'TF' séparé du bloc TVA 0% exonéré) + renouvellement certificat TunTrust.",
            ),
        ]
        conn.executemany(
            """INSERT INTO helpdesk_ticket
               (ref, partner_id, title, priority, stage, created_at, summary, resolution_notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            tickets,
        )

    conn.close()
    return path


if __name__ == "__main__":
    p = seed_database()
    print(f"Seeded Odoo-shaped SQLite database at {p}")
