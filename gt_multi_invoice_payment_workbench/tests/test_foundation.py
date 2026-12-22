from psycopg2 import IntegrityError

from odoo import Command
from odoo.exceptions import ValidationError
from odoo.tools import mute_logger
from odoo.tests import Form, tagged
from .common import MODULE, WorkbenchCase


@tagged('post_install', '-at_install')
class TestFoundation(WorkbenchCase):
    def test_03_04_registry_views(self):
        for model, names in [(self.headers, 'payment_id state execution_key line_ids available_cash'),
                             (self.lines, 'allocation_id invoice_id cash_allocation_amount remaining_after')]:
            self.assertFalse(set(names.split()) - model._fields.keys())
        self.assertTrue(self.env.ref(MODULE + '.allocation_menu').action)
        for kind in ('list', 'form', 'search'):
            view = self.env.ref(MODULE + '.allocation_' + kind)
            self.assertTrue(self.headers.get_view(view.id, kind)['arch'])

    def test_05_06_18_draft(self):
        draft = self.draft()
        line = self.add(draft, self.invoice(), 500)
        self.assertEqual(draft.line_ids, line)
        self.assertEqual(draft.state, 'draft')
        self.money(draft.unallocated_cash_amount, 500)
        self.money(line.remaining_after, 500)
        draft.action_cancel()
        self.assertEqual(draft.state, 'cancelled')

    def test_07_duplicate(self):
        draft, inv = self.draft(), self.invoice()
        self.add(draft, inv)
        with self.assertRaises(IntegrityError), mute_logger('odoo.sql_db'), self.cr.savepoint():
            self.add(draft, inv)

    def test_08_32_amounts(self):
        draft = self.draft()
        inv = self.invoice()
        for amount in (-1, 1000.01):
            with self.assertRaises(ValidationError), self.cr.savepoint():
                self.add(draft, inv, amount)
        line = self.add(draft, inv, 499.995)
        self.money(line.cash_allocation_amount, 500)
        other = self.invoice()
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.add(draft, other, 500.01)
        self.add(draft, other, 500)
        self.money(draft.unallocated_cash_amount, 0)

    def test_09_currency(self):
        foreign = self.setup_other_currency('EUR' if self.env.company.currency_id.name != 'EUR' else 'USD')
        draft = self.draft()
        inv = self.invoice(currency_id=foreign)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.add(draft, inv)

    def test_10_11_12_13_14_15_ineligible(self):
        draft = self.draft()
        cancelled = self.invoice(post=False)
        cancelled.button_cancel()
        settled = self.invoice()
        (self.ar(settled) + self.ar(self.init_payment(1000, post=True).move_id)).reconcile()
        wrong = self.invoice(post=False)
        self.ar(wrong).account_id = self.partner_b.property_account_receivable_id
        wrong.action_post()
        self.assertNotEqual(self.ar(wrong).account_id, self.ar(settled).account_id)
        cases = [self.invoice(post=False), cancelled, settled, self.invoice(move_type='in_invoice'),
                 self.invoice(partner_id=self.partner_b), wrong]
        for index, inv in enumerate(cases, 10):
            with self.subTest(target=index), self.assertRaises(ValidationError), self.cr.savepoint():
                self.add(draft, inv)

    def test_16_unavailable(self):
        spent = self.init_payment(1000, post=True)
        (self.ar(self.invoice()) + self.ar(spent.move_id)).reconcile()
        for pay in (spent, self.init_payment(1000), self.init_payment(-1000, post=True)):
            with self.assertRaises(ValidationError), self.cr.savepoint():
                self.draft(pay)

    def test_form_workflow(self):
        pay = self.init_payment(1000, post=True)
        inv = self.invoice()
        form = Form(self.headers)
        form.partner_id = self.partner_a
        form.payment_id = pay
        with form.line_ids.new() as row:
            row.invoice_id = inv
            row.cash_allocation_amount = 250
        draft = form.save()
        self.money(draft.remaining_invoice_balance, 750)
        self.money(draft.unallocated_cash_amount, 750)

    def test_installments_and_used_receipt(self):
        terms = self.env['account.payment.term'].create({
            'name': 'Two installments',
            'line_ids': [Command.create(dict(value='percent', value_amount=50, nb_days=days))
                         for days in (10, 30)],
        })
        invoice = self.invoice(invoice_payment_term_id=terms)
        self.assertEqual(len(self.ar(invoice)), 2)
        payment = self.init_payment(1500, post=True)
        (self.ar(self.invoice()) + self.ar(payment.move_id)).reconcile()
        draft = self.draft(payment)
        self.money(draft.available_cash, 500)
        line = self.add(draft, invoice, 500)
        self.money(line.outstanding_before, 1000)
        self.money(line.remaining_after, 500)
        self.money(draft.unallocated_cash_amount, 0)
