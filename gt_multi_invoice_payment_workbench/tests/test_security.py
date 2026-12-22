from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import new_test_user

from .common import WorkbenchCase


@tagged('post_install', '-at_install')
class TestSecurity(WorkbenchCase):
    def test_17_19_24_rights(self):
        draft = self.draft()
        line = self.add(draft, self.invoice(), 300)
        for user in (new_test_user(self.env, login='internal'),
                     new_test_user(self.env, login='external', groups='base.group_portal'),
                     self.make_user('other_preparer'),
                     self.make_user('no_account', 'manager', 'base.group_user')):
            for rec in (draft, line):
                target = rec.with_user(user)
                with self.assertRaises(AccessError):
                    target.read()
                if target.browse().has_access('read'):
                    self.assertFalse(target.search_count([('id', '=', target.id)]))
                else:
                    with self.assertRaises(AccessError):
                        target.search_count([('id', '=', target.id)])
            with self.assertRaises(AccessError):
                line.with_user(user).write({'cash_allocation_amount': 1})
            with self.assertRaises(AccessError):
                self.lines.with_user(user).create(dict(allocation_id=draft.id, invoice_id=line.invoice_id.id))
        manager = self.make_user('reviewer', 'manager', 'account.group_account_manager')
        draft.with_user(manager).write({'notes': 'Reviewed'})
        self.assertEqual(draft.notes, 'Reviewed')

    def test_20_21_company(self):
        draft = self.draft()
        line = self.add(draft, self.invoice())
        company = self.setup_other_company()['company']
        outsider = self.make_user('other_company_manager', 'manager')
        outsider.write({'company_ids': [(6, 0, company.ids)], 'company_id': company.id})
        for rec in (draft, line):
            target = rec.with_user(outsider).with_context(allowed_company_ids=company.ids)
            self.assertFalse(target.search_count([('id', '=', rec.id)]))
            with self.assertRaises(AccessError):
                target.read()
            with self.assertRaises(AccessError):
                target.with_context(allowed_company_ids=self.env.company.ids).read()
        with self.assertRaises(AccessError):
            draft.with_user(outsider).with_context(allowed_company_ids=company.ids).action_cancel()
        with self.assertRaises((AccessError, ValidationError)), self.cr.savepoint():
            self.draft(draft.payment_id, company_id=company.id)
        inv = self.invoice(company_id=company)
        with self.assertRaises((AccessError, ValidationError)), self.cr.savepoint():
            self.add(draft, inv)
        self.actor.write({'company_ids': [(4, company.id)]})
        with self.assertRaisesRegex(UserError, "company"), self.cr.savepoint():
            self.lines.with_context(allowed_company_ids=(company | self.env.company).ids).create(
                dict(allocation_id=draft.id, invoice_id=inv.id))

    def test_22_23_protected(self):
        draft = self.draft()
        line = self.add(draft, self.invoice())
        for vals in ({'state': 'executed'}, {'available_amount_snapshot': 500},
                     {'execution_key': 'forged'}, {'prepared_by': self.env.uid}):
            with self.assertRaises(AccessError):
                draft.write(vals)
            with self.assertRaises(AccessError):
                self.draft(draft.payment_id, **vals)
        for vals in ({'discount_amount': 1}, {'outstanding_after_execution': 1}, {'allocation_id': draft.id}):
            with self.assertRaises(AccessError):
                line.write(vals)
        forged = self.headers.with_context(default_state='executed', default_execution_key='x').create(
            dict(payment_id=draft.payment_id.id, partner_id=self.partner_a.id))
        self.assertEqual(forged.state, 'draft')
        self.assertFalse(forged.execution_key)
        draft.action_cancel()
        with self.assertRaises(AccessError):
            line.unlink()
        with self.assertRaises(AccessError):
            line.write({'selected': False})
        with self.assertRaises(AccessError):
            draft.unlink()
        with self.assertRaises(AccessError):
            draft.action_cancel()

    def test_native_invoice_restriction(self):
        draft = self.draft()
        invoice = self.invoice()
        line = self.add(draft, invoice, 100)
        admin = self.env.ref('base.user_admin')
        self.env['ir.access'].with_user(admin).create({
            'name': 'Temporary invoice restriction',
            'model_id': self.env.ref('account.model_account_move').id,
            'operation': 'r',
            'domain': repr([('id', '!=', invoice.id)]),
        })
        for record in (invoice.with_user(self.actor), draft, line):
            self.assertFalse(record.search_count([('id', '=', record.id)]))
            with self.assertRaises(AccessError):
                record.read()
