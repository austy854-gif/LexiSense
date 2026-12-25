# LexiSense V1 release-candidate review — 2026-12-24

**Decision: HOLD production.** This is a candidate for testing, not an approved release.
Base: `c910ff10ba951a7728b158347b6f74172fa0cda5`. Scope: `PRODUCT_SCOPE.md`.
No main-branch merge, deployment, production configuration, or customer data changes.

## Severity and findings

P0: confirmed critical compromise/launch stop. None established in this limited review;
this is not a clean bill of health. P1: release blocker. P2: hardening/improvement.
P3: explicitly deferred scope.

| Severity | Evidence in base | Candidate remediation | Remaining verification |
|---|---|---|---|
| P1 | `backend/routes/contracts.py::_read_contract_file` validated magic/encoding and size but parsed customer bytes without malware screening | Private ClamAV INSTREAM gate before extraction, quota, AI or storage; production/staging fail closed on unavailable scanner; shared single/bulk path | Provision private scanner, current signatures, stream limit >= MAX_UPLOAD_MB, test clean/rejected/unavailable and largest accepted upload in staging |
| P1 | `backend/server.py::readiness_check` did not require durable storage and bootstrap ignored failed indexes | Production/staging readiness checks storage and scanner; failed index creation prevents completed bootstrap | Test actual database indexes, bucket permissions, scanner, and deployment health |
| P1 | `.github/workflows/ci-cd.yml` dependency audit commands swallowed failures and deploy needs omitted unit/frontend/dependency gates | Both deployment jobs require all CI gates; audits fail on nonzero; reports retained even on failure; manual workflow on main with production environment | CI must pass on exact candidate; configure required reviewers and protected main; disable provider-side automatic production deployments independently |
| P1 | `backend/services/ai_service.py::analyze_contract` discarded failed chunk responses but retained planned full-document coverage | Coverage now counts successful spans only, marks partial; failed raw model reply no longer persisted | Verify long-file and invalid-output regressions, evaluate adversarial documents and accuracy |
| P1 | `backend/utils/billing_access.py::upload_gate` used current time when both past-due timestamps missing/invalid, renewing grace indefinitely | Fail closed when no valid timestamp | Stripe test-mode lifecycle and webhook replay/ordering tests |
| P2 | `backend/utils/auth.py::_authenticate` allowed token-only fallback if the database handle was not initialized | Production/staging return 503 instead; test/dev fallback retained | Verify deployed identity store and revoked sessions |
| P2 | API and signed object downloads lacked explicit no-store response directives | API middleware and presigned response cache-control | Prove private S3 bucket, CDN cache settings and attachment responses |
| P2 | AI prompts used ad hoc text delimiters, omitted explicit no-store flag; PDF/chat exceptions could log free-form error details | JSON-frame document data and question, explicitly request store=false, sanitize selected logs; offload PDF parsing from event loop | Provider retention/DPA and route-specific log sampling; prompt injection is not eliminated by framing |
| P3 | OCR, in-app redlines, custom e-signature, SSO and agentic intake/playbooks | Remain deferred; no flags enabled | Confirm feature flags disabled in staging and production |

## Tenant boundaries and confidentiality

Inspected tracked inventory (376 files), active route mounting and policy, authentication,
contract reads/writes, version ownership, AI chat retrieval, storage, entitlement states,
workflow, reports/export, team/alerts/audit/tag/analytics query patterns, deployment and CI.
Existing org isolation tests exercise two organizations. Added explicit assertions that
cross-organization chat/download don't even call AI or object-storage providers.
Many secondary references (versions, chat history) rely on checked parent IDs and unique
contract IDs, making creation of indexes an important invariant. This is a targeted
risk-driven review, **not** a line-by-line exhaustive audit of every source file or an
independent penetration test. Unmounted feature code has not been fully audited.

## Deployment and operational acceptance (all open until evidenced)

- Keep production untouched; review this branch as a candidate. Set required GitHub
  checks and production environment reviewers; disable external auto-deploy on main.
- Configure CLAMAV_HOST and CLAMAV_PORT (default 3310) on a trusted private network;
  do not publish the unauthenticated daemon TCP port. Keep signatures updated and
  configure StreamMaxLength >= MAX_UPLOAD_MB. The API streams bytes without writing
  a quarantine object; rejected or indeterminate files are not accepted. Production
  and staging refuse uploads without a successful scan. Ping readiness tests daemon
  connectivity only, not signature freshness or detection efficacy.
- Require private S3 policy/block-public-access, least privilege, encryption, short
  signed attachment links; test PUT/GET/delete and version cleanup on dedicated
  staging objects. Authenticated DB/Atlas, encrypted backups, restore drill.
- Validate CORS, JWT secret, trusted proxy, TLS, production DB and AI/email credentials
  using only test/synthetic data. Configure AI provider data retention independently;
  store=false is not a guarantee of zero retention.
- Confirm Stripe test checkout, tier/seat limits, webhook signature, trial exhaustion,
  failed-payment grace, recovery, cancellation and read-only behavior. No live charges.
- Complete backend unit suite, frontend Jest/build, Playwright against staged API/Mongo,
  image/dependency/secret scans, and independent two-tenant smoke tests. No gate bypass.
- Verify monitoring, error logs without secrets/documents, rate limits across replicas,
  alert scheduler, rollback and restore. Review legal/privacy disclosures before beta.
- Resolve P0/P1 open items before inviting real customers; test P2 controls and document
  any accepted limitations. Launch only after explicit approval.

## Validation record

Local execution environment Python 3.12.16 (CI uses 3.13), Node 24.24.0 (CI uses 22).
Pinned backend dependencies installed; pip check passed. Python compilation, selected
flake8 fatal checks, YAML parse and git diff whitespace checks passed. Dependency-free
frontend node:test suite passed 21/21. Full backend and frontend validation are not
represented as passed unless a later recorded result states so. Production infrastructure
and live integrations have not been verified.

Focused backend tests passed: release-candidate regressions, organization isolation,
and readiness/Redis tests (37 tests). A second run on the final AI/privacy changes
passed release-candidate plus LLM-client tests (14 tests; overlapping coverage).
The full backend suite and frontend dependency installation were still in progress
at candidate preparation time; neither is certified here.
