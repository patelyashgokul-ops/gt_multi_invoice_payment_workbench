from odoo import _, api, fields, models
from odoo.exceptions import AccessError, MissingError, UserError
from odoo.tools.misc import format_amount

MODULE = 'gt_multi_invoice_payment_workbench'
STATUS = [('intact', 'Intact'), ('partial', 'Partially unreconciled'),
          ('removed', 'Fully unreconciled'), ('receipt', 'Receipt reversed'),
          ('review', 'Review required'), ('unavailable', 'Unavailable')]


def open_native(records, *, journal=False):
    if not records or set(records.search([('id', 'in', records.ids)]).ids) != set(records.ids):
        raise UserError(records.env._("The requested accounting records are unavailable."))
    records.check_access('read')
    action = dict(type='ir.actions.act_window', res_model=records._name,
                  name=records.env._("Related accounting records"), context={'create': False})
    if len(records) == 1:
        return dict(action, views=[(False, 'form')], res_id=records.id)
    # Mixed payment and adjustment entries need the native journal list.
    view = records.env.ref('account.view_move_tree').id if journal else False
    return dict(action, views=[(view, 'list'), (False, 'form')], domain=[('id', 'in', records.ids)])


class History(models.Model):
    _inherit = 'gt.payment.allocation'

    checked_status = fields.Selection(STATUS, readonly=True, copy=False, index=True)
    checked_at = fields.Datetime(readonly=True, copy=False)
    observations = fields.Text(readonly=True, copy=False)
    original_amount = fields.Monetary(compute='_facts')
    receipt_label = fields.Char(compute='_facts')
    customer_label = fields.Char(compute='_facts')
    receipt_date = fields.Date(compute='_facts')
    settled_count = fields.Integer(compute='_facts')
    part_count = fields.Integer(compute='_facts')
    before_selected = fields.Monetary(compute='_facts')
    payment_state = fields.Selection(related='payment_id.state', string='Current payment state', compute_sudo=False)
    summary_cash = fields.Monetary(compute='_summary')
    summary_discount = fields.Monetary(compute='_summary')
    summary_total = fields.Monetary(compute='_summary')
    summary_credit = fields.Monetary(compute='_summary')
    stale = fields.Boolean(compute='_stale')
    can_review = fields.Boolean(compute='_review_access')

    @api.depends('state')
    @api.depends_context('uid')
    def _review_access(self):
        manager = (self.env.user.has_group(MODULE + '.group_manager')
                   and self.env.user.has_group('account.group_account_manager'))
        for rec in self:
            rec.can_review = manager and rec.state in ('executed', 'reversed')

    @api.depends('plan', 'available_cash', 'state', 'warning', 'line_ids.outstanding_before')
    def _stale(self):
        for rec in self:
            if rec.state not in ('draft', 'ready'):
                rec.stale = False
                continue
            plan = rec.plan or {}
            balances = {r['invoice']: r['open'] for r in plan.get('rows', [])}
            rec.stale = bool(rec.warning or plan and (
                plan['available'] != rec.available_cash or any(
                    balances.get(l.invoice_id.id) != l.outstanding_before for l in rec.line_ids)))

    @api.depends('evidence', 'payment_id.amount', 'payment_date', 'partner_id', 'payment_id.name')
    def _facts(self):
        for rec in self:
            data = rec.evidence or {}
            rows = data.get('invoices', [])
            rec.settled_count = sum(bool(i['settlement'] and not i['after']) for i in rows)
            rec.part_count = sum(bool(i['settlement'] and i['after']) for i in rows)
            rec.before_selected = data.get('before', 0)
            rec.original_amount = data.get('original', rec.payment_id.amount)
            rec.customer_label = data.get('customer') or rec.partner_id.display_name
            rec.receipt_label = data.get('receipt') or rec.payment_id.name
            rec.receipt_date = rec.plan['source']['payment_date'] if data else rec.payment_date

    @api.depends('state', 'plan', 'allocated_cash_total', 'eligible_discount_total', 'unallocated_cash_amount')
    def _summary(self):
        for rec in self:
            if rec.execution_key:
                values = rec.actual_cash, rec.actual_discount, rec.actual_settlement, rec.receipt_after
            elif rec.plan:
                # Keep every list amount on the same basis when a live balance changes.
                cash = rec.currency_id.round(rec.plan['available'] - rec.plan['remaining'])
                discount = rec.currency_id.round(sum(r['discount'] for r in rec.plan['rows']))
                values = cash, discount, rec.currency_id.round(cash + discount), rec.plan['remaining']
            else:
                values = (rec.allocated_cash_total, rec.eligible_discount_total,
                          rec.allocated_settlement_total, rec.unallocated_cash_amount)
            rec.summary_cash, rec.summary_discount, rec.summary_total, rec.summary_credit = values

    def _documents(self):
        self.check_access('read')
        self.line_ids.check_access('read')
        self.payment_id.check_access('read')
        self.partner_id.check_access('read')
        (self.payment_id.move_id | self.line_ids.invoice_id).check_access('read')
        if any(r.company_id not in self.env.companies for r in self):
            raise AccessError(_("Allocation unavailable in this company."))

    def _matches(self):
        return [m for row in self.evidence['invoices'] for m in row['matches']]

    def _related_moves(self):
        ids = {m['entry'] for m in self._matches()} | set(self.evidence['caba'])
        return self.env['account.move'].browse(sorted(ids))

    def _inspect(self):
        result = self.execution_status()
        if result['status'] == 'unavailable':
            return result
        related = self._related_moves()
        related.check_access('read')
        reversals = related.reversal_move_ids.filtered(lambda m: m.state == 'posted')
        result['reversals'] = reversals.ids
        if result['reversed_payment']:
            result['status'] = 'receipt'
        elif (not self._matches() or self.payment_id.move_id.id != self.plan['source']['move']
              or self.payment_id.move_id.state != 'posted' or result['credit'] is None
              or self.payment_id.state not in self.payment_id._valid_payment_states()
              or any(m.state != 'posted' for m in related)
              or (self.actual_discount and (result['status'] != 'intact' or reversals))):
            result['status'] = 'review'
        return result

    def _current(self):
        try:
            return self._inspect()
        except (MissingError, AccessError):
            return {'status': 'unavailable'}

    def action_refresh_status(self):
        self.ensure_one()
        self._guard(('executed', 'reversed'))
        result = self._current()
        status = result['status']
        if status == 'unavailable':
            raise UserError(_("Current evidence is unavailable. Check accounting access. Last check retained."))
        now = fields.Datetime.now()
        values = dict(checked_at=now, checked_status=status)
        if self.checked_status != status:
            missing = sorted({m['partial'] for m in self._matches()} - set(result['surviving']))
            event = _("Checked %(time)s UTC by %(user)s · %(state)s · Missing matches %(ids)s · Posted reversals %(moves)s",
                      time=now, user=self.env.user.display_name,
                      state=dict(self._fields['checked_status']._description_selection(self.env))[status],
                      ids=missing or '—', moves=result['reversals'] or '—')
            values['observations'] = '\n'.join(filter(None, [self.observations, event]))
        return self._record_execution(values)

    def action_receipt(self):
        self.ensure_one()
        self._documents()
        return open_native(self.payment_id)

    def action_invoices(self):
        self.ensure_one()
        self._documents()
        return open_native(self.line_ids.invoice_id)

    def action_entries(self):
        self.ensure_one()
        self._documents()
        if not self.execution_key:
            raise UserError(_("Execute the allocation first."))
        return open_native(self._related_moves(), journal=True)

    def action_review_reversal(self):
        self.ensure_one()
        self._documents()
        if not self.can_review:
            raise AccessError(_("Workbench and accounting manager permissions are required."))
        moves = self._related_moves() | self.line_ids.invoice_id
        moves.check_access('write')
        self.env['account.partial.reconcile'].check_access('unlink')
        return open_native(moves | moves.reversal_move_ids, journal=True)

    def action_print_summary(self):
        self.ensure_one()
        self._check_printable()
        return self.env.ref(MODULE + '.print_summary').report_action(self, config=False)

    def _check_printable(self):
        self._documents()
        if not self or self != self.exists() or 'cancelled' in self.mapped('state'):
            raise AccessError(_("Allocation unavailable for printing."))
        # Unchanged residuals can hide changes to terms or tax configuration.
        if any(self.mapped('stale')) or any(
                not r.execution_key and r.plan and r.plan != r._calculate() for r in self):
            raise UserError(_("Refresh outstanding balances and recalculate before printing a preview."))


class HistoryLine(models.Model):
    _inherit = 'gt.payment.allocation.line'

    history_reference = fields.Char(compute='_history')
    history_date = fields.Date(compute='_history')
    history_before = fields.Monetary(compute='_history')
    match_details = fields.Text(compute='_history')

    def action_invoice(self):
        self.ensure_one()
        self.check_access('read')
        self.allocation_id._documents()
        return open_native(self.invoice_id)

    @api.depends('allocation_id.evidence', 'invoice_id')
    def _history(self):
        for parent, lines in self.grouped('allocation_id').items():
            data = {r['invoice']: r for r in (parent.evidence or {}).get('invoices', [])}
            dates = {r['invoice']: r['date'] for r in (parent.plan or {}).get('rows', [])}
            for line in lines:
                item = data.get(line.invoice_id.id, {})
                line.history_reference = item.get('reference')
                line.history_date = dates.get(line.invoice_id.id)
                line.history_before = item.get('before', 0)
                line.match_details = '\n'.join(
                    _("%(kind)s %(amount)s · %(ref)s · Partial #%(p)s · Full %(f)s · Debit #%(d)s / Credit #%(c)s",
                      kind=_("Cash") if m['kind'] == 'cash' else _("Discount"),
                      amount=format_amount(self.env, m['amount'], parent.currency_id),
                      ref=m['reference'], p=m['partial'], f=m['full'] or '—', d=m['debit'], c=m['credit'])
                    for m in item.get('matches', []))


class Summary(models.AbstractModel):
    _name = 'report.gt_multi_invoice_payment_workbench.summary'
    _description = 'Payment Allocation Summary'

    @api.model
    def _get_report_values(self, docids, data=None):
        docs = self.env['gt.payment.allocation'].browse(docids)
        docs._check_printable()
        labels = dict(docs._fields['checked_status']._description_selection(self.env))
        return dict(docs=docs, doc_ids=docs.ids, doc_model=docs._name,
                    verification=fields.Datetime.now(),
                    statuses={r.id: labels[r._current()['status']] for r in docs if r.execution_key})
