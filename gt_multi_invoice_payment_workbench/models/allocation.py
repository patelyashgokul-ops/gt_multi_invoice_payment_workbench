from collections import defaultdict
from math import isfinite

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Domain


from . import native

from .planner import calculate, fingerprint


def check_inputs(self, vals, allowed):
    if vals.keys() - allowed:
        raise AccessError(self.env._("Only editable draft fields can be set."))


class Allocation(models.Model):
    _name = 'gt.payment.allocation'
    _description = 'Customer Payment Allocation'
    _check_company_auto = True
    _order = 'id desc'

    name = fields.Char(compute='_reference', store=True, index=True, copy=False)

    @api.depends('payment_id')
    def _reference(self):
        for rec in self:
            rec.name = f'PA-{rec.id:06d}' if rec.id else self.env._("New allocation")
    company_id = fields.Many2one('res.company', required=True, index=True, default=lambda s: s.env.company)
    partner_id = fields.Many2one('res.partner', required=True, check_company=True, ondelete='restrict')
    currency_id = fields.Many2one(related='company_id.currency_id', compute_sudo=False)
    payment_id = fields.Many2one('account.payment', required=True, index=True, check_company=True, ondelete='restrict')
    payment_date = fields.Date(related='payment_id.date', compute_sudo=False)
    journal_id = fields.Many2one(related='payment_id.journal_id', store=True, compute_sudo=False)
    payment_reference = fields.Char(related='payment_id.memo', compute_sudo=False)
    allocation_method = fields.Selection([
        ('manual', 'Manual'), ('oldest_due_first', 'Oldest due first'),
        ('newest_invoice_first', 'Newest invoice first'), ('custom_priority', 'Custom priority'),
        ('discount_first', 'Discount first'),
    ], required=True, default='manual')
    available_amount_snapshot = fields.Monetary(readonly=True, copy=False)
    available_cash = fields.Monetary(compute='_totals')
    allocated_cash_total = fields.Monetary(compute='_totals')
    eligible_discount_total = fields.Monetary(compute='_totals')
    allocated_settlement_total = fields.Monetary(compute='_totals')
    unallocated_cash_amount = fields.Monetary(compute='_totals')
    remaining_invoice_balance = fields.Monetary(compute='_totals')
    line_ids = fields.One2many('gt.payment.allocation.line', 'allocation_id')
    state = fields.Selection([
        ('draft', 'Draft'), ('ready', 'Ready'), ('executed', 'Executed'),
        ('cancelled', 'Cancelled'), ('reversed', 'Reversed'),
    ], required=True, default='draft', readonly=True, index=True)
    prepared_by = fields.Many2one('res.users', required=True, readonly=True, index=True, ondelete='restrict')
    prepared_at = fields.Datetime(required=True, readonly=True)
    executed_by = fields.Many2one('res.users', readonly=True, ondelete='restrict')
    executed_at = fields.Datetime(readonly=True)
    execution_key = fields.Char(readonly=True, index=True, copy=False)
    notes = fields.Text()

    @api.model
    def _access_domain(self, operation):
        # Apply native document rules to searches and counts as well as direct reads.
        if self.env.su:
            return super()._access_domain(operation)
        user = self.env.user
        if not user.has_group('base.group_user') or not user.has_group('account.group_account_invoice'):
            return Domain.FALSE
        items = self.env['account.move.line']._access_domain('read')
        moves = self.env['account.move']._access_domain('read') & Domain('line_ids', 'not any!', ~items)
        payments = self.env['account.payment']._access_domain('read')
        return (super()._access_domain(operation)
                & Domain('payment_id', 'any!', payments & Domain('move_id', 'any!', moves))
                & Domain('line_ids', 'not any!', ~Domain('invoice_id', 'any!', moves)))

    plan = fields.Json(readonly=True, copy=False)
    fingerprint = fields.Char(readonly=True, copy=False)
    reviewed_by = fields.Many2one('res.users', readonly=True, copy=False)
    reviewed_at = fields.Datetime(readonly=True, copy=False)
    warning = fields.Char(readonly=True, copy=False)
    selected_outstanding = fields.Monetary(compute='_totals')
    all_remaining = fields.Monetary(compute='_totals')
    selected_count = fields.Integer(compute='_totals')
    full_count = fields.Integer(compute='_totals')
    partial_count = fields.Integer(compute='_totals')
    unallocated_count = fields.Integer(compute='_totals')

    @api.depends('payment_id.move_id.line_ids.amount_residual', 'line_ids.cash_allocation_amount',
                 'line_ids.selected', 'line_ids.outstanding_before', 'line_ids.discount_amount', 'currency_id')
    def _totals(self):
        for rec in self:
            rnd = rec.currency_id.round if rec.currency_id else float
            lines = rec.line_ids.filtered('selected')
            try:
                rec.available_cash = native.receipt(rec)['available'] if rec.payment_id else 0
            except ValidationError:
                rec.available_cash = 0
            rec.allocated_cash_total = rnd(sum(lines.mapped('cash_allocation_amount')))
            rec.eligible_discount_total = rnd(sum(lines.mapped('discount_amount')))
            rec.allocated_settlement_total = rnd(rec.allocated_cash_total + rec.eligible_discount_total)
            rec.unallocated_cash_amount = rnd(rec.available_cash - rec.allocated_cash_total)
            rec.selected_outstanding = rnd(sum(lines.mapped('outstanding_before')))
            rec.remaining_invoice_balance = rnd(rec.selected_outstanding - rec.allocated_settlement_total)
            rec.all_remaining = rnd(sum(rec.line_ids.mapped('outstanding_before')) - rec.allocated_settlement_total)
            rec.selected_count = len(lines)
            rec.full_count = len(lines.filtered(lambda l: l.settlement_amount and not l.remaining_after))
            rec.partial_count = len(lines.filtered(lambda l: l.settlement_amount and l.remaining_after > 0))
            rec.unallocated_count = len(lines.filtered(lambda l: not l.settlement_amount))

    def _guard(self, states):
        native.lock(self)
        self.check_access('write')
        for rec in self:
            if rec.state not in states or rec.company_id not in self.env.companies:
                raise AccessError(_("Select an accessible allocation in the correct state."))
        self.payment_id.check_access('read')
        self.line_ids.invoice_id.check_access('read')

    def _draft(self):
        self._guard(('draft',))

    def _calculate(self):
        self.ensure_one()
        source = native.receipt(self)
        rows = native.invoices(self, self.line_ids.invoice_id, source)
        for line in self.line_ids:
            row = rows[line.invoice_id.id]
            row.update(selected=line.selected, priority=line.priority_sequence)
            if self.allocation_method == 'manual':
                row['manual'] = self.currency_id.round(line.cash_allocation_amount)
        data = calculate(self.currency_id, self.allocation_method, source['available'],
                         [rows[k] for k in sorted(rows)])
        return dict(data, source=source, allocation=self.id)

    def _save_plan(self, data):
        by_id = {row['invoice']: row for row in data['rows']}
        groups = defaultdict(list)
        for line in self.line_ids:
            row = by_id[line.invoice_id.id]
            if (line.cash_allocation_amount, line.discount_amount) != (row['cash'], row['discount']):
                groups[row['cash'], row['discount']].append(line.id)
        for (cash, discount), ids in groups.items():
            self.line_ids.browse(ids)._set_amounts(cash, discount)
        return super().write(dict(plan=data, fingerprint=fingerprint(data), warning=False,
                                  available_amount_snapshot=data['available']))

    def _changed(self):
        self._draft()
        for rec in self:
            data = rec._calculate()
            if rec.allocation_method == 'manual':
                rec._save_plan(data)
            else:
                rec._clear_plan()

    def _clear_plan(self):
        if self.line_ids:
            self.line_ids._set_amounts(0., 0.)
        return super().write(dict(plan=False, fingerprint=False, available_amount_snapshot=0,
                                  state='draft', warning=False, reviewed_by=False, reviewed_at=False))

    def action_load_outstanding(self):
        self.ensure_one()
        self._draft()
        source = native.receipt(self)
        accessible = self.env['account.move.line']._access_domain('read')
        moves = self.env['account.move'].search(Domain('line_ids', 'not any!', ~accessible) & Domain([
            ('company_id', '=', source['company']), ('commercial_partner_id', '=', source['customer']),
            ('currency_id', '=', source['currency']), ('state', '=', 'posted'),
            ('move_type', '=', 'out_invoice'), ('amount_residual', '>', 0),
            ('id', 'not in', self.line_ids.invoice_id.ids),
        ]), order='invoice_date, id')
        rows = native.invoices(self, moves, source, skip=True)
        if rows:
            start = max(self.line_ids.mapped('priority_sequence'), default=0)
            self.env['gt.payment.allocation.line'].create([
                dict(allocation_id=self.id, invoice_id=inv, priority_sequence=start + i * 10,
                     selected=True, cash_allocation_amount=0) for i, inv in enumerate(rows, 1)])
        return True

    def action_auto_allocate(self):
        self.ensure_one()
        self._draft()
        if self.allocation_method == 'manual':
            raise ValidationError(_("Choose an automatic allocation method first."))
        data = self._calculate()
        if not data['steps']:
            raise ValidationError(_("Select at least one outstanding invoice."))
        return self._save_plan(data)

    def action_reset_allocation(self):
        self.ensure_one()
        self._guard(('draft', 'ready'))
        return self._clear_plan()

    def action_return_to_draft(self):
        self.ensure_one()
        self._guard(('ready',))
        return super().write(dict(state='draft', reviewed_by=False, reviewed_at=False, fingerprint=False))

    def action_refresh_outstanding(self):
        self.ensure_one()
        self._guard(('draft', 'ready'))
        try:
            data = self._calculate()
            if self.plan == data:
                return self._save_plan(data)
            message = _("Balances or terms changed. Review cash and refresh again or run Auto Allocate.")
            if self.state == 'draft' and self.allocation_method == 'manual' and not self.fingerprint:
                return self._save_plan(data)
        except ValidationError as exc:
            message = str(exc)
        return super().write(dict(state='draft', warning=message, fingerprint=False,
                                  reviewed_by=False, reviewed_at=False))

    def _validated_plan(self):
        self.ensure_one()
        self._guard(('draft', 'ready'))
        try:
            data = self._calculate()
        except ValidationError as exc:
            raise ValidationError(_("Return to draft and refresh outstanding balances. %s", str(exc))) from exc
        if (not data['steps'] or data != self.plan or fingerprint(data) != self.fingerprint
                or self.currency_id.compare_amounts(data['remaining'], self.unallocated_cash_amount)):
            raise ValidationError(_("Missing or stale plan. Return to draft, refresh outstanding balances, check manual amounts or run Auto Allocate, then prepare again."))
        rows = {r['invoice']: r for r in data['rows']}
        for line in self.line_ids:
            row = rows[line.invoice_id.id]
            if (line.cash_allocation_amount, line.discount_amount) != (row['cash'], row['discount']):
                raise ValidationError(_("Recalculate inconsistent cash or discounts."))
        return dict(data, fingerprint=self.fingerprint)

    def action_prepare_allocation(self):
        self._draft()
        self._validated_plan()
        return super().write(dict(state='ready', reviewed_by=self.env.uid, reviewed_at=fields.Datetime.now()))

    def _execution_plan(self):
        self._guard(('ready',))
        return self._validated_plan()

    @api.model_create_multi
    def create(self, vals_list):
        self.check_access('create')
        for vals in vals_list:
            check_inputs(self, vals, {'company_id', 'partner_id', 'payment_id', 'allocation_method', 'notes', 'line_ids'})
            payment = self.env['account.payment'].browse(vals.get('payment_id'))
            payment.check_access('read')
            if not payment.move_id:
                raise ValidationError(_("Select a posted receipt with an outstanding account journal entry."))
            vals.setdefault('partner_id', payment.commercial_partner_id.id)
            vals.update(name=False, state='draft', prepared_by=self.env.uid, prepared_at=fields.Datetime.now(),
                        checked_status=False, checked_at=False, observations=False,
                        evidence=False, actual_cash=0, actual_discount=0, actual_settlement=0,
                        receipt_after=0, selected_after=0, executed_by=False, executed_at=False, execution_key=False, available_amount_snapshot=0,
                        plan=False, fingerprint=False, warning=False, reviewed_by=False, reviewed_at=False)
        records = super().create(vals_list)
        self.env.add_to_compute(self._fields['name'], records)
        records._changed()
        return records

    def write(self, vals):
        self._draft()
        check_inputs(self, vals, {'notes', 'allocation_method', 'line_ids'})
        if 'allocation_method' in vals and any(
                r.allocation_method == 'manual' and vals['allocation_method'] != 'manual'
                and r.allocated_cash_total for r in self):
            raise ValidationError(_("Reset manual amounts before changing method."))
        result = super().write(vals)
        if 'allocation_method' in vals:
            self._changed()
        return result

    def _record_execution(self, values):
        return super().write(values)

    def action_cancel(self):
        self._guard(('draft', 'ready'))
        return super().write({'state': 'cancelled'})

    @api.ondelete(at_uninstall=False)
    def _prevent_deletion(self):
        raise AccessError(_("Cancel the draft to preserve its history."))


class AllocationLine(models.Model):
    _name = 'gt.payment.allocation.line'
    _description = 'Customer Payment Allocation Line'
    _check_company_auto = True
    _order = 'priority_sequence, id'
    _rec_name = 'invoice_id'

    allocation_id = fields.Many2one('gt.payment.allocation', required=True, index=True, ondelete='cascade')
    company_id = fields.Many2one(related='allocation_id.company_id', store=True, index=True)
    currency_id = fields.Many2one(related='allocation_id.currency_id', compute_sudo=False)
    invoice_id = fields.Many2one('account.move', required=True, index=True, check_company=True, ondelete='restrict')
    invoice_date = fields.Date(related='invoice_id.invoice_date', compute_sudo=False)
    due_date = fields.Date(compute='_preview')
    deadline = fields.Date(compute='_preview')
    opportunity = fields.Monetary(compute='_preview')
    required_cash = fields.Monetary(compute='_preview')
    discount_note = fields.Char(compute='_preview')
    original_total = fields.Monetary(related='invoice_id.amount_total', compute_sudo=False)
    customer_id = fields.Many2one(related='invoice_id.commercial_partner_id', compute_sudo=False)
    status = fields.Selection([('excluded', 'Not Selected'), ('open', 'Unallocated'),
                               ('partial', 'Partially Planned'), ('full', 'Fully Planned'),
                               ('invalid', 'Invalid'), ('stale', 'Stale')], compute='_preview')

    @api.depends('invoice_id', 'invoice_id.line_ids.amount_residual', 'allocation_id.warning',
                 'allocation_id.plan', 'selected', 'remaining_after', 'settlement_amount')
    def _preview(self):
        for parent, lines in self.grouped('allocation_id').items():
            try:
                source = native.receipt(parent)
                rows = native.invoices(parent, lines.invoice_id, source, skip=True)
            except ValidationError:
                rows = {}
            previous = {r['invoice']: r for r in (parent.plan or {}).get('rows', [])}
            for line in lines:
                row = rows.get(line.invoice_id.id)
                line.due_date = row and row['terms'][0]['due'] or False
                line.deadline = row and row['deadline'] or False
                line.opportunity = row and row['offer'] or 0
                line.required_cash = row and row['required'] or 0
                line.discount_note = False
                if row and row['deadline']:
                    if parent.warning:
                        line.discount_note = _("Refresh and prepare again.")
                    elif row['deadline'] < source['payment_date']:
                        line.discount_note = _("Receipt date is after the deadline.")
                    elif not row['offer']:
                        line.discount_note = _("No longer eligible. Check prior settlements.")
                    elif line.discount_amount:
                        line.discount_note = _("Proposed until execution.")
                    elif source['available'] < row['required']:
                        line.discount_note = _("Insufficient receipt credit.")
                    else:
                        line.discount_note = _("Use Discount First or enter the required cash.")
                old = previous.get(line.invoice_id.id)
                if not row or line.remaining_after < 0:
                    line.status = 'invalid'
                elif parent.warning or (old and any(old.get(k) != v for k, v in row.items())):
                    line.status = 'stale'
                elif not line.selected:
                    line.status = 'excluded'
                elif not line.settlement_amount:
                    line.status = 'open'
                else:
                    line.status = 'partial' if line.remaining_after else 'full'

    def _record_after(self, amount):
        return super().write({'outstanding_after_execution': amount})

    def _set_amounts(self, cash, discount):
        return super().write(dict(cash_allocation_amount=cash, discount_amount=discount))

    def _cash_input(self, parent, vals):
        amount = vals.get('cash_allocation_amount', 0)
        if not isinstance(amount, (int, float)) or not isfinite(amount) or amount < 0:
            raise ValidationError(_("Enter a finite non-negative cash amount."))
        if amount and parent.allocation_method != 'manual':
            raise ValidationError(_("Only manual mode accepts cash input."))
        if 'cash_allocation_amount' in vals:
            vals['cash_allocation_amount'] = parent.currency_id.round(amount)

    priority_sequence = fields.Integer(default=10)
    selected = fields.Boolean(default=True)
    outstanding_before = fields.Monetary(related='invoice_id.amount_residual', compute_sudo=False)
    cash_allocation_amount = fields.Monetary()
    discount_amount = fields.Monetary(readonly=True)
    settlement_amount = fields.Monetary(compute='_balances')
    remaining_after = fields.Monetary(compute='_balances')
    outstanding_after_execution = fields.Monetary(readonly=True, copy=False)

    _unique_invoice = models.Constraint('UNIQUE(allocation_id, invoice_id)', 'Invoice already included.')

    @api.model
    def _access_domain(self, operation):
        domain = super()._access_domain(operation)
        if self.env.su:
            return domain
        return domain & Domain('allocation_id', 'any!', self.env['gt.payment.allocation']._access_domain('read'))

    @api.depends('outstanding_before', 'cash_allocation_amount', 'discount_amount', 'currency_id')
    def _balances(self):
        for line in self:
            rounding = line.currency_id.round if line.currency_id else float
            line.settlement_amount = rounding(line.cash_allocation_amount + line.discount_amount)
            line.remaining_after = rounding(line.outstanding_before - line.settlement_amount)

    _editable = {'invoice_id', 'priority_sequence', 'selected', 'cash_allocation_amount'}

    @api.model_create_multi
    def create(self, vals_list):
        self.check_access('create')
        parents = self.env['gt.payment.allocation'].browse(list({v.get('allocation_id') for v in vals_list if v.get('allocation_id')}))
        parents._draft()
        self.env['account.move'].browse([v['invoice_id'] for v in vals_list if v.get('invoice_id')]).check_access('read')
        for vals in vals_list:
            check_inputs(self, vals, self._editable | {'allocation_id'})
            if not vals.get('allocation_id'):
                raise ValidationError(_("Choose a draft allocation."))
            vals.setdefault('cash_allocation_amount', 0.)
            self._cash_input(parents.browse(vals['allocation_id']), vals)
            vals.update(discount_amount=0, outstanding_after_execution=0)
        records = super().create(vals_list)
        records.allocation_id._changed()
        return records

    def write(self, vals):
        check_inputs(self, vals, self._editable)
        self.check_access('write')
        self.allocation_id._draft()
        if 'cash_allocation_amount' in vals:
            self._cash_input(self.allocation_id.ensure_one(), vals)
        result = super().write(vals)
        self.allocation_id._changed()
        return result

    def unlink(self):
        self.check_access('unlink')
        parents = self.allocation_id
        parents._draft()
        result = super().unlink()
        parents._changed()
        return result
