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
    tax = spike.TestAccounting.tax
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
        d.action_execute_allocation()
        logging.getLogger(__name__).info('EXEC %s %.4f queries %s states %s', n, perf_counter()-t,
            self.cr.sql_log_count-q, set(d.line_ids.invoice_id.mapped('payment_state')))
        self.assertEqual(d.line_ids.mapped('outstanding_before'), [0]*(n-1)+[500])
        self.assertEqual(before[0][:2], self.baseline(d)[0][:2])
        self.money(d.actual_cash, n*1000-500)
        self.money(d.receipt_after, 0)

    def test_primary(self):
        self.run_batch(10)

    def test_scale(self):
        self.run_batch(50)

    def test_hundred(self):
        self.run_batch(100)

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
        for line, amount in zip(term.line_ids, [40, 60]):
            self.assertTrue(line)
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
        for method in ('_discount', '_verify', '_snapshot', '_finish'):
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
        for increment, cash in [(1, 333), (.001, 333.123), (.05, 333.15)]:
            self.env.company.currency_id.rounding = increment
            inv = self.invoice()
            d = self.ready(self.init_payment(500, post=True), (inv, cash))
            d.action_execute_allocation()
            self.money(inv.amount_residual, 1000-cash)
            self.money(d.receipt_after, 500-cash)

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

