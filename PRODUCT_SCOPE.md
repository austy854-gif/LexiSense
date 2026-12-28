# Product scope

LexiSense v1 is a document-based contract workspace for a small team.

In scope:

- Accounts, organisations, and roles (admin, manager, user, viewer)
- PDF and plain-text upload, stored privately, downloadable by the same organisation
- Extracted text shown on the contract, plus Q&A over that text
- AI summary, risks, and dates. Long files are analysed in sections. If the model did not see the whole file, the contract says so. Only real `YYYY-MM-DD` dates are saved onto the contract
- Legal risk level (Low, Medium, High, Critical) with a 0-100 score, or "Not assessed" when the AI did not run and no rule matched, plus flags for uncapped liability, non-standard indemnities and rogue termination terms. A rule scan reads the full text even when the AI is unavailable. The level is the worst of the rule scan and the AI. English wording only, and not legal advice (`backend/services/clause_risk.py`)
- Approval workflow, audit log, alerts, templates, analytics export
- Team invites and email password reset
- Trial limits, Stripe Team billing, a grace window after a failed payment, then read-only

Not in v1: OCR, in-app redlines, custom e-sign, SSO, and the agentic intake/playbook stack (the code is still in the tree, behind flags, and is not mounted unless those flags are turned on).
