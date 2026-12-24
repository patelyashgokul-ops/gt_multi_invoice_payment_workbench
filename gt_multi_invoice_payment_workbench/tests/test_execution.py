import logging
from time import perf_counter
from unittest.mock import patch

from odoo import Command
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged

from .common import WorkbenchCase
from . import test_accounting_feasibility as spike, test_planning as planning
from ..models import execution


@tagged('post_install', '-at_install')
class TestExecution(WorkbenchCase):
    def tax(self, cash=False):
        if not hasattr(self, '_test_tax'):
            self._test_tax = spike.TestAccounting.tax(self, cash)
        return self._test_tax

    discount_fixture = spike.TestAccounting.discount_fixture
    terms = planning.TestPlanning.terms
    automatic = planning.TestPlanning.automatic
    match = planning.TestPlanning.match
    benchmark = planning.TestPlanning.benchmark

    def ready(self, payment, *rows):
        d = self.draft(payment)
        for inv, amount in rows:
            self.add(d, inv, amount)
        d.action_prepare_allocation()
        return d

    def baseline(self, d):
        self.env.invalidate_all()
        return ([self.env[m].search([]).ids for m in (
            'account.move', 'account.payment', 'account.partial.reconcile', 'account.full.reconcile')],
            d.state, d.evidence, d.execution_key, d.available_cash,
            d.line_ids.mapped('outstanding_before'), d.line_ids.mapped('outstanding_after_execution'))

    def test_manual(self):
        invs = [self.invoice() for i in range(3)]
        pay = self.init_payment(1500, post=True)
        d = self.ready(pay, *((i, 500) for i in invs))
        before = self.baseline(d)
        result = d.with_context(no_cash_basis=True, check_move_validity=False).action_execute_allocation()
        self.assertEqual(d.state, 'executed')
        self.assertEqual(d.executed_by, self.actor)
        self.assertTrue(d.executed_at)
        self.assertEqual(d.execution_status()['status'], 'intact')
        self.assertEqual([i.amount_residual for i in invs], [500]*3)
        self.assertEqual([self.ar(i).matched_credit_ids.amount for i in invs], [500]*3)
        after = self.baseline(d)
        self.assertEqual(before[0][:2], after[0][:2])
        self.assertEqual(result, d.action_execute_allocation())
        self.assertEqual(after, self.baseline(d))
        history = d.evidence
        for i, inv in enumerate(invs):
            self.ar(inv).matched_credit_ids.unlink()
            self.assertEqual(d.execution_status()['status'], 'removed' if i == 2 else 'partial')
            self.assertEqual(d.evidence, history)
            self.assertEqual(d.line_ids.mapped('outstanding_after_execution'), [500]*3)

    def test_discount(self):
        inv, pay = self.discount_fixture('2019-01-11')
        d = self.ready(pay, (inv, 1078))
        d.action_execute_allocation()
        self.money(d.actual_discount, 22)
        self.money(inv.amount_residual, 0)
        self.assertTrue(self.ar(inv).full_reconcile_id)
        entry = self.ar(inv).matched_credit_ids.credit_move_id.move_id - pay.move_id
        loss = inv.company_id.account_journal_early_pay_discount_loss_account_id
        self.money(entry.line_ids.filtered(lambda l:l.account_id == loss).balance, 20)
        self.money(entry.line_ids.filtered('tax_repartition_line_id').balance, 2)
        before = self.baseline(d)
        d.action_execute_allocation()
        self.assertEqual(before, self.baseline(d))

    def test_cash_basis(self):
        inv = self.invoice(tax=self.tax(cash=True))
        pay = self.init_payment(900, post=True)
        d = self.ready(pay, (inv, 550))
        d.with_context(no_cash_basis=True).action_execute_allocation()
        entry = inv.tax_cash_basis_created_move_ids
        self.money(entry.line_ids.filtered('tax_repartition_line_id').balance, -50)
        self.assertEqual(entry.tax_cash_basis_rec_id, self.ar(inv).matched_credit_ids)
        self.money(d.receipt_after, 350)
        self.ar(inv).matched_credit_ids.unlink()
        self.assertFalse(entry.exists())

    def run_batch(self, n):
        d = self.benchmark(n)
        before = self.baseline(d)
        t, q = perf_counter(), self.cr.sql_log_count
        times = {}
        def timed(fn):
            def measure(*args, **kwargs):
                start = perf_counter()
                result = fn(*args, **kwargs)
                times[fn.__name__] = times.get(fn.__name__, 0) + perf_counter()-start
                return result
            return measure
        with patch.object(execution, 'reconcile', timed(execution.reconcile)), \
                patch.object(type(d), '_snapshot', timed(type(d)._snapshot)), \
                patch.object(execution.native, 'lock', timed(execution.native.lock)):
            d.action_execute_allocation()
        logging.getLogger(__name__).info('EXEC %s %.4f stages %s queries %s states %s', n, perf_counter()-t, times,
            self.cr.sql_log_count-q, set(d.line_ids.invoice_id.mapped('payment_state')))
        self.assertEqual(d.line_ids.mapped('outstanding_before'), [0]*(n-1)+[500])
        # This test chart clears through the bank account directly.
        self.assertEqual(d.line_ids.invoice_id.mapped('payment_state'), ['paid']*(n-1)+['partial'])
        self.assertEqual(len(d.evidence['invoices']), n)
        self.assertEqual(len(d.execution_status()['surviving']), n if n == 10 else 2*n-1)
        self.assertEqual(before[0][:2], self.baseline(d)[0][:2])
        self.money(d.actual_cash, n*1000-500)
        self.money(d.receipt_after, 0)

    def test_primary(self):
        self.run_batch(10)

    def test_scale(self):
        self.run_batch(50)

    def test_hundred(self):
        self.run_batch(100)

    def test_large(self):
        self.run_batch(150)

    def test_excess_history(self):
        p = self.init_payment(12000, post=True)
        inv = self.invoice(10000)
        d = self.ready(p, (inv, 10000))
        d.action_execute_allocation()
        link = self.ar(inv).matched_credit_ids
        self.money(d.receipt_after, 2000)
        other = self.invoice(2000)
        second = self.ready(p, (other, 1500))
        second.action_execute_allocation()
        self.money(second.available_amount_snapshot, 2000)
        self.money(second.receipt_after, 500)
        self.assertEqual(self.ar(inv).matched_credit_ids, link)
        self.money(d.receipt_after, 2000)
        self.money(d.execution_status()['credit'], 500)
        self.match(other, self.init_payment(500, post=True))
        self.money(second.line_ids.outstanding_after_execution, 500)
        self.assertEqual(second.execution_status()['invoices'], [(other.id, 0)])
        self.assertEqual(len(second.execution_status()['surviving']), 1)

    def test_installments(self):
        term = self.terms()
        term.write({'line_ids': [Command.update(l.id, {'value_amount': a})
                                 for l, a in zip(term.line_ids, [40, 60])]})
        inv = self.invoice(invoice_payment_term_id=term)
        d = self.ready(self.init_payment(700, post=True), (inv, 700))
        d.action_execute_allocation()
        self.assertEqual(self.ar(inv).sorted('date_maturity').mapped('amount_residual'), [0, 300])

    def test_strategies(self):
        for method in ('newest_invoice_first', 'custom_priority', 'discount_first'):
            d = self.automatic(1100, method)
            a = self.invoice()
            b = self.invoice(invoice_payment_term_id=self.terms((30,), True))
            self.add(d, a)
            self.add(d, b).priority_sequence = 1
            exclude = self.add(d, self.invoice())
            exclude.selected = False
            d.action_auto_allocate()
            d.action_prepare_allocation()
            d.action_execute_allocation()
            self.money(exclude.invoice_id.amount_residual, 1000)
            self.money(b.amount_residual, 0)
            self.money(a.amount_residual, 880 if method == 'discount_first' else 900)
            self.money(d.actual_discount, 20 if method == 'discount_first' else 0)

    def test_invalid_offers(self):
        for date, cash in [('2019-01-12', 1078), ('2019-01-10', 500)]:
            inv, pay = self.discount_fixture(date)
            d = self.ready(pay, (inv, cash))
            d.action_execute_allocation()
            self.money(d.actual_discount, 0)
            self.money(inv.amount_residual, 1100-cash)
            self.assertFalse(inv._is_eligible_for_early_payment_discount(pay.currency_id, pay.date))
        inv, pay = self.discount_fixture('2019-01-11')
        d = self.ready(pay, (inv, 1078))
        inv.invoice_payment_term_id.discount_days = 5
        with self.assertRaises(ValidationError):
            d.action_execute_allocation()

    def test_rollback(self):
        inv, pay = self.discount_fixture('2019-01-11')
        pay = self.init_payment(5000, post=True, date=pay.date)
        d = self.ready(pay, *((self.invoice(), 500) for i in range(4)), (inv, 1078))
        before = self.baseline(d)
        original = execution.reconcile
        def fail(*args):
            raise ValidationError('forced')
        for method in ('_discount', '_verify', '_snapshot', '_record_execution'):
            with patch.object(type(d), method, fail), self.assertRaisesRegex(ValidationError, 'forced'):
                d.action_execute_allocation()
            self.assertEqual(before, self.baseline(d))
        for n in (0, 1, 3, 5):
            def stop(pairs, currency):
                if n:
                    original(pairs[:n], currency)
                fail()
            with patch.object(execution, 'reconcile', stop), self.assertRaisesRegex(ValidationError, 'forced'):
                d.action_execute_allocation()
            self.assertEqual(before, self.baseline(d))
        d.action_execute_allocation()
        self.assertEqual(d.state, 'executed')

    def test_stale(self):
        for target in ('receipt', 'invoice', 'cancel', 'plan'):
            p, inv = self.init_payment(1000, post=True), self.invoice()
            d = self.ready(p, (inv, 500))
            if target == 'receipt':
                self.match(self.invoice(100), p)
            elif target == 'invoice':
                self.match(inv, self.init_payment(100, post=True))
            elif target == 'cancel':
                p.action_cancel()
            else:
                d.line_ids._set_amounts(400, 0)
            with self.assertRaises((AccessError, ValidationError)):
                d.action_execute_allocation()
            self.assertFalse(d.evidence)

    def test_native_competing_credit(self):
        payment = self.init_payment(9500, post=True)
        invoice = self.invoice(10000)
        d = self.ready(payment, (invoice, 9500))
        self.invoice(2000).js_assign_outstanding_line(self.ar(payment.move_id).id)
        before = self.baseline(d)
        self.money(d.available_cash, 7500)
        with self.assertRaisesRegex(ValidationError, "refresh"):
            d.action_execute_allocation()
        self.assertEqual(before, self.baseline(d))

    def test_rollback_cash_basis(self):
        inv = self.invoice(tax=self.tax(cash=True))
        d = self.ready(self.init_payment(900, post=True), (inv, 550))
        before = self.baseline(d)
        partial = type(self.env['account.partial.reconcile'])
        create_moves = partial._create_tax_cash_basis_moves

        def interrupt(records):
            create_moves(records)
            self.assertTrue(inv.tax_cash_basis_created_move_ids)
            raise ValidationError('forced tax failure')

        with patch.object(partial, '_create_tax_cash_basis_moves', interrupt):
            with self.assertRaisesRegex(ValidationError, 'forced tax failure'):
                d.action_execute_allocation()
        self.assertEqual(before, self.baseline(d))
        self.assertFalse(inv.tax_cash_basis_created_move_ids)

    def test_permissions(self):
        d = self.draft()
        line = self.add(d, self.invoice(), 100)
        with self.assertRaises(AccessError):
            d.action_execute_allocation()
        d.action_prepare_allocation()
        for u in (self.make_user('not_owner'), self.make_user('no_native', 'manager', 'base.group_user')):
            with self.assertRaises(AccessError):
                d.with_user(u).with_context(sudo=True, execution_key='x').action_execute_allocation()
        for field in ('evidence', 'execution_key', 'state', 'plan', 'actual_cash'):
            with self.assertRaises(AccessError):
                d.write({field: 'executed'})
        with self.assertRaises(AccessError):
            line.discount_amount = 100
        d.action_execute_allocation()
        for user in (self.actor, self.make_user('mgr', 'manager')):
            for record, values in [(d, {'notes':'forged'}), (line, {'cash_allocation_amount': 12})]:
                with self.assertRaises(AccessError):
                    record.with_user(user).write(values)
                with self.assertRaises(AccessError):
                    record.with_user(user).unlink()
        cancelled = self.draft()
        cancelled.action_cancel()
        with self.assertRaises(AccessError):
            cancelled.action_execute_allocation()
        d._record_execution({'state':'reversed'})
        with self.assertRaises(AccessError):
            d.action_execute_allocation()

    def test_precision(self):
        for code, increment, cash in [('XJA', 1, 333), ('XJB', .001, 333.123), ('XJC', .05, 333.15)]:
            currency = self.env['res.currency'].create(dict(name=code, symbol=code, rounding=increment))
            data = self.setup_other_company(name=code, currency_id=currency.id)
            company = data['company']
            self.actor.write({'company_ids': [Command.link(company.id)]})
            bank = data['default_journal_bank']
            bank.inbound_payment_method_line_ids[:1].payment_account_id = bank.default_account_id
            inv = self.env['account.move'].with_company(company).create(dict(
                move_type='out_invoice', invoice_date='2019-01-01', partner_id=self.partner_a.id,
                invoice_line_ids=[Command.create(dict(name='Precision', price_unit=1000,
                                                      tax_ids=[Command.clear()]))]))
            inv.action_post()
            payment = self.env['account.payment'].with_company(company).create(dict(
                amount=500, partner_id=self.partner_a.id, payment_type='inbound', partner_type='customer',
                journal_id=bank.id))
            payment.action_post()
            d = self.headers.with_company(company).create(dict(payment_id=payment.id))
            d.env['gt.payment.allocation.line'].create(dict(
                allocation_id=d.id, invoice_id=inv.id, cash_allocation_amount=cash))
            d.action_prepare_allocation()
            d.action_execute_allocation()
            self.assertEqual(d.currency_id, currency)
            self.assertEqual(inv.amount_residual, currency.round(1000-cash))
            self.assertEqual(d.receipt_after, currency.round(500-cash))
            summary = d.env['ir.actions.report']._render_qweb_html(
                'gt_multi_invoice_payment_workbench.summary', d.ids)[0].decode()
            self.assertIn(code, summary)
            self.assertIn(str(cash), summary)
            if increment == 1:
                self.assertNotIn('333.00', summary)

    def test_protection(self):
        inv = self.invoice()
        inv.button_hash()
        digest = inv.inalterable_hash
        self.assertTrue(digest)
        d = self.ready(self.init_payment(1000, post=True), (inv, 1000))
        d.action_execute_allocation()
        self.assertEqual(inv.inalterable_hash, digest)
        inv, p = self.discount_fixture('2019-01-11')
        d = self.ready(p, (inv, 1078))
        self.env.company.tax_lock_date = p.date
        before = self.baseline(d)
        with self.assertRaises(ValidationError):
            d.action_execute_allocation()
        self.assertEqual(before, self.baseline(d))


    def test_revocation(self):
        inv = self.invoice()
        d = self.ready(self.init_payment(500, post=True), (inv, 200))
        reference = inv.name
        self.env['ir.access'].with_user(self.env.ref('base.user_admin')).create({
            'name': 'Restricted invoice',
            'model_id': self.env.ref('account.model_account_move').id,
            'operation': 'r', 'domain': repr([('id', '!=', inv.id)])})
        with self.assertRaises(AccessError) as denied:
            d.action_execute_allocation()
        self.assertNotIn(reference, str(denied.exception))
        self.assertFalse(d.search_count([('id', '=', d.id)]))

    def test_company(self):
        inv = self.invoice()
        d = self.ready(self.init_payment(500, post=True), (inv, 200))
        company = self.setup_other_company()['company']
        user = self.make_user('outside', 'manager')
        user.write({'company_ids': [Command.set(company.ids)], 'company_id': company.id})
        for allowed in (company.ids, d.company_id.ids):
            with self.assertRaises(AccessError):
                d.with_user(user).with_context(allowed_company_ids=allowed).action_execute_allocation()
        self.money(inv.amount_residual, 1000)

    def test_rejected_cash_basis(self):
        tax = self.tax(cash=True)
        inv = self.invoice(tax=tax)
        d = self.ready(self.init_payment(500, post=True), (inv, 200))
        self.env.company.tax_cash_basis_journal_id = False
        with self.assertRaises(ValidationError):
            d.action_execute_allocation()
        self.money(inv.amount_residual, 1100)


    def test_read_only(self):
        inv = self.invoice()
        d = self.ready(self.init_payment(500, post=True), (inv, 200))
        self.env['ir.access'].with_user(self.env.ref('base.user_admin')).create({
            'name': 'Invoice view only',
            'model_id': self.env.ref('account.model_account_move').id,
            'operation': 'u', 'domain': repr([('id', '!=', inv.id)])})
        self.assertTrue(d.has_access('read'))
        self.assertFalse(d.can_execute)
        with self.assertRaises(AccessError):
            d.action_execute_allocation()
        self.money(inv.amount_residual, 1000)

    def test_fiscal_lock(self):
        inv, pay = self.discount_fixture('2019-01-11')
        d = self.ready(pay, (inv, 1078))
        self.env.company.fiscalyear_lock_date = pay.date
        before = self.baseline(d)
        with self.assertRaises(ValidationError):
            d.action_execute_allocation()
        self.assertEqual(before, self.baseline(d))

    def test_previous_and_separate(self):
        pay = self.init_payment(10000, post=True)
        settled = self.invoice(3000)
        self.match(settled, pay)
        old = self.ar(settled).matched_credit_ids
        d = self.ready(pay, (self.invoice(6000), 5500))
        self.assertTrue(d.can_execute)
        d.action_execute_allocation()
        self.money(d.available_amount_snapshot, 7000)
        self.money(d.receipt_after, 1500)
        self.assertEqual(self.ar(settled).matched_credit_ids, old)
        self.assertNotIn(old.id, d.execution_status()['surviving'])
        self.assertFalse(d.can_execute)

    def test_customer_revalidation(self):
        d = self.ready(self.init_payment(500, post=True), (self.invoice(), 200))
        # Simulate a corrupt relationship below the public ORM guard.
        d._record_execution({'partner_id': self.partner_b.id})
        with self.assertRaises(ValidationError):
            d.action_execute_allocation()
        self.assertFalse(d.evidence)


