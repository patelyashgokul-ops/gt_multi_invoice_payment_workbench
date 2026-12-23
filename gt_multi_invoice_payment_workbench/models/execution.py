"""Execution service. The caller retains transaction ownership throughout."""
from contextvars import ContextVar
from math import isfinite
from uuid import uuid4

from odoo import Command, api, fields, models, _
from odoo.exceptions import AccessError, ValidationError

from . import native

# Never deserialize an amount cap from an RPC context. Only the exact pair
# inside this cursor's native reconciliation call may use a virtual debit.
_caps = ContextVar('gt_payment_caps', default=None)


class MoveLine(models.Model):
    _inherit = 'account.move.line'

    def _prepare_reconciliation_plan(self, plan, amls_values_map, shadowed_aml_values=None):
        scope = _caps.get()
        if scope and scope[0] is self.env.cr:
            cap = scope[1].get(frozenset(plan['amls'].ids))
            if cap:
                debit, amount = cap
                amls_values_map = dict(amls_values_map)
                amls_values_map[debit] = dict(amls_values_map[debit], amount_residual=amount,
                                              amount_residual_currency=amount)
        return super()._prepare_reconciliation_plan(plan, amls_values_map, shadowed_aml_values)


def require(condition):
    if not condition:
        raise ValidationError(_("Accounting verification failed. Refresh balances and check the native matches."))


def reconcile(pairs, currency):
    # Each debit appears once per batch. Preserve core's shared virtual
    # credit so later pairs can consume only the outstanding remainder.
    caps = {}
    groups = []
    remaining = {}
    for debit, credit, amount in pairs:
        available = remaining.setdefault(credit.id, -credit.amount_residual)
        require(isfinite(amount) and amount == currency.round(amount) and amount > 0
                and currency.compare_amounts(available, amount) >= 0
                and currency.compare_amounts(debit.amount_residual, amount) >= 0
                and debit.currency_id == credit.currency_id == currency
                and debit.company_id == credit.company_id and debit.account_id == credit.account_id
                and debit.partner_id.commercial_partner_id == credit.partner_id.commercial_partner_id)
        remaining[credit.id] = currency.round(available - amount)
        groups.append(debit + credit)
        caps[frozenset(groups[-1].ids)] = debit, amount
    token = _caps.set((currency.env.cr, caps))
    try:
        currency.env['account.move.line']._reconcile_plan(groups)
    finally:
        _caps.reset(token)


class Execution(models.Model):
    _inherit = 'gt.payment.allocation'

    evidence = fields.Json(readonly=True, copy=False)
    actual_cash = fields.Monetary(readonly=True, copy=False)
    actual_discount = fields.Monetary(readonly=True, copy=False)
    actual_settlement = fields.Monetary(readonly=True, copy=False)
    receipt_after = fields.Monetary(readonly=True, copy=False)
    selected_after = fields.Monetary(readonly=True, copy=False)
    _unique_execution = models.Constraint('UNIQUE(execution_key)', 'Execution reference already used.')
    _complete = models.Constraint(
        "CHECK ((state IN ('executed','reversed')) = (execution_key IS NOT NULL) AND "
        "(execution_key IS NULL OR (executed_by IS NOT NULL AND executed_at IS NOT NULL AND evidence IS NOT NULL)))",
        'Execution evidence is required.')

    can_execute = fields.Boolean(compute='_compute_can_execute')

    @api.depends('state', 'line_ids.invoice_id', 'payment_id')
    @api.depends_context('uid', 'company')
    def _compute_can_execute(self):
        for rec in self:
            rec.can_execute = (rec.state == 'ready' and rec.has_access('write')
                               and rec.company_id in rec.env.companies and rec.line_ids.has_access('write')
                               and rec.payment_id.has_access('write')
                               and (rec.line_ids.invoice_id | rec.payment_id.move_id).has_access('write')
                               and (rec.line_ids.invoice_id | rec.payment_id.move_id).line_ids.has_access('write')
                               and rec.env['account.partial.reconcile'].has_access('create')
                               and rec.env['account.full.reconcile'].has_access('create'))

    def _authorize(self):
        self._guard(('ready', 'executed'))
        self.line_ids.check_access('write')
        self.payment_id.check_access('write')
        moves = self.payment_id.move_id | self.line_ids.invoice_id
        moves.check_access('write')
        moves.line_ids.check_access('write')
        for model in ('account.partial.reconcile', 'account.full.reconcile'):
            self.env[model].check_access('create')
        return moves

    def action_execute_allocation(self):
        self.ensure_one()
        try:
            rec = self.with_context({}, allowed_company_ids=self.env.companies.ids)
            with self.env.cr.savepoint():
                rec._authorize()
                rec = rec.with_context(allowed_company_ids=rec.company_id.ids)
                rec._execute_locked()
                return dict(type='ir.actions.client', tag='display_notification', params=dict(
                    message=_("Allocation executed · %s", rec.execution_key), type='success',
                    next=dict(type='ir.actions.client', tag='reload')))
        except AccessError as exc:
            raise AccessError(_("Check allocation state, company and accounting permissions.")) from exc

    def _execute_locked(self):
        moves = self._authorize()
        if self.state == 'executed':
            return
        for records in (self.line_ids, self.payment_id, moves, moves.line_ids):
            native.lock(records)
        for config in (self.company_id, self.currency_id, moves.journal_id,
                       self.payment_id.payment_method_line_id, moves.invoice_payment_term_id,
                       moves.invoice_line_ids.tax_ids):
            native.lock(config, shared=True)
        self.env.invalidate_all()
        moves = self._authorize()
        plan = self._execution_plan()
        require(self.reviewed_by and self.reviewed_at and not self.execution_key
                and self.available_amount_snapshot == plan['available']
                and self.line_ids.company_id == self.company_id
                and moves.company_id == self.company_id and moves.line_ids.company_id == self.company_id
                and self.payment_id.journal_id.company_id == self.company_id)
        items = native.receivables(moves)
        by_id = {item.id: item for item in items}
        credit = by_id[plan['source']['credit']]
        old = items.matched_credit_ids | items.matched_debit_ids
        original = self._original(moves)
        # Under REPEATABLE READ, new IDs above these watermarks in the
        # company can only be our own transaction's new accounting records.
        watermarks = {name: self.env[name].search([('company_id', '=', self.company_id.id)],
                                                  order='id desc', limit=1).id or 0
                      for name in ('account.payment', 'account.move')}
        adjustments = {}
        pairs = []
        for step in plan['steps']:
            debit = by_id[step['line']]
            require(debit.move_id.id == step['invoice'])
            if step['discount']:
                adjustments[debit.id] = self._discount(debit, step['discount'])
            pairs.append((debit, credit, step['cash']))
        reconcile(pairs, self.currency_id)
        if adjustments:
            reconcile([(by_id[k], line, -line.balance) for k, line in adjustments.items()], self.currency_id)
        result = self._verify(plan, items, old, original, adjustments)
        allowed = result['caba'] + [a.move_id.id for a in adjustments.values()]
        for name, last in watermarks.items():
            domain = [('company_id', '=', self.company_id.id), ('id', '>', last)]
            if name == 'account.move':
                domain.append(('id', 'not in', allowed))
            require(not self.env[name].search(domain, limit=1))
        self._snapshot(result)

    def _original(self, moves):
        return (self.payment_id.amount, self.payment_id.date,
                {l.id: (l.balance, l.amount_currency, l.account_id.id, l.partner_id.id, l.date,
                        l.move_id.inalterable_hash) for l in moves.line_ids})

    def _discount(self, debit, amount):
        invoice = debit.move_id
        date = self.payment_id.date
        if not invoice._is_eligible_for_early_payment_discount(self.currency_id, date):
            raise ValidationError(_("Discount no longer eligible. Prepare again."))
        parts = invoice._get_invoice_counterpart_amls_for_early_payment_discount(
            [dict(aml=debit, balance=-debit.amount_residual,
                  amount_currency=-debit.amount_residual_currency)], amount)
        require(not parts['exchange_lines'] and not parts['term_lines'])
        details = [v for group in parts.values() for v in group]
        lines = [Command.create(dict(v)) for v in details]
        lines.append(Command.create(dict(name=_("Early payment discount"), account_id=debit.account_id.id,
                                         partner_id=debit.partner_id.id, balance=-amount)))
        entry = self.env['account.move'].create(dict(move_type='entry', date=date, line_ids=lines,
                                                     ref=_("Allocation %s", self.id)))
        if entry._get_violated_lock_dates(date, entry._affect_tax_report()):
            raise ValidationError(_("The discount accounting date is locked. Review the accounting period."))
        entry.action_post()
        counterpart = native.receivables(entry)
        rnd = self.currency_id.round
        require(entry.company_id == self.company_id and entry.date == date and len(counterpart) == 1
                and rnd(-counterpart.balance) == amount
                and sorted((l.account_id.id, rnd(l.balance)) for l in entry.line_ids - counterpart)
                == sorted((v['account_id'], rnd(v['balance'])) for v in details))
        return counterpart

    def _verify(self, plan, items, old, original, adjustments):
        self.env.invalidate_all()
        moves = items.move_id
        require(self._original(moves) == original)
        links = items.matched_credit_ids | items.matched_debit_ids
        require(old <= links)
        new = links - old
        expected = {}
        source = plan['source']
        for step in plan['steps']:
            key = step['line']
            expected[key, source['credit']] = step['cash']
            if step['discount']:
                expected[key, adjustments[key].id] = step['discount']
                require(adjustments[key].reconciled)
        require(len(expected) == len(new))
        rnd = self.currency_id.round
        details = {r['invoice']: dict(cash=0., discount=0., matches=[]) for r in plan['rows']}
        for link in new.sorted('id'):
            d, c = link.debit_move_id, link.credit_move_id
            amount = expected.pop((d.id, c.id), None)
            require(amount and link.company_id == self.company_id and not link.exchange_move_id
                    and all(rnd(a) == amount for a in (link.amount, link.debit_amount_currency,
                                                      link.credit_amount_currency)))
            detail = details[d.move_id.id]
            kind = 'cash' if c.id == source['credit'] else 'discount'
            detail[kind] = rnd(detail[kind] + link.amount)
            detail['matches'].append(dict(partial=link.id, full=link.full_reconcile_id.id, debit=d.id,
                                          credit=c.id, amount=link.amount, kind=kind,
                                          entry=c.move_id.id, reference=c.move_id.name))
        if not old and all(i.reconciled for i in new.debit_move_id | new.credit_move_id):
            require(all(p.full_reconcile_id for p in new))
        caba = moves.tax_cash_basis_created_move_ids.filtered(lambda m: m.tax_cash_basis_rec_id in new)
        for invoice in new.debit_move_id.move_id:
            if invoice.line_ids.filtered(lambda l: l.tax_line_id.tax_exigibility == 'on_payment' and l.balance):
                require(invoice in caba.tax_cash_basis_origin_move_id)
        affected = moves | caba | self.env['account.move'].browse([a.move_id.id for a in adjustments.values()])
        require(all(m.state == 'posted' and m.company_id == self.company_id
                    and self.currency_id.is_zero(sum(m.line_ids.mapped('balance'))) for m in affected))
        after = {t['line']: t['open'] for r in plan['rows'] for t in r['terms']}
        after.update({s['line']: s['after'] for s in plan['steps']})
        after[source['credit']] = -plan['remaining']
        for item in items:
            require(rnd(item.amount_residual) == rnd(item.amount_residual_currency) == after.get(item.id, 0)
                    and item.reconciled == self.currency_id.is_zero(item.amount_residual))
        invoices = {m.id: m for m in self.line_ids.invoice_id}
        for row in plan['rows']:
            inv = invoices[row['invoice']]
            detail = details[inv.id]
            require(rnd(inv.amount_residual) == row['after'] and detail['cash'] == row['cash']
                    and detail['discount'] == row['discount'])
            detail.update(invoice=inv.id, reference=inv.name, payment_state=inv.payment_state,
                          before=row['open'], after=inv.amount_residual,
                          settlement=rnd(detail['cash'] + detail['discount']))
        cash = rnd(sum(r['cash'] for r in details.values()))
        discount = rnd(sum(r['discount'] for r in details.values()))
        remaining = rnd(-items.browse(source['credit']).amount_residual)
        require(rnd(plan['available'] - cash) == remaining)
        return dict(receipt=self.payment_id.name, memo=self.payment_id.memo, caba=caba.ids,
                    customer=self.partner_id.display_name, original=self.payment_id.amount,
                    cash=cash, discount=discount, settlement=rnd(cash + discount), remaining=remaining,
                    before=rnd(sum(r['open'] for r in plan['rows'] if r['selected'])),
                    after=rnd(sum(details[r['invoice']]['after'] for r in plan['rows'] if r['selected'])),
                    invoices=list(details.values()))

    def _snapshot(self, result):
        balances = {i['invoice']: i['after'] for i in result['invoices']}
        for amount, lines in self.line_ids.grouped(lambda l: balances[l.invoice_id.id]).items():
            lines._record_after(amount)
        self._record_execution(dict(state='executed', execution_key=uuid4().hex, executed_by=self.env.uid,
                          executed_at=fields.Datetime.now(), evidence=result, actual_cash=result['cash'],
                          checked_status='intact', checked_at=fields.Datetime.now(),
                          actual_discount=result['discount'], actual_settlement=result['settlement'],
                          receipt_after=result['remaining'], selected_after=result['after']))

    def execution_status(self):
        self.ensure_one()
        self.check_access('read')
        if self.state not in ('executed', 'reversed'):
            return {'status': 'unavailable'}
        payment = self.payment_id
        payment.check_access('read')
        moves = self.line_ids.invoice_id
        moves.check_access('read')
        matches = [m for row in self.evidence['invoices'] for m in row['matches']]
        partials = self.env['account.partial.reconcile'].browse([m['partial'] for m in matches]).exists()
        if not partials.has_access('read'):
            return {'status': 'unavailable'}
        live = {(p.id, p.debit_move_id.id, p.credit_move_id.id, p.amount) for p in partials}
        count = sum((m['partial'], m['debit'], m['credit'], m['amount']) in live for m in matches)
        status = 'intact' if count == len(matches) else 'partial' if count else 'removed'
        move = payment.move_id
        reversed_payment = (payment.state == 'canceled' or not move or move.state == 'cancel'
                            or any(m.state == 'posted' for m in move.reversal_move_ids))
        credit = native.receivables(move).filtered(lambda l: l.id == self.plan['source']['credit'])
        return dict(status=status, reversed_payment=reversed_payment, surviving=partials.ids,
                    credit=-credit.amount_residual if credit and move.state == 'posted' else None,
                    invoices=[(m.id, m.amount_residual) for m in moves])
