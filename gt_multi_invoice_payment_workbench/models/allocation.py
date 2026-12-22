from math import isfinite

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Domain


def receivables(move):
    move.check_access('read')
    lines = move.line_ids
    lines.check_access('read')
    return lines.filtered(lambda line: line.account_type == 'asset_receivable')


def check_inputs(self, vals, allowed):
    if vals.keys() - allowed:
        raise AccessError(self.env._("Only editable draft fields can be set."))


class Allocation(models.Model):
    _name = 'gt.payment.allocation'
    _description = 'Customer Payment Allocation'
    _check_company_auto = True
    _order = 'id desc'

    name = fields.Char(related='payment_id.name', compute_sudo=False)
    company_id = fields.Many2one('res.company', required=True, index=True, default=lambda s: s.env.company)
    partner_id = fields.Many2one('res.partner', required=True, check_company=True, ondelete='restrict')
    currency_id = fields.Many2one(related='company_id.currency_id', compute_sudo=False)
    payment_id = fields.Many2one('account.payment', required=True, index=True, check_company=True, ondelete='restrict')
    payment_date = fields.Date(related='payment_id.date', compute_sudo=False)
    journal_id = fields.Many2one(related='payment_id.journal_id', compute_sudo=False)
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
        moves = self.env['account.move']._access_domain('read')
        payments = self.env['account.payment']._access_domain('read')
        return (super()._access_domain(operation)
                & Domain('payment_id', 'any!', payments & Domain('move_id', 'any!', moves))
                & Domain('line_ids', 'not any!', ~Domain('invoice_id', 'any!', moves)))

    @api.depends('payment_id.move_id.line_ids.amount_residual', 'line_ids.cash_allocation_amount',
                 'line_ids.remaining_after', 'currency_id')
    def _totals(self):
        for rec in self:
            rounding = rec.currency_id.round if rec.currency_id else float
            credit = receivables(rec.payment_id.move_id)
            rec.available_cash = rounding(-sum(credit.mapped('amount_residual')))
            rec.allocated_cash_total = rounding(sum(rec.line_ids.mapped('cash_allocation_amount')))
            rec.eligible_discount_total = 0
            rec.allocated_settlement_total = rec.allocated_cash_total
            rec.unallocated_cash_amount = rounding(rec.available_cash - rec.allocated_cash_total)
            rec.remaining_invoice_balance = rounding(sum(rec.line_ids.mapped('remaining_after')))

    def _draft(self):
        self.check_access('write')
        if any(r.state != 'draft' or r.company_id not in self.env.companies for r in self):
            raise AccessError(_("Select an accessible draft allocation."))

    def _validate_draft(self):
        self._draft()
        for rec in self:
            p = rec.payment_id
            p.check_access('read')
            cur = rec.currency_id
            customer = rec.partner_id.commercial_partner_id
            credit = receivables(p.move_id)
            if (p.company_id != rec.company_id or p.partner_id.commercial_partner_id != customer
                    or p.payment_type != 'inbound' or p.partner_type != 'customer'
                    or p.journal_id.type != 'bank' or p.payment_method_line_id.code != 'manual'
                    or p.state not in ('paid', 'reconciled') or p.move_id.state != 'posted'
                    or not p.outstanding_account_id or p.currency_id != cur
                    or p.outstanding_account_id not in p.move_id.line_ids.account_id
                    or cur.compare_amounts(p.amount, 0) <= 0
                    or len(credit) != 1 or credit.currency_id != cur
                    or credit.partner_id.commercial_partner_id != customer
                    or cur.compare_amounts(rec.available_cash, 0) <= 0):
                raise ValidationError(_("Choose a posted manual bank receipt with open credit for this customer in company currency."))
            for line in rec.line_ids:
                inv = line.invoice_id
                terms = receivables(inv)
                if (inv.company_id != rec.company_id or inv.commercial_partner_id != customer
                        or inv.move_type != 'out_invoice' or inv.state != 'posted'
                        or inv.currency_id != cur or cur.compare_amounts(inv.amount_residual, 0) <= 0
                        or not terms or any(t.account_id != credit.account_id or t.currency_id != cur
                                           or t.partner_id.commercial_partner_id != customer
                                           or cur.compare_amounts(t.amount_residual, 0) < 0 for t in terms)):
                    raise ValidationError(_("Choose an open posted customer invoice with matching company, customer, currency and receivable account."))
                cash = line.cash_allocation_amount
                if (not isfinite(cash) or cur.compare_amounts(cash, 0) < 0
                        or cur.compare_amounts(cash, inv.amount_residual) > 0
                        or (not line.selected and not cur.is_zero(cash))):
                    raise ValidationError(_("Enter a non-negative amount within the invoice balance. Clear cash before deselecting."))
            if cur.compare_amounts(rec.unallocated_cash_amount, 0) < 0:
                raise ValidationError(_("Reduce allocations to the available receipt credit."))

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
            vals.update(state='draft', prepared_by=self.env.uid, prepared_at=fields.Datetime.now(),
                        executed_by=False, executed_at=False, execution_key=False, available_amount_snapshot=0)
        records = super().create(vals_list)
        records._validate_draft()
        return records

    def write(self, vals):
        self._draft()
        check_inputs(self, vals, {'notes', 'allocation_method', 'line_ids'})
        result = super().write(vals)
        self._validate_draft()
        return result

    def action_cancel(self):
        self._draft()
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
    due_date = fields.Date(related='invoice_id.invoice_date_due', compute_sudo=False)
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
        for vals in vals_list:
            check_inputs(self, vals, self._editable | {'allocation_id'})
            if not vals.get('allocation_id'):
                raise ValidationError(_("Choose a draft allocation."))
            self.env['account.move'].browse(vals.get('invoice_id')).check_access('read')
            self.env['gt.payment.allocation'].browse(vals['allocation_id'])._draft()
            vals.update(discount_amount=0, outstanding_after_execution=0)
        records = super().create(vals_list)
        records.allocation_id._validate_draft()
        return records

    def write(self, vals):
        check_inputs(self, vals, self._editable)
        self.check_access('write')
        self.allocation_id._draft()
        result = super().write(vals)
        self.allocation_id._validate_draft()
        return result

    def unlink(self):
        self.check_access('unlink')
        self.allocation_id._draft()
        return super().unlink()
