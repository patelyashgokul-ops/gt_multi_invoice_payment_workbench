"""Execution service. The caller retains transaction ownership throughout."""
from contextvars import ContextVar
from math import isfinite
from uuid import uuid4

from odoo import Command, fields, models, _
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
