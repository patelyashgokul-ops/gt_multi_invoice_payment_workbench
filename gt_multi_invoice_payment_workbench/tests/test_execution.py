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
