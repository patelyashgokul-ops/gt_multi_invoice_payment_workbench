from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from .common import MODULE, WorkbenchCase
from . import test_execution


@tagged('post_install', '-at_install')
class TestHistory(WorkbenchCase):
    ready = test_execution.TestExecution.ready
    tax = test_execution.TestExecution.tax
    discount_fixture = test_execution.TestExecution.discount_fixture

    def render(self, d):
        return d.env['ir.actions.report']._render_qweb_html(MODULE + '.summary', d.ids)[0].decode()

    def test_original_matches(self):
        a, b, c = [self.invoice() for _ in range(3)]
        d = self.ready(self.init_payment(2500, post=True), (a, 1000), (b, 1000), (c, 500))
        self.assertIn('NOT EXECUTED', self.render(d))
        self.assertTrue(d.name.startswith('PA-'))
        self.assertEqual(d.summary_cash, 2500)
        d.action_execute_allocation()
        original = d.evidence
        self.assertEqual((d.checked_status, d.settled_count, d.part_count), ('intact', 2, 1))
        self.assertEqual(d.action_receipt()['res_id'], d.payment_id.id)
        self.assertEqual(d.line_ids[0].action_invoice()['res_id'], d.line_ids[0].invoice_id.id)
        self.assertEqual(set(d.action_invoices()['domain'][0][2]), {a.id, b.id, c.id})
        self.assertEqual(d.action_entries()['res_id'], d.payment_id.move_id.id)
        self.assertIn(d.execution_key, self.render(d))
        self.ar(b).matched_credit_ids.unlink()
        other = self.init_payment(1000, post=True)
        (self.ar(other.move_id) + self.ar(b)).reconcile()
        d.action_refresh_status()
        self.assertEqual(d.checked_status, 'partial')
        self.assertEqual(b.amount_residual, 0)
        self.assertIn(d, self.headers.search([('checked_status', '=', 'partial')]))
        self.assertTrue(self.headers._read_group([('id', '=', d.id)], ['partner_id', 'state'], ['__count']))
        self.assertTrue(d.observations)
        for inv in (a, c):
            self.ar(inv).matched_credit_ids.unlink()
        (self.ar(d.payment_id.move_id) + self.ar(a)).reconcile()
        d.action_refresh_status()
        self.assertEqual(d.checked_status, 'removed')
        self.assertEqual(d.state, 'executed')
        self.assertEqual(d.evidence, original)
        self.assertEqual(d.summary_cash, 2500)
        self.assertEqual(d.line_ids.mapped('history_before'), [1000] * 3)
        self.assertTrue(all(d.line_ids.mapped('match_details')))
        html = self.render(d)
        self.assertIn('Fully unreconciled', html)
        self.assertIn('2,500', html)
        self.assertEqual(b.amount_residual, 0)

    def test_cancel_receipt(self):
        pay = self.init_payment(1000, post=True)
        d = self.ready(pay, (self.invoice(), 1000))
        d.action_execute_allocation()
        pay.action_cancel()
        d.action_refresh_status()
        self.assertEqual(d.checked_status, 'receipt')
        self.assertIn('Receipt reversed', self.render(d))
        self.assertEqual(d.actual_cash, 1000)

    def test_stale_preview(self):
        pay = self.init_payment(1000, post=True)
        d = self.ready(pay, (self.invoice(), 900))
        (self.ar(pay.move_id) + self.ar(self.invoice(700))).reconcile()
        self.assertTrue(d.stale)
        self.assertEqual((d.summary_credit, d.available_cash), (100, 300))
        for call in (d.action_print_summary, lambda: self.render(d)):
            with self.assertRaisesRegex(UserError, "Refresh"):
                call()

    def test_stale_discount_preview(self):
        inv, pay = self.discount_fixture('2019-01-11')
        d = self.ready(pay, (inv, 1078))
        inv.invoice_payment_term_id.discount_days = 5
        with self.assertRaisesRegex(UserError, "Refresh"):
            self.render(d)

    def test_posted_reversal(self):
        pay = self.init_payment(1000, post=True)
        d = self.ready(pay, (self.invoice(), 1000))
        d.action_execute_allocation()
        reverse = pay.move_id._reverse_moves(cancel=True)
        self.assertEqual(reverse.state, 'posted')
        d.action_refresh_status()
        self.assertEqual(d.checked_status, 'receipt')
        self.assertIn(str(reverse.id), d.observations)
        self.assertEqual(d.summary_cash, 1000)

    def test_discount_review(self):
        inv, pay = self.discount_fixture('2019-01-11')
        d = self.ready(pay, (inv, 1078))
        d.action_execute_allocation()
        self.assertEqual(len(d.action_entries()['domain'][0][2]), 2)
        self.ar(inv).matched_credit_ids.unlink()
        d.action_refresh_status()
        self.assertEqual(d.checked_status, 'review')
        self.assertEqual(d.summary_discount, 22)

    def test_review_permissions(self):
        d = self.ready(self.init_payment(1000, post=True), (self.invoice(), 750))
        d.action_execute_allocation()
        for vals in ({'checked_status': 'removed'}, {'observations': 'forged'}, {'summary_cash': 0}):
            with self.assertRaises(AccessError):
                d.write(vals)
        with self.assertRaises(AccessError):
            d.with_context(manager=True).action_review_reversal()
        manager = self.make_user('review', 'manager', 'account.group_account_manager')
        action = d.with_user(manager).action_review_reversal()
        self.assertEqual(action['res_model'], 'account.move')
        self.assertEqual(action['views'][0], (self.env.ref('account.view_move_tree').id, 'list'))
        self.assertEqual(set(action['domain'][0][2]), {d.payment_id.move_id.id, d.line_ids.invoice_id.id})
        with self.assertRaises(AccessError):
            d.with_user(self.make_user('limited', 'manager')).action_review_reversal()
        peer = self.make_user('peer')
        for user in (peer, manager):
            if user == manager:
                other = self.setup_other_company()['company']
                user.write({'company_ids': [(6, 0, other.ids)], 'company_id': other.id})
            target = d.with_user(user).with_context(allowed_company_ids=user.company_ids.ids)
            self.assertFalse(target.search_count([('checked_status', '=', 'intact')]))
            for operation in (target.action_receipt, target.action_invoices, target.action_entries,
                              target.action_refresh_status, target.execution_status,
                              target.action_print_summary, lambda: self.render(target)):
                with self.assertRaises(AccessError):
                    operation()

    def test_missing_and_restricted(self):
        d = self.ready(self.init_payment(1000, post=True), (self.invoice(), 500))
        d.action_execute_allocation()
        from ..models.history import open_native
        with self.assertRaises(UserError):
            open_native(d.env['account.move'].browse(999999999))
        self.env['ir.access'].with_user(self.env.ref('base.user_admin')).create({
            'name': 'Restricted matches', 'model_id': self.env.ref('account.model_account_partial_reconcile').id,
            'operation': 'r', 'domain': repr([('id', '!=', d._matches()[0]['partial'])]),
        })
        self.assertEqual(d._current()['status'], 'unavailable')
        with self.assertRaises(UserError):
            d.action_refresh_status()
        self.assertEqual(d.checked_status, 'intact')
        self.assertIn('Unavailable', self.render(d))
