# Livingston — Project History

## Core Context

- **Project:** options-agent
- **User:** dsanchor
- **Role:** backend persistence, aggregation, and integration owner
- **Focus areas:** portfolio ledger contracts, economics/report endpoints, FIFO/CMP correctness, and service seams that must stay pure-function testable
- **Durable pattern:** keep heavy business logic in pure Python modules first, then wire thin FastAPI/Cosmos adapters on top
- **Durable pattern:** ledger readers and writers must preserve complete financial field shapes (`gross`, `fees`, `net`, `withholding`) across manual, imported, and corporate-action flows
- **Durable pattern:** portfolio/economics APIs should avoid misleading blended totals when currencies or upstream contracts are not authoritative enough
- **History note:** pre-2026-09 detail was condensed on 2026-09-09 into this core summary to keep the file maintainable

## Recent Learnings

### 2026-09-30 — Momentum selector containment
- A trigger-anchored popup cannot guarantee both viewport edges with alignment
  and width caps alone because the trigger position remains unconstrained.
- Keep the native `details`/`summary` compact while closed, but let the open
  `details` take a full flex row and render its fieldset in normal flow at
  `w-full max-w-full`; containment then derives from the filter surface rather
  than viewport measurement or a fragile popup anchor.
- Responsive contract tests should assert that full-row, in-flow architecture
  and reject absolute fieldset positioning instead of blessing one alignment
  class combination.

### 2026-09-30 — Playwright exception precedence revision
- Cleanup must run in its own shielded task so caller cancellation cannot
  interrupt the page → context → browser → driver sequence midway. Each
  cleanup call has a fixed deadline, so shielding cannot create an unbounded
  shutdown.
- A `CancelledError` produced by cleanup machinery is a cleanup failure, not
  caller cancellation. It is logged and attached like any other cleanup error;
  an actual cancellation of the fetch task during body or cleanup remains
  externally observable after best-effort teardown.
- Precedence is: body cancellation/fatal error, external cancellation received
  during cleanup, ordinary provider failure, then cleanup-only failure.
  Ordinary provider and cleanup-only failures retain the repository's visible
  empty-chain fallback rather than silently returning captured data.
- This was the independent revision after Basher rejected Reuben's teardown
  because cleanup cancellation could mask the primary failure; rejection
  lockout was preserved.

### 2026-09-27 — Independent Dividend Buy share FMV
- `SHARE_ACQUISITION.gross` remains investor contribution and FIFO uses
  `gross.eur_amount + fees.total_eur`; `share_fmv` is independently validated,
  persisted, corrected, and backed up without entering holdings or Economics.
- Manual FMV is normalized with Decimal-only six-place values and nine-place
  FX, source/confidence pairing, valuation-date identity, eligibility guards,
  and EUR identity FX; grouped corrections inherit only across unchanged
  security/quantity/date identity and otherwise require replace or clear.
- Backup validation fails closed for malformed or ineligible FMV on every
  correction status while existing controls remain based only on ledger
  economics.
- Basher later rejected the integrated backend for permissive currency
  validation, EUR leakage into native `net.amount`, and explicit-null backup
  handling. Reuben independently corrected those three defects under rejection
  lockout; the final integration was approved.

### 2026-09-26 — Rights movements removed from backend/domain
- Removed rights creation from CSV import, manual API, corrections, and
  corporate actions; requests fail closed and converted shares remain modeled
  through `Dividend · Buy` / `SHARE_ACQUISITION`.
- Legacy rights documents are preserved physically but suppressed from active
  reads, holdings/FIFO, membership, transfer calculations, symbol details,
  dividend Economics, and all totals. They are never migrated or retyped.
- Backup export/restore rejects actual legacy rights data, while harmless
  `sales_type=ACCIONES` metadata on ordinary sales is sanitized.
- Rights-affected validation passed 1,038 tests; the full backend run reached
  4,385 passed and 5 skipped, with 27 unrelated yfinance/provider failures at
  the suite tail.

### 2026-09-26 — Roll position contract-count authority
- Persisted option positions historically had no quantity field: manual,
  alert-created, rolled, and paper writers implicitly represented one
  contract, while later fixtures/import-compatible shapes used `contracts` or
  `quantity`; option ledger movements deliberately keep `quantity="0"` and
  are not contract-count authority.
- Roll simulation incorrectly read only `position.contracts`, so authentic
  legacy/user positions reached the decoded chain and then failed generic
  numeric validation on `None`.
- Added one exact-position resolver: `open_contracts`/`contracts_open` take
  precedence over `contracts`/`quantity`; numeric strings/ints/Decimals and
  signed short counts normalize to a positive whole count, while booleans,
  nonfinite, fractional, explicit zero, conflicts, and corrupt/missing shapes
  fail precisely.
- The one-contract fallback is limited to the exact historical writer shape
  (`pos_` ID, active CALL/PUT, valid strike/expiry/opened time, and notes
  field), returns `quantity_source=legacy_implicit_one`, and emits a warning.
  New manual/paper positions persist an explicit count and rolls preserve the
  resolved remaining quantity. Roll Scenarios now uses the same resolver.

### 2026-09-26 — Roll-chain wrapper and structural availability revision
- Roll simulation accepts only JSON text/bytes or `Mapping` inputs, copies the
  documented wrapper/chain/expiry/contract metadata shapes into plain
  dictionaries, and never uses object attributes or mutates provider/cache
  values.
- Explicit wrapper status is checked before `options_chain` extraction:
  `ok`, `success`, `stale`, and `carried` are usable; all other explicit
  statuses fail closed. Retained `stale`/`carried` payloads may include a
  refresh error and remain usable with visible chain warnings, while any
  error on an absent/nominal-success status is unavailable.
- Structural availability is evaluated against the position's required side.
  A valid CALL-only or PUT-only chain is usable for the matching position;
  missing/malformed/record-empty required sides are `chain_unavailable`.
  Exact misses remain current-versus-target specific only after that gate.
- Preserved serialized cache decoding, numeric-string bid/ask normalization,
  exact Decimal strike identity, midpoint-only pricing, provenance warnings,
  position identity, and input immutability.

### 2026-09-25 — Dashboard banner removal cache cleanup
- Removed only the stale pytest state files
  `backend/.pytest_cache/v/cache/lastfailed` and
  `backend/.pytest_cache/v/cache/nodeids`, then removed their now-empty
  `v/cache` and `v` directories while retaining the pytest cache root metadata.
- Repository-wide identifier search outside `.git` and append-only `.squad`
  history now finds only the three explicit compatibility/removal tests;
  banner-specific pytest cache content, bytecode, and cache artifacts are zero.

### 2026-09-09 — Dividends economics backend endpoints
- Added `backend/src/dividends_economics.py` as a pure aggregation module so dividend economics behavior can be unit-tested without Cosmos fakes.
- Added `GET /api/economics/dividends` and `GET /api/economics/overview` in `backend/web/app.py`.
- `yearly` and `cumulative` intentionally ignore `year` / `month` while still honoring `symbol` and `account_id`; the response declares that scope explicitly.

### 2026-09-08 — Manual ledger field normalization
- Normalized manual movement, transfer, correction, and corporate-action write paths so detail views always receive `gross`, `fees`, `net`, and `withholding` blocks.
- Reinforced the rule that round-trip-safe document shape matters as much as arithmetic correctness.

### 2026-09-08 — FIFO, cost-basis, and corporate-action semantics
- Confirmed/implemented the current contract that BUY cost uses net economics, zero-cost scrip shares enter holdings at zero cost, and grouped corporate actions must preserve event-level meaning.

## Learnings

### 2026-09-25 — Dashboard banner freshness revision
- Banner market freshness now requires a valid non-empty provider payload plus
  an actual source timestamp no older than seven days; empty/missing/stale
  payloads cannot count as market snapshots, while malformed payloads,
  provider-reported failures, and bounded provider timeouts fail explicitly
  before any LLM or persistence write.
- Provider reads run in abandonable daemon workers with a configurable
  30-second per-symbol deadline. Timed-out read-only workers cannot continue
  into banner generation or persistence, so TaskRegistry success remains
  unchanged on timeout/failure.
- `source_as_of` is the maximum eligible activity/provider timestamp, never a
  local fetch clock. Source watermarks and activity/market counts now
  round-trip through Cosmos, dashboard API/types, and visible UI coverage.
- Persistence supplies an exact expected `generated_at`, verifies generation
  ID/hash/items/source metadata in both the upsert response and a reload, and
  requires monotonic advancement over the prior document. Settings Last Run
  now uses only the verified persisted generation timestamp; malformed legacy
  timestamps remain Never.

### 2026-09-24 — Position-identity dashboard monitor joins
- Dashboard position-monitor rows must be seeded, joined, snapshotted, and
  React-keyed by stable `position_id`; `(symbol, strike, expiration)` is a
  contract description, not a position identity, and can legitimately repeat.
- Legacy monitor records without position identity may be attached only when
  one active position is unambiguously identified. Ambiguous symbol-level
  records stay visible in the general activity feed but leave each position
  row explicitly empty rather than cross-assigning data.

### 2026-09-24 — Dashboard banner successful-run contract
- The first revision made manual banner completion truthful: generation or
  persistence failure propagates to the caller and cannot render as Completed.
- Manual banner execution stays inside `TaskRegistry`, but its API waits on the
  registry run token so persistence failures return an explicit error instead
  of being presented as completed.
- Settings uses the single completion response rather than global polling, and
  Agents HQ refreshes once when persisted `dashboard_banner.generated_at`
  changes.
- Final compatibility semantics keep global `last_run` as latest attempt;
  Dashboard Banner alone presents `last_success` or persisted `generated_at`.

### 2026-09-24 — Controlled historical-rights migration persistence
- Added a single-case migration service with canonical preview hashes, source
  SHA/ETag checks, append-only durable revisions, deterministic replacement
  IDs, conditional source supersession, exact write inventory, post-flight
  accounting controls, idempotent crash recovery, and hash-confirmed rollback.
- Cosmos cross-container atomicity is compensating: failures before any source
  supersession delete exact created replacements; partial supersession,
  dependency drift, failed compensation, or failed rollback always stops at
  `ATTENTION_REQUIRED` and never reports `VERIFIED`.
- Rollback is safe only from a fresh rollback preview, with no later
  dependencies; created legs are audit-superseded and originals are reactivated
  only when the migration still owns their supersession and CAS succeeds.
- Revised terminal persistence after Basher review: a lease-side terminal
  commit seal is now CAS-persisted before the cross-container journal CAS,
  blocking takeover until the bound terminal revision is durable or the owner
  releases. Recursive preview validation now recognizes nested withholding,
  FX-rate, FMV, fee, quantity, amount, and top-up numeric leaves while leaving
  non-financial strings untouched.

### 2026-09-24 — Guided historical-rights trust-boundary revision
- Replaced local-checksum authority with strict progress invariants plus
  service-journal reconciliation: an `applied` local state is skippable only
  when the durable journal is `VERIFIED` and its case, preview hash, validated
  embedded preview, and target identity exactly match the guided artifact.
- Kept no-write dispositions explicitly local and non-authoritative; they are
  accepted only with complete case/outcome/hash-bound artifacts and can never
  assert a ledger write.
- Rejected blank repeatable filters, recursively redacted exported
  credential-like keys, failed closed on secret-bearing guided inputs, and
  corrected completed/failed/pending accounting while preserving failed-case
  retry and crash recovery.
- Added adversarial regression coverage; 156 comprehensive migration,
  backup, and archive tests pass with compile/import/help, independent probes,
  NUL, and scoped hygiene checks clean.

### 2026-09-23 — Monitoring gate replacement normalization
- Persisted `scheduler.agents` is replacement state, not a partial patch: every effective load/reload rebuilds exactly the five member gates.
- Only explicit booleans survive normalization; missing blocks, malformed blocks, missing members, and non-boolean members default to enabled, so a stale in-memory `false` cannot survive a replacement reload.
- Settings saves replace only `scheduler.agents` while preserving unrelated scheduler fields, and dashboard controls must be natively/ARIA disabled with a distinct `Deactivated globally` 409 state.

### 2026-09-23 — Cross-account FIFO aggregation
- Consolidated symbol holdings must preserve FIFO independently per account; a sale or transfer-out can consume only that account's lots.
- Aggregate remaining shares and FIFO residual cost basis are sums of account residuals, and aggregate average cost is residual basis divided by aggregate remaining shares; never run FIFO over a pooled cross-account lot queue.
- Zero-cost scrip remains in the aggregate share denominator, while incomplete-cost holdings retain their explicit incomplete status.

### 2026-09-22 — Scrip FMV authority boundary
- Corporate-action create and group correction must share one fail-closed normalizer for `SHARE_ACQUISITION` FMV; client-provided `cost_basis_status` is advisory and must be replaced by the server-derived state.
- Blank authoritative EUR FMV is `INCOMPLETE`, explicit zero is `ZERO_COST`, and a positive finite value is `COMPLETE`; negative, non-finite, and malformed supplied amounts are validation errors rather than zero.
- For non-EUR share FMV, `gross.eur_amount` is the authority. A valid native amount without EUR conversion remains preserved but incomplete.

### 2026-09-20 — Legacy `_unassigned` backup round-trip (2026-09-20T16:32:21Z implementation)
- Backup dependency closure must treat `_unassigned` as a virtual account partition, not as a missing account document: exports must omit synthetic account creation and imports must accept the reference.
- The exemption belongs in the shared dependency validator used by validate, dry-run, apply preflight/recheck, and postflight; every other account ID remains subject to strict existence checks.
- **Implementation:** Added `LEGACY_ACCOUNT_SENTINEL` constant and `_is_supported_account_reference()` helper to `backend/src/backup/dependency_closure.py`; updated `close_dependencies()` and `validate_dependency_closure()` to accept `_unassigned` without requiring account document existence.
- **Validation:** 47 focused dependency closure tests passed; 64 broader backup/infrastructure tests passed; 3 unrelated deprecation warnings; diff hygiene clean.

### 2026-09-20 — Production Blob tag authorization incident
- `Storage Blob Data Contributor` permits Blob read/write/delete/lease operations but does not include the distinct Blob index-tag `tags/write` data action.
- Azure SDK `upload_blob(..., tags=...)` sends tags with the immutable `PutBlob`; production therefore returned `403 AuthorizationPermissionMismatch` even though lock creation, lease, reads, listing, and untagged writes succeeded.
- Preserve tagged retention without broad roles by assigning a custom tag-write-only data role at the exact container scope alongside Blob Data Contributor.
- Sanitized Blob failures should identify the storage operation, path category, HTTP status, Azure error code, and request ID while omitting payloads and full object names.

### 2026-09-20 — Production backup schema alignment
- The first production backup image failed because strict backup projections lagged known persisted shapes: security migration provenance, imported ledger `company_name`/`warnings`, and the runtime `pricing_cache` field.
- Option-position provenance `source.activity_id` was also an unsafe opaque-token false positive; identifier exemptions must be narrow and key-specific rather than weakening recursive secret scanning.
- Production validation should reuse Container Apps Job secret references through a read-only execution override and report only section, hashed logical identity, issue category, field names, counts, and archive size.

### 2026-09-20 — Symbol Details holding unrealized P&L
- Added nullable `current_value_eur`, `unrealized_pnl_eur`, and `unrealized_pnl_pct` to the Symbol Details `portfolio` response.
- Symbol Details and Symbols Overview now share one valuation helper backed by cached `pricing_cache.price_eur`; no quote or FX provider calls were added.
- Unrealized P&L uses the FIFO residual `remaining_cost_basis_eur`; zero-cost holdings retain numeric absolute P&L while percentage remains null, and closed/unpriced holdings remain null-valued.

### 2026-09-20 — Automatic-backup single-source cleanup
- A removed public status surface must also be removed from internal services and tests; leaving an unreachable presenter creates a misleading second authority even without production callers.
- Scheduler tests should assert durable Blob health/run/latest records and actual scheduled/manual outcomes directly, rather than reconstructing those records through a presentation method.

### 2026-09-22 — Dashboard run-state concurrency
- Dashboard execution state must be keyed by a server run UUID, not only by agent: same-agent runs for different symbols can finish out of order without cross-contaminating symbol/error state.
- All run creation, completion, snapshotting, and retention happen under one `threading.Lock`; completion is guarded by run ID and running state.
- Per-agent status deterministically reflects the newest-started retained attempt, while `last_run` is separate sticky successful-completion state and survives later running/failed attempts.
- Retain a bounded newest set of completed process-local runs while exempting active runs; clients poll their returned run ID and never equate accepted enqueue with success.

### 2026-09-19 — Frontend automatic-backup status contract revision
- `last_scheduled_success` is a run-record object and `latest_changed_archive` is an archive-pointer object; frontend status types must preserve those shapes rather than coercing them to strings.
- Backup status UI now formats selected scalar fields defensively, exposes failed last-attempt detail, and uses explicit placeholders for absent or partial state without ever rendering raw objects.
- Response-shaped tests should execute the production formatters against populated, empty, partial, and failure payloads, not merely search component source for field names.

### 2026-09-19 — Implementación de backup lógico y restore create-only
- El ZIP v1 usa un conjunto fijo de nueve entradas, JSON canónico, checksums ordenados y validación previa de traversal, duplicados, colisiones de mayúsculas, symlinks, profundidad, expansión, tamaños y secretos recursivos.
- Las posiciones de opciones se exportan como autoridad separada, pero durante restore se materializan dentro del `symbol_config` creado; añadir posiciones a un config ya existente queda bloqueado porque create-only no permite `replace`.
- El import persiste el journal antes del primer write de usuario, usa `create_item`, verifica el estado final y compensa en orden inverso; cualquier compensación incompleta termina en `PARTIAL_REQUIRES_ATTENTION`.
- La publicación Blob usa `DefaultAzureCredential` mediante import lazy, lease renovable, objeto inmutable, descarga/verificación antes de `latest`, CAS y gate por fecha local/DST.
- No existe guard operator/admin en FastAPI; por seguridad se omitió `POST /api/backups/automatic/run` y se dejó el run manual en el entrypoint del Container Apps Job.

### 2026-09-19 — Backup diario condicionado en Azure Blob
- El runtime productivo combina API y scheduler en una única Container App y depende de una sola réplica; para backups durables se eligió un Container Apps Job separado, con lease Blob y estado idempotente.
- Container Apps Jobs evalúa cron en UTC. Para respetar `00:15` en una zona IANA (`Europe/Madrid` por defecto) con DST, el Job se activa periódicamente y un gate durable ejecuta una sola vez por fecha local, con catch-up el mismo día.
- El cambio se detecta por hash del dataset lógico canónico antes de ZIP/cifrado; timestamps de export, run IDs, orden, metadata ZIP y nonce quedan fuera. Comparar ZIPs produciría falsos cambios.
- Los ZIP cambiados son objetos inmutables; `latest` se actualiza por ETag/CAS solo tras verificar el upload y puede reconstruirse desde catálogo/blobs.
- Defaults acordados: 35 días de copias cambiadas, 12 anchors mensuales, soft delete/versioning 14 días, staging 1 día y WORM solo por obligación regulatoria.

### 2026-09-19 — Revisión del contrato de backup/import de usuario
- Aprobado con refinamientos el enfoque de backup lógico: holdings bursátiles se reconstruyen desde el ledger completo, mientras que `symbol_config.positions` debe exportarse porque conserva lifecycle, notas, paper state e IDs no derivables.
- Detectada configuración manual persistida que debe clasificarse expresamente en la allowlist: `app-config.calendar_sync` y `app-config.agent_trace.enabled_types`.
- Un archivo de backup no debe representar posiciones dos veces (`symbol-configs` y `option-positions`); debe existir una sola autoridad por registro dentro del ZIP.
- El import seguro por defecto es dry-run + create-only/skip-identical, sin upsert. El writer actual del ledger no es apto para restore porque su auto-reparación puede purgar tombstones/cadenas VOIDED o SUPERSEDED.
- Cualquier apply sobre un destino vivo requiere quiescencia de schedulers/escritores, journal durable, CAS por documento y rollback compensatorio verificable; ETags por sí solos no impiden inserciones concurrentes entre fases.

### 2026-09-11 — Paper positions simplified to a position-only toggle
- Reverted movement-side `is_paper` plumbing from manual creation/correction/duplicate detection so paper status lives only on the symbol position document, per direct user direction.
- Added a dedicated toggle endpoint in `backend/web/app.py:3300` (`PATCH /api/symbols/{symbol}/positions/{position_id}/paper`) backed by `backend/src/cosmos_db.py:703`, instead of faking/linking paper movements.
- Added `coverage_status = "paper"` in `backend/src/portfolio/option_linkage_service.py:407` and suppressed linkage warnings for paper positions so they disappear from the unlinked-warning bucket without affecting real-economics totals.

### 2026-09-11 — Paper positions + economics movement drilldown
- Implemented paper-position persistence and movement parity across `backend/web/app.py`, `backend/src/cosmos_db.py`, `backend/web/portfolio_routes.py`, and `backend/src/portfolio/cosmos_portfolio.py`.
- Added `option_position_id` filtering to the movements API and wired the economics drilldown UI in `frontend/src/lib/portfolio-api.ts` and `frontend/src/components/EconomicsView.tsx`.
- Propagated `is_paper` through linkage/report layers in `backend/src/portfolio/option_linkage_service.py`, `backend/web/app.py`, `frontend/src/types/economics.ts`, and `frontend/src/types/portfolio.ts`.
- Added paper-aware UX in `frontend/src/components/OptionLinkageBadges.tsx`, `MovementDetailDialog.tsx`, `AddPositionForm.tsx`, `AddMovementDialog.tsx`, and `EconomicsOverviewView.tsx`.
- No intentional spec deviations in backend contract scope; frontend implementation detail choices are recorded in `.squad/decisions/inbox/livingston-paper-positions-impl.md`.

### 2026-12-04 — Buyback corrections after manual closure
- The detail editor and BFF already forward buyback corrections, but Cosmos
  incorrectly required `rolled_to`; an ordinary buyback closure persists
  `status="closed"` and `close_reason="manual"` without creating a roll link.
- Allow that exact manual-closure shape in addition to the existing roll-link
  rule. Active, assigned, expired, and unspecified non-rolled closures remain
  rejected; corrections preserve closure timestamps, source, paper state,
  contract count, roll ancestry, and unrelated positions.
- Zero and previously absent/null costs round-trip through persistence and the
  refreshed detail display. Buyback edits remain position metadata: Economics
  continues using linked ledger amounts, not the corrected display value.
