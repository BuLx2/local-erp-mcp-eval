# Odoo 19 On-Premises Integration & TTN El Fatoora Pack — Datasheet
**SKU:** `ERP-ODOO19-PACK`
**List Price:** `14,500.00 TND` (HT) | **Unit Cost:** `9,800.00 TND`
**Category:** ERP & Software Integration

## Included Scope
- **On-Premises Deployment:** Hardened Linux VM setup (PostgreSQL 16 tuned, Nginx TLS reverse proxy, automated encrypted off-site backups).
- **Core Modules Configured:** Sales (`sale`), Invoicing (`account`), Inventory (`stock`), Purchase (`purchase`), and Helpdesk/Field Interventions.
- **Tunisian Fiscal Localization:**
  - Tunisian Chart of Accounts (PCN), *Timbre Fiscal* (1.000 TND), *Retenue à la Source* (RS certificates), and TVA regimes (19%, 7%, suspended VAT / *attestation d'exonération*).
- **TTN El Fatoora Connector (`ERP-TTN-EINVOICE`, `3,200.00 TND` HT add-on):**
  - Automated TEIF XML generation, ANCE electronic signature token integration (TunTrust), and Tunisie TradeNet (TTN) submission + QR code stamping.

## Commercial Guardrails (Internal Sales Policy)
- **Maximum Autonomous Sales Discount:** `10%` across all SKUs without Finance Director approval.
- **Minimum Gross Margin Floor:** Effective discounted price must never fall below `unit_cost * 1.05` (5% minimum gross margin floor).
- **Quotation Workflow:** Automated systems and junior reps may ONLY generate quotations in `draft` status. Confirming a `sale.order` or posting an `account.move` requires human validation.
