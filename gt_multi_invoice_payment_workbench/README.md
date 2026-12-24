# Multi-Invoice Payment Workbench

Golok Technology · Odoo 20 Community · 20.0.1.0.0 · OPL-1

Apply an existing customer bank receipt to one or more posted customer invoices. Review the amounts first. Only **Execute Allocation** changes the accounts. Odoo maintains the journal items, matches, residuals and payment states.

## Set up

1. Back up the database and filestore. Put the complete `gt_multi_invoice_payment_workbench` folder in your custom addons path. Restart Odoo, update the Apps list, clear the Apps filter and install **Multi-Invoice Payment Workbench**. It depends on **Invoicing** (`account`). Use a working Odoo PDF renderer for printing.
2. Configure a bank journal with a manual inbound method and an outstanding receipts account. Check a posted customer payment. Its entry needs two items, one on the outstanding account and one open credit on a different, reconcilable receivable account. Confirm the journal setup with your accountant before posting receipts.
3. Give internal accountants **Payment Workbench User** and native Invoicing access. Users see their own allocations. **Payment Workbench Manager** can review other preparers’ records in active, permitted companies. Native document visibility still applies. Execution requires write access to payments, moves and items, creation rights for partial and full matches and permission to post any adjustments.

## Allocate a receipt

1. In Invoicing, open **Customers → Payment Workbench → New**. Select the company, commercial customer and existing receipt. The available amount is the open receivable credit. A $10,000 receipt with $3,000 already matched offers $7,000. To change a saved receipt, cancel the allocation and start another.
2. Click **Load Outstanding Invoices**. Check the customer, dates and open balances. Deselect invoices to exclude. Each invoice may have several due installments.
3. Choose a method. After changing automatic selections or priorities, run **Auto Allocate** again.

| Method | How cash is applied |
| --- | --- |
| Oldest due first | Earliest open installment across the selection, then invoice date and record order. |
| Newest invoice first | Latest invoice date first, then higher invoice ID. Within an invoice the earliest installment comes first. |
| Custom priority | Lower numbers first. Give invoices distinct numbers for an explicit order. |
| Discount first | Fund eligible offers in deadline order, larger discounts first on a tie. Apply remaining cash by maturity. This does not guarantee maximum savings. |
| Manual | Enter cash per invoice and save. For a $1,500 receipt, entering $500 on each of three $1,000 invoices leaves $500 open on each. Cash follows maturity within each invoice. |

4. Compare available credit, cash, discount and settlement. Settlement equals cash plus recognized discount. **Credit left** stays on the original receipt for another allocation. Selected outstanding excludes deselected invoices. Clear manual cash before deselecting, or use **Reset Allocation** to clear the entire proposal before switching methods.
5. Choose **Prepare Allocation** to freeze the proposal for review. This does not reserve credit. Use **Return to Draft** to edit. Verify the amounts and receipt again before confirming **Execute Allocation**. After a timeout, reload and check the existing record for an execution reference before retrying.

## Discounts and tax

Use Discount first or enter exactly the required cash in Manual. A qualifying 2% offer on $1,000 needs $980. The remaining $20 is posted through a separate balanced adjustment using Odoo’s discount calculation. Ordinary automatic methods allocate the gross balance. An expired offer or insufficient credit leaves ordinary unpaid balances open.

Eligibility uses the receipt date and the posted deadline. The invoice must still be fully open with a single included early-payment term, a configured discount loss account, no invoice cash rounding and only standard percentage taxes if taxed. Exchange and additional payment-term adjustments are unsupported. Ordinary proportional cash-basis tax requires enabled cash-basis accounting, a journal and transition account. Combined discount and cash-basis treatment and grouped cash-basis taxes are unsupported.

## History and printing

Search by allocation, invoice, payment reference or execution key. An executed record preserves the original matches and amounts. Live balances may change later. **Refresh Status** checks original match identities. List filters show the last check. Partial removal means some matches survive. Full removal means all original matches are gone, even if the invoices were matched again. **Receipt reversed** covers cancellation or a posted reversal. Disrupted discount matches need review. Observation times identify checks, not the time or author of a reversal.

**Review Reversal** opens native entries for a workbench manager who also has Accounting Manager, move write and native unreconciliation permissions. Compare the recorded match IDs, other settlements, taxes, lock dates and adjustment entries before taking any native action. The button itself changes nothing. Refresh afterward.

**Print Summary** shows selected invoices. Draft and ready documents are previews. Executed summaries use historical amounts and check match status again. These internal documents are neither bank receipts nor tax invoices.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Receipt missing | Check active company, customer, currency, bank method, posted entry and open credit. Reversed or exhausted receipts cannot fund a plan. |
| No invoices | Check posting, positive outstanding, company, commercial customer, currency, matching receivable account and document access. Already loaded invoices are skipped. |
| Credit smaller than payment | Review existing native matches on the receipt. Only the remaining amount can be allocated. |
| Stale or busy | Reload. Return to draft, remove settled lines, refresh outstanding and correct manual cash or run Auto Allocate. Review and prepare again. If credit is exhausted, cancel the proposal. |
| Missing discount | Compare receipt date, term, prior payments, tax setup and exact cash required. Never enter an arbitrary write-off. |
| Execution refused | Check posting rights, lock dates, journal and tax configuration with your accountant. Leave posted entries intact. |
| Invoice still in payment | Receivable settlement and bank clearance are separate. Review native payment and bank reconciliation status. |
| Matches removed | Compare current balances with history and request manager review before applying further cash. |
| Record or report unavailable | Confirm active company, ownership, groups and native access. Cancelled proposals cannot print. Refresh changed proposals. |
| Foreign currency | Only company currency is supported. Use the appropriate native accounting workflow for other currencies. |

## Operating limits and maintenance

Use one company, one commercial customer and one receivable account per allocation. Vendor bills, credit note netting, cash journals, exchange differences, arbitrary discounts, payment creation, gateway and bank imports are outside this workflow. Large batches can take time. Keep the browser open and check the saved result before starting another allocation.

Test updates against a restored backup first, especially after Odoo accounting changes. Update the module through Apps and verify existing plans, match IDs and reports. Older records without stored customer labels or receipt face amounts use the linked records for those details. Export required summaries and retain backups before uninstalling. Uninstall removes custom plans and audit history. Standard accounting matches remain. Reinstallation does not restore custom history.

For support or a demonstration, email [Golok Technology](mailto:patelyash.gokul@gmail.com) at patelyash.gokul@gmail.com. Include the module version, steps and redacted error message. Keep credentials and customer data private.
