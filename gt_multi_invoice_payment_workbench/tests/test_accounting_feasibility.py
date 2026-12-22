"""Phase 1 standalone native accounting experiments, independent of execution actions."""
from unittest.mock import patch

from odoo import Command
from odoo.tests import tagged
from .common import WorkbenchCase


@tagged('post_install', '-at_install')
class TestAccounting(WorkbenchCase):
    def exact(self, invoice, payment, amount):
        debit, credit = self.ar(invoice), self.ar(payment.move_id)
        pair = debit + credit
        currency = invoice.company_currency_id
        for line, available in [(debit, debit.amount_residual), (credit, -credit.amount_residual)]:
            self.assertEqual(line.currency_id, currency)
            self.assertGreaterEqual(currency.compare_amounts(available, amount), 0)
        self.assertGreater(currency.compare_amounts(amount, 0), 0)
        original = type(pair)._prepare_reconciliation_plan

        def capped(lines, plan, values, shadowed_aml_values=None):
            # Scope the experiment to this pair's virtual working balances.
            if plan['amls'] == pair or plan['amls'] == credit + debit:
                values = dict(values)
                values[debit] = dict(values[debit], amount_residual=amount, amount_residual_currency=amount)
            return original(lines, plan, values, shadowed_aml_values)

        with patch.object(type(pair), '_prepare_reconciliation_plan', capped):
            pair.reconcile()
        partial = debit.matched_credit_ids.filtered(lambda p: p.credit_move_id == credit)
        self.money(partial.amount, amount)
        self.money(partial.debit_amount_currency, amount)
        self.money(partial.credit_amount_currency, amount)
        return partial

    def balanced(self, *moves):
        for move in moves:
            self.assertEqual(move.state, 'posted')
            self.money(sum(move.line_ids.mapped('balance')), 0)

    def scenario(self, receipt, amounts, manual=False):
        invoices = [self.invoice() for _ in amounts]
        payments = self.env['account.payment']
        before = payments.search([])
        payment = self.init_payment(receipt, post=True)
        credit = self.ar(payment.move_id)
        moves = self.env['account.move'].search([])
        for invoice, amount in zip(invoices, amounts):
            if manual:
                self.exact(invoice, payment, amount)
            else:
                (self.ar(invoice) + credit).reconcile()
        self.assertEqual(payments.search([]) - before, payment)
        self.assertEqual(set(moves.ids), set(self.env['account.move'].search([]).ids))
        self.assertEqual(len(payment.move_id.line_ids), 2)
        self.money(-credit.amount_residual, receipt - sum(amounts))
        for invoice, amount in zip(invoices, amounts):
            self.money(invoice.amount_residual, 1000 - amount)
            partial = self.ar(invoice).matched_credit_ids
            self.assertEqual(partial.credit_move_id, credit)
            self.money(partial.amount, amount)
        self.balanced(payment.move_id, *invoices)
        return payment, invoices

    def test_25_standard(self):
        self.scenario(2500, [1000, 1000, 500])

    def test_26_exact(self):
        self.scenario(1500, [500] * 3, manual=True)

    def test_27_excess(self):
        self.scenario(2500, [1000, 1000])

    def tax(self, cash=False):
        vals = dict(name='Workbench 10%', amount=10, amount_type='percent', price_include_override='tax_excluded')
        if cash:
            self.env.company.tax_exigibility = True
            vals.update(tax_exigibility='on_payment',
                        cash_basis_transition_account_id=self.company_data['default_account_tax_sale'].copy().id)
        return self.tax_sale_a.copy(vals)

    def discount_fixture(self, date):
        term = self.env['account.payment.term'].create({
            'name': '2% within ten days', 'early_discount': True, 'discount_days': 10,
            'discount_percentage': 2, 'early_pay_discount_computation': 'included',
            'line_ids': [Command.create({'value': 'percent', 'value_amount': 100, 'nb_days': 30})],
        })
        invoice = self.invoice(tax=self.tax(), invoice_payment_term_id=term)
        payment = self.init_payment(1078, post=True, date=date)
        self.money(invoice.amount_total, 1100)
        self.money(self.ar(invoice).discount_amount_currency, 1078)
        return invoice, payment

    def test_28_native_discount(self):
        inv, pay = self.discount_fixture('2019-01-11')
        self.assertTrue(inv._is_eligible_for_early_payment_discount(pay.currency_id, pay.date))
        term = self.ar(inv)
        diff = inv.amount_residual - pay.amount
        self.money(diff, 22)
        parts = inv._get_invoice_counterpart_amls_for_early_payment_discount(
            [dict(aml=term, balance=-term.amount_residual, amount_currency=-term.amount_residual_currency)], diff)
        self.assertFalse(parts['exchange_lines'])
        lines = [Command.create(vals) for group in parts.values() for vals in group]
        # The native helper supplies all discount/tax details. Balance them against AR.
        lines.append(Command.create(dict(account_id=term.account_id.id, partner_id=term.partner_id.id,
                                         name='Early payment discount', balance=-diff)))
        adjustment = self.env['account.move'].create(dict(move_type='entry', date=pay.date, line_ids=lines))
        adjustment.action_post()
        loss = inv.company_id.account_journal_early_pay_discount_loss_account_id
        self.money(sum(adjustment.line_ids.filtered(lambda l: l.account_id == loss).mapped('balance')), 20)
        self.money(sum(adjustment.line_ids.filtered('tax_repartition_line_id').mapped('balance')), 2)
        (term + self.ar(pay.move_id) + self.ar(adjustment)).reconcile()
        self.money(inv.amount_residual, 0)
        self.assertTrue(term.full_reconcile_id)
        self.assertEqual(len(pay.move_id.line_ids), 2)
        self.balanced(inv, pay.move_id, adjustment)

    def test_29_expired(self):
        inv, pay = self.discount_fixture('2019-01-12')
        self.assertFalse(inv._is_eligible_for_early_payment_discount(pay.currency_id, pay.date))
        (self.ar(inv) + self.ar(pay.move_id)).reconcile()
        self.money(inv.amount_residual, 22)
        self.balanced(inv, pay.move_id)

    def test_30_cash_basis(self):
        inv = self.invoice(tax=self.tax(cash=True))
        pay = self.init_payment(900, post=True)
        partial = self.exact(inv, pay, 550)
        self.money(inv.amount_residual, 550)
        self.money(self.ar(pay.move_id).amount_residual, -350)
        entry = inv.tax_cash_basis_created_move_ids
        self.assertEqual(entry.tax_cash_basis_rec_id, partial)
        self.money(sum(entry.line_ids.filtered('tax_repartition_line_id').mapped('balance')), -50)
        self.balanced(inv, pay.move_id, entry)
        partial.unlink()
        self.money(inv.amount_residual, 1100)
        self.money(self.ar(pay.move_id).amount_residual, -900)
        self.assertFalse(entry.exists())  # Unlocked journal permits native removal.
        self.assertFalse(inv.tax_cash_basis_created_move_ids)

    def test_31_selective_unreconcile(self):
        pay, invoices = self.scenario(1500, [500] * 3, manual=True)
        unaffected = self.ar(invoices[1]).matched_credit_ids
        self.ar(invoices[0]).matched_credit_ids.unlink()
        self.money(invoices[0].amount_residual, 1000)
        self.money(self.ar(pay.move_id).amount_residual, -500)
        self.assertEqual(self.ar(invoices[1]).matched_credit_ids, unaffected)
        self.assertEqual(unaffected.credit_move_id.move_id, pay.move_id)
        self.money(invoices[1].amount_residual, 500)
        self.money(invoices[2].amount_residual, 500)
        self.balanced(pay.move_id, *invoices)


    def test_commercial_example(self):
        self.scenario(9500, [1000] * 9 + [500])
