from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.tests.common import new_test_user

MODULE = 'gt_multi_invoice_payment_workbench'


class WorkbenchCase(AccountTestInvoicingCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.actor = cls.make_user('preparer')
        cls.headers = cls.env['gt.payment.allocation'].with_user(cls.actor)
        cls.lines = cls.env['gt.payment.allocation.line'].with_user(cls.actor)

    @classmethod
    def make_user(cls, login, role='user', native='account.group_account_invoice'):
        return new_test_user(cls.env, login=login, groups=f'{native},{MODULE}.group_{role}',
                             company_id=cls.env.company.id, company_ids=[(6, 0, cls.env.company.ids)])

    def invoice(self, amount=1000, post=True, tax=None, **kwargs):
        kwargs.setdefault('partner_id', self.partner_a)
        return self._create_invoice(
            invoice_date='2019-01-01', post=post,
            invoice_line_ids=[self._prepare_invoice_line(
                name='Services', price_unit=amount, tax_ids=tax or self.env['account.tax'])],
            **kwargs)

    def draft(self, payment=None, **kwargs):
        payment = payment or self.init_payment(1000, post=True)
        return self.headers.create(dict(payment_id=payment.id, partner_id=self.partner_a.id, **kwargs))

    def add(self, draft, invoice, amount=0):
        return self.lines.create(dict(allocation_id=draft.id, invoice_id=invoice.id,
                                      cash_allocation_amount=amount))

    def money(self, actual, expected):
        self.assertEqual(self.env.company.currency_id.compare_amounts(actual, expected), 0, (actual, expected))

    @staticmethod
    def ar(move):
        return move.line_ids.filtered(lambda l: l.account_type == 'asset_receivable')

