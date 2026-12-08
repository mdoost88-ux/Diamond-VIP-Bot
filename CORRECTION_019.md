# Diamond VIP Bot — Correction 019

Base: `fix/018-vip` (commit `c7974aee0b4ee8a6a05f74242560c1a8c037251a`)

This document is the implementation checklist for release 019. It is not a claim that the listed behavior has already been implemented.

## Release invariants
- Keep the client-facing bot name and branding unchanged.
- Scope remains series and episodes only; do not introduce movie/general-content flows.
- Do not change bot tokens, database credentials, environment variables, hosting settings, or production data.
- Preserve the 018 branch and deployed runtime unchanged.
- All dates shown to users/admins use Jalali (Solar Hijri) formatting.
- Prefer editing the existing Telegram message for menus/status updates; send a new message only when delivering an actual media file or when Telegram API constraints require it.
- Never require users/admins to stop the bot or repeat /start to escape a page or continue a workflow.

## 1. Global navigation and recovery
- Audit every customer and admin screen, callback route, reply-keyboard action, upload/payment flow, report, pagination view, and error state.
- Every page must provide a context-correct Back action and a Main Menu action. Admin pages must also provide Admin Panel.
- Back returns to the actual parent page, preserving relevant page/filter/search/flow state; it must not blindly restart the bot or discard received files.
- Home/Admin Panel actions clear only transient flow state, not durable orders, uploads, receipts, or saved selections.
- Every failed send/edit/callback path must remain recoverable with Retry, Back, Main Menu, and (for admins) Admin Panel; show diagnostic detail when safe/available.
- Unknown or stale callback data must be acknowledged and lead to a safe recoverable screen rather than leaving a spinner or dead-end.
- Pagination must edit the existing menu message and preserve the selected series/filter; no duplicate menu messages.
- Audit cancellation paths for purchases, receipts, VIP selection, customer edits, and episode upload. Confirm before destructive cancellation.
- No screen may require /start as its only exit.

## 2. Customer file / unified customer directory
- Replace duplicated customer/report entry points with one searchable Customers area (numeric Telegram ID, display name, username).
- Customer dossier: account/status, all receipts/orders, one-off series purchases, VIP subscription periods, quota and selections, source-linked access, accessible series, episode inventory, delivery history, financial totals, and admin audit history.
- Provide a complete customer report and safe navigation back to search/results.
- Admin edits to allowed customer/order/subscription/quota/access fields require authorization, reason, confirmation for sensitive operations, and immutable audit events.
- Keep one canonical record per fact; other screens are views over the same records, not duplicate ledgers.

## 3. Source-linked entitlements and receipt handling
- Model each access grant as an entitlement linked to its exact source transaction/receipt and, for VIP, its subscription period.
- Deleting a receipt revokes only entitlements created by that receipt: a one-off receipt affects only its purchased series; a VIP receipt affects only entitlements attributable to that subscription period.
- Do not revoke unrelated purchases, other VIP periods, or independent access.
- Keep delivery history after receipt deletion.
- Receipt deletion and financial/statistical correction must be atomic, idempotent, and impossible to double-subtract.
- Distinguish ordinary order cancellation/status correction from receipt deletion and actual refund. Do not silently revoke a paid entitlement on a routine status edit. Actual refunds require reason, confirmation, and a separate ledger event.
- Archive deletion must support every receipt type/status (real, fake, other) and update finance and sales totals accurately.

## 4. VIP and one-off series access
- VIP selection quota is 3 series per subscription month (1 month=3, 2=6 ... 12=36); quota is available only during that period.
- Deduct exactly one quota unit when a series is selected; selections cannot be swapped/replaced.
- If fewer eligible series exist than remaining quota, show only the available series.
- Renewal creates a new period/quota; unused quota does not transfer.
- Once selected during an active VIP period, access to all existing and future episodes of that series continues through the series finale even if the VIP period expires.
- A paid one-off series purchase grants permanent access to all existing and future episodes of that series.
- Access checks must be derived from valid source-linked entitlements, not from a global user flag or an unrelated receipt.

## 5. Series and episode administration
- Admin creates a series, specifies planned episode count, and sees suggested price = episode count × 1,500 toman, with automatic and manual price choices.
- Bulk upload supports early completion when fewer files than planned are received. Save every received file; never discard partial uploads on early finish.
- Admin can inspect received files in the series archive during upload.
- Upload status updates should edit the existing prompt/message where possible.
- Keep upload state durable and make safe exit/re-entry possible without losing received files.
- Series-only domain: do not add movie flows.

## 6. Customer series browser
- Main customer menu contains “🎬 مشاهده سریال‌ها”; it opens the accessible series list directly.
- “مدیریت سریال‌ها” belongs in the admin panel only.
- Compact episode browser, maximum 10 episode-number buttons per page.
- Episode numbers are the only episode-selection buttons; tapping one sends the actual stored media file.
- Previous/Next pagination edits the same menu message; show accurate episode/page numbers and omit/disable impossible directions.
- Provide Back to series list and Main Menu.
- The file delivery message is separate by necessity; the list/pagination message should not multiply.
- Respect source-linked purchase/VIP entitlement on every selection.

## 7. Delivery ledger, customer confirmation, and retry
- Log every delivery attempt against customer, source entitlement/receipt, series, episode, Telegram message/file identifiers, timestamp, outcome, and error details.
- Separate states: sent successfully, failed, queued/pending, retry required, customer-confirmed, and unknown/unverifiable.
- Telegram send success is not proof that the customer viewed or downloaded the file.
- Add a small “✅ دریافت کردم” action to each delivered episode. Store the customer's self-confirmation and timestamp; do not describe it as verified download/view.
- For historical purchases, reconstruct past delivery states only from actual stored evidence. If evidence is absent, mark unknown; never infer received.
- Where historical message identifiers are available, expose confirmation for past delivered episodes.
- Retry failed items individually, retry all failed items, and deliver remaining episodes. Do not resend already successful/confirmed episodes unless the admin explicitly selects them.
- Preserve every prior attempt; a retry creates a new event.
- Receipt deletion revokes access but never erases delivery history.

## 8. Admin panel structure
Use one compact admin entry point:
1. Customers
2. Finance and Sales
3. Series and Episodes
4. VIP Subscriptions
5. Management Reports
6. Settings and Admin Permissions

- Customer-specific purchase, VIP, quota, access, and delivery facts live in the customer dossier and link to Finance where appropriate.
- Finance owns receipts, orders, one-off sales, VIP revenue, refunds, and ledger totals.
- Management Reports show aggregated metrics without duplicating source records.
- Series/Episodes owns catalog and upload operations.
- Settings owns administrator permissions and audit controls.
- Preserve all historical records when consolidating duplicate menus/reports.
- Export to spreadsheet may be added if it does not compromise the core flows.

## 9. Global back-navigation audit
Explicitly verify:
- Series list → Main Menu
- Episode list → Series list
- Purchase/checkout → previous step and Main Menu
- VIP pricing/terms → previous step and customer panel
- Admin submenus → parent section and Admin Panel
- Customer dossier → customer search/results
- Finance/report detail → Finance/Admin Panel
- Episode upload → safe exit with received files preserved
- Failed media send → Retry, Back, Main Menu, Admin Panel for admins, and safe error detail
- Any other existing page/callback discovered during source audit.

## 10. Required validation before release
- Python syntax/compile check and all existing regression tests.
- Database migration tests against a copy of an 018 database; verify no destructive schema/data changes.
- Access tests: two independent purchases, multiple VIP periods, receipt deletion, refund, and unrelated entitlements.
- Financial tests: idempotent receipt deletion, no double subtraction, correct daily/monthly/custom-range totals, one-off vs VIP separation.
- Delivery tests: success/failure/retry, no duplicate retry of successful items, preserved event history, customer confirmation, historical unknown state.
- Navigation tests for every callback/page and every failure/cancel path; assert no dead end and no forced /start.
- Upload tests: partial batch, early finish, interrupted flow, safe exit/re-entry, and preservation of received files.
- Pagination tests: 0, 1, 10, 11, and multiple-page episode counts.
- End-to-end Telegram testing is required in addition to static/AST tests. A passing static test suite alone is not proof of correct runtime behavior.

## Completion policy
Do not label 019 complete until code changes, migrations, tests, and an implementation-vs-checklist audit are complete. Do not merge the draft PR or deploy to hosting without the user's separate explicit instruction.
