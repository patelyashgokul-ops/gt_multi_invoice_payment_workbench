"""Read-only adapter for the Community receipt and invoice journal items."""

from odoo.tools import SQL
from odoo.exceptions import ValidationError


def receivables(move):
    move.check_access('read')
    lines = move.line_ids
    lines.check_access('read')
    return lines.filtered(lambda line: line.account_type == 'asset_receivable')


def receipt(rec):
    p = rec.payment_id
    p.check_access('read')
    move = p.move_id
    credit = receivables(move)
    cur = rec.currency_id
    customer = rec.partner_id.commercial_partner_id
    if (not customer or p.company_id != rec.company_id or move.company_id != rec.company_id
            or p.partner_id.commercial_partner_id != customer
            or p.payment_type != 'inbound' or p.partner_type != 'customer'
            or p.journal_id.type != 'bank' or p.payment_method_line_id.code != 'manual'
            or p.state not in p._valid_payment_states() or move.state != 'posted'
            or move.reversed_entry_id or any(m.state == 'posted' for m in move.reversal_move_ids)
            or not p.outstanding_account_id or p.currency_id != cur or not p.date
            or move.journal_id != p.journal_id or len(move.line_ids) != 2
            or p.outstanding_account_id not in move.line_ids.account_id
            or p.payment_method_line_id.journal_id != p.journal_id
            or cur.compare_amounts(p.amount, 0) <= 0
            or len(credit) != 1 or (credit.currency_id and credit.currency_id != cur)
            or credit.partner_id.commercial_partner_id != customer or not credit.account_id.reconcile
            or credit.account_id == p.outstanding_account_id
            or credit.reconciled or cur.compare_amounts(credit.amount_residual, 0) >= 0
            or cur.compare_amounts(credit.balance, -p.amount)
            or cur.compare_amounts(credit.amount_residual, credit.balance) < 0):
        raise ValidationError(rec.env._("Select an unreversed posted manual bank receipt with open customer credit."))
    return dict(company=rec.company_id.id, customer=customer.id, currency=cur.id, rounding=cur.rounding,
                payment=p.id, journal=p.journal_id.id, move=move.id, payment_date=str(p.date), accounting_date=str(move.date),
                credit=credit.id, account=credit.account_id.id, available=cur.round(-credit.amount_residual))


def invoice_data(rec, inv, terms, source):
    cur = rec.currency_id
    if (inv.company_id != rec.company_id or inv.commercial_partner_id.id != source['customer']
            or inv.move_type != 'out_invoice' or inv.state != 'posted' or inv.currency_id != cur
            or not terms or any(t.account_id.id != source['account'] or t.display_type != 'payment_term'
                                or (t.currency_id and t.currency_id != cur)
                                or t.partner_id.commercial_partner_id.id != source['customer']
                                or cur.compare_amounts(t.amount_residual, 0) < 0 for t in terms)):
        raise ValidationError(rec.env._("Check posted customer invoice, company, currency and receivable account."))
    items = sorted((dict(line=t.id, due=str(t.date_maturity or inv.invoice_date or t.date),
                         open=cur.round(t.amount_residual)) for t in terms
                    if not t.reconciled and cur.compare_amounts(t.amount_residual, 0) > 0),
                   key=lambda t: (t['due'], t['line']))
    balance = cur.round(sum(t['open'] for t in items))
    if not items or cur.compare_amounts(balance, inv.amount_residual):
        raise ValidationError(rec.env._("Remove settled invoices or check inconsistent receivable installments."))
    term = inv.invoice_payment_term_id
    row = dict(invoice=inv.id, date=str(inv.invoice_date or inv.date), terms=items, open=balance,
               offer=0., deadline=False, required=balance, payment_term=term.id)
    taxes = inv.invoice_line_ids.tax_ids
    cash_taxes = taxes.filtered(lambda t: t.tax_exigibility == 'on_payment')
    if any(t.tax_exigibility == 'on_payment' and t not in taxes for t in inv.line_ids.tax_line_id):
        raise ValidationError(rec.env._("Grouped cash-basis taxes require separate accounting review."))
    if cash_taxes:
        row.update(cash_basis_journal=rec.company_id.tax_cash_basis_journal_id.id,
                   cash_basis_taxes=sorted([[t.id, t.amount, t.cash_basis_transition_account_id.id]
                                            for t in cash_taxes]))
        if (term.early_discount or not rec.company_id.tax_exigibility
                or not rec.company_id.tax_cash_basis_journal_id
                or any(t.tax_exigibility == 'on_payment' and not t.cash_basis_transition_account_id for t in taxes)):
            raise ValidationError(rec.env._("Check cash basis setup. Combined cash basis and discounts are unsupported."))
    if term.early_discount:
        if (len(terms) != 1 or term.early_pay_discount_computation != 'included'
                or not rec.company_id.account_journal_early_pay_discount_loss_account_id
                or inv.invoice_cash_rounding_id or any(t.amount_type != 'percent' for t in taxes)):
            raise ValidationError(rec.env._("Use a single included discount term with standard percentage taxes and a loss account."))
        row.update(deadline=str(terms.discount_date) if terms.discount_date else False,
                   percentage=term.discount_percentage, days=term.discount_days,
                   taxes=sorted(taxes.ids), loss=rec.company_id.account_journal_early_pay_discount_loss_account_id.id)
        if (terms.discount_date and inv.invoice_date
                and inv._is_eligible_for_early_payment_discount(cur, rec.payment_id.date)
                and not cur.compare_amounts(balance, terms.balance)):
            required = cur.round(terms.discount_amount_currency)
            if cur.compare_amounts(required, 0) <= 0 or cur.compare_amounts(required, balance) >= 0:
                raise ValidationError(rec.env._("Check the posted discounted payment amount."))
            offer = cur.round(balance - required)
            parts = inv._get_invoice_counterpart_amls_for_early_payment_discount(
                [dict(aml=terms, balance=-balance, amount_currency=-terms.amount_residual_currency)], offer)
            if parts['exchange_lines'] or parts['term_lines']:
                raise ValidationError(rec.env._("This discount requires unsupported accounting adjustments."))
            row.update(required=required, offer=offer, adjustment=sorted(
                [[kind, val['account_id'], cur.round(val['balance'])]
                 for kind, values in parts.items() for val in values]))
    return row


def invoices(rec, moves, source, skip=False):
    grouped = receivables(moves).grouped('move_id')
    result = {}
    for inv in moves:
        terms = grouped.get(inv)
        try:
            result[inv.id] = invoice_data(rec, inv, terms, source)
        except ValidationError as exc:
            if not skip or (terms and len(terms.account_id) > 1):
                raise ValidationError(rec.env._("%(invoice)s — %(reason)s", invoice=inv.display_name, reason=str(exc))) from exc
    return result



def lock(records, *, shared=False):
    """Never wait while holding a partial lock set."""
    if not records:
        return
    records.check_access('read' if shared else 'write')
    records.flush_recordset()
    rows = records.env.execute_query(SQL(
        "SELECT id FROM %s WHERE id IN %s ORDER BY id %s SKIP LOCKED",
        SQL.identifier(records._table), tuple(records.ids), SQL("FOR SHARE") if shared else SQL("FOR UPDATE")))
    if len(rows) != len(set(records.ids)):
        raise ValidationError(records.env._("Allocation or accounting data is busy or missing. Reload and retry."))
    records.invalidate_recordset()
