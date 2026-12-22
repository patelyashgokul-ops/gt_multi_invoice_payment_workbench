import logging
from time import perf_counter

from odoo import Command
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged

from .common import WorkbenchCase
from ..models.planner import calculate

_logger = logging.getLogger(__name__)


@tagged('post_install', '-at_install')
class TestPlanning(WorkbenchCase):
    def automatic(self, amount, method='oldest_due_first'):
        return self.draft(self.init_payment(amount, post=True, date='2019-01-11'), allocation_method=method)

    def terms(self, days=(10, 30), discount=False):
        return self.env['account.payment.term'].create(dict(
            name='Planning terms', early_discount=discount, discount_days=10, discount_percentage=2,
            early_pay_discount_computation='included',
            line_ids=[Command.create(dict(value='percent', value_amount=100 / len(days), nb_days=d))
                      for d in days]))

    def match(self, inv, pay):
        (self.ar(inv) + self.ar(pay.move_id)).reconcile()

    def test_01_12_discovery(self):
        pay = self.init_payment(1200, post=True)
        closed = self.invoice(200)
        self.match(closed, pay)
        d = self.draft(pay)
        self.money(d.available_cash, 1000)
        eligible = self.invoice()
        self.invoice(post=False)
        self.invoice(post=False).button_cancel()
        self.invoice(move_type='out_refund')
        self.invoice(move_type='in_invoice')
        self.invoice(partner_id=self.partner_b)
        self.invoice(company_id=self.setup_other_company()['company'])
        self.invoice(currency_id=self.setup_other_currency('EUR' if d.currency_id.name != 'EUR' else 'USD'))
        wrong = self.invoice(post=False)
        self.ar(wrong).account_id = self.partner_b.property_account_receivable_id
        wrong.action_post()
        d.action_load_outstanding()
        self.assertEqual(d.line_ids.invoice_id, eligible)
        self.match(eligible, pay)
        with self.assertRaises(ValidationError):
            self.draft(pay)
        with self.assertRaises(ValidationError):
            d.action_prepare_allocation()
        for unsupported in (self.init_payment(-50, post=True), self.init_payment(50)):
            with self.assertRaises(ValidationError), self.cr.savepoint():
                self.draft(unsupported)

    def test_13_20_order(self):
        a = self.invoice(invoice_payment_term_id=self.terms())
        b = self.invoice(invoice_payment_term_id=self.terms((20,)))
        c = self.invoice()
        d = self.automatic(1100)
        d.action_load_outstanding()
        x, y, z = d.line_ids.sorted(lambda l: l.invoice_id.id)
        self.assertEqual([x.invoice_id, y.invoice_id, z.invoice_id], [a, b, c])
        z.selected = False
        d.action_auto_allocate()
        self.assertEqual([x.cash_allocation_amount, y.cash_allocation_amount, z.cash_allocation_amount], [500,600,0])
        self.money(d.all_remaining - d.remaining_invoice_balance, 1000)
        first = d.fingerprint
        d.action_auto_allocate()
        self.assertEqual(first, d.fingerprint)
        d.allocation_method = 'newest_invoice_first'
        d.action_auto_allocate()
        self.money(y.cash_allocation_amount, 1000)
        d.allocation_method = 'custom_priority'
        x.priority_sequence = 30
        d.action_auto_allocate()
        self.money(y.cash_allocation_amount, 1000)
        y.priority_sequence = 30
        d.action_auto_allocate()
        self.money(x.cash_allocation_amount, 1000)
        self.assertEqual(len(d.plan['steps']), 3)

    def test_21_26_manual(self):
        d = self.draft(self.init_payment(1500, post=True))
        for _i in range(3):
            self.add(d, self.invoice(), 500)
        d.action_refresh_outstanding()
        self.assertEqual(d.line_ids.mapped('cash_allocation_amount'), [500]*3)
        self.assertEqual(d.line_ids.mapped('remaining_after'), [500]*3)
        for amount in (-1, float('nan'), float('inf'), 1001, 501):
            with self.assertRaises(ValidationError), self.cr.savepoint():
                d.line_ids[0].cash_allocation_amount = amount
        with self.assertRaises(ValidationError):
            d.action_auto_allocate()
        d.action_prepare_allocation()
        self.assertEqual([s['cash'] for s in d._execution_plan()['steps']], [500]*3)
        d.action_return_to_draft()
        self.match(d.line_ids[0].invoice_id.with_env(self.env), self.init_payment(600, post=True))
        with self.assertRaises(ValidationError):
            d.action_prepare_allocation()
        d.action_refresh_outstanding()
        self.assertTrue(d.warning)
        self.assertEqual(d.line_ids[0].status, 'invalid')
        self.money(d.line_ids[0].cash_allocation_amount, 500)

    def test_27_35_discounts(self):
        term = self.terms((30,), True)
        plain = self.invoice()
        large = self.invoice(2000, invoice_payment_term_id=term)
        inv = self.invoice(invoice_payment_term_id=term)
        d = self.automatic(990, 'discount_first')
        d.action_load_outstanding()
        d.action_auto_allocate()
        line = d.line_ids.filtered(lambda l: l.invoice_id == inv)
        self.money(line.opportunity, 20)
        self.money(line.cash_allocation_amount, 980)
        self.money(d.eligible_discount_total, 20)
        self.money(d.line_ids.filtered(lambda l: l.invoice_id == plain).cash_allocation_amount, 10)
        self.assertEqual(d.plan['steps'][0]['invoice'], inv.id)
        with self.assertRaises(AccessError):
            line.discount_amount = 55
        d.action_prepare_allocation()
        short = self.automatic(500, 'discount_first')
        self.add(short, inv)
        short.action_auto_allocate()
        self.money(short.eligible_discount_total, 0)
        expired = self.draft(self.init_payment(980, date='2019-01-12', post=True))
        self.money(self.add(expired, inv, 980).opportunity, 0)
        manual = self.draft(self.init_payment(980, date='2019-01-11', post=True))
        self.money(self.add(manual, inv, 980).discount_amount, 20)
        self.match(large, self.init_payment(5, post=True))
        self.money(self.add(manual, large).opportunity, 0)
        term.early_pay_discount_computation = 'excluded'
        with self.assertRaises(ValidationError):
            manual.action_prepare_allocation()
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.add(self.draft(), inv)

    def test_native_tax_and_changed_inputs(self):
        tax = self.tax_sale_a.copy(dict(name='Planning 10%', amount=10, amount_type='percent',
                                        price_include_override='tax_excluded'))
        term = self.terms((30,), True)
        inv = self.invoice(tax=tax, invoice_payment_term_id=term)
        d = self.automatic(1078, 'discount_first')
        self.add(d, inv)
        d.action_auto_allocate()
        self.money(d.eligible_discount_total, 22)
        self.assertEqual(sorted(item[2] for item in d.plan['rows'][0]['adjustment']), [2, 20])
        d.action_prepare_allocation()
        term.early_discount = False
        with self.assertRaises(ValidationError):
            d._execution_plan()
        d.action_refresh_outstanding()
        self.assertEqual(d.state, 'draft')
        self.assertFalse(d.fingerprint)

    def test_manual_installments_and_stale_invoice(self):
        d = self.draft()
        inv = self.invoice(invoice_payment_term_id=self.terms())
        line = self.add(d, inv, 700)
        self.assertEqual([s['cash'] for s in d.plan['steps']], [500, 200])
        self.match(inv, self.init_payment(100, post=True))
        with self.assertRaises(ValidationError):
            d.action_prepare_allocation()
        d.action_refresh_outstanding()
        self.assertTrue(d.warning)
        self.money(line.cash_allocation_amount, 700)
        d.action_refresh_outstanding()
        d.action_prepare_allocation()
        self.assertEqual([s['cash'] for s in d._execution_plan()['steps']], [400, 300])

    def test_37_44_rounding(self):
        for increment, amounts in [(0.01, [33.33,33.33,33.35]), (1., [33,33,34]),
                                    (0.001, [1.111,2.222]), (0.05, [1.05,1.1])]:
            currency = self.env['res.currency'].new(dict(rounding=increment))
            rows = [dict(invoice=i, selected=True, date='2019-01-01', open=a,
                         terms=[dict(line=i, due='2019-01-01', open=a)]) for i,a in enumerate(amounts)]
            data = calculate(currency, 'oldest_due_first', currency.round(sum(amounts)), rows)
            self.assertTrue(currency.is_zero(data['remaining']))
            self.assertEqual([s['cash'] for s in data['steps']], amounts)
        for excess in (0,200):
            d = self.automatic(1000+excess)
            self.add(d, self.invoice())
            d.action_auto_allocate()
            self.money(d.unallocated_cash_amount, excess)
            self.money(d.remaining_invoice_balance, 0)

    def test_45_59_review(self):
        d = self.automatic(1100)
        line = self.add(d, self.invoice())
        with self.assertRaises(ValidationError):
            d.action_prepare_allocation()
        d.action_auto_allocate()
        with self.assertRaises(AccessError):
            d.with_user(self.make_user('outsider')).action_prepare_allocation()
        for field in ('plan','fingerprint','state'):
            with self.assertRaises(AccessError):
                d.with_context(skip_validation=True).write({field: 'ready'})
        d.action_prepare_allocation()
        self.assertEqual(d.state, 'ready')
        with self.assertRaises(AccessError):
            line.priority_sequence = 5
        d.action_return_to_draft()
        self.assertFalse(d.fingerprint)
        line.priority_sequence = 5
        d.action_auto_allocate()
        self.match(self.invoice(300), d.payment_id.with_env(self.env))
        with self.assertRaises(ValidationError):
            d.action_prepare_allocation()
        d.action_refresh_outstanding()
        self.assertTrue(d.warning)
        d.action_reset_allocation()
        self.assertFalse(d.plan)
        self.money(line.cash_allocation_amount, 0)
        self.assertEqual(line.priority_sequence, 5)
        self.assertTrue(line.selected)

    def benchmark(self, n):
        self.cr.execute("SET LOCAL jit = off")
        term = self.terms() if n > 10 else self.terms((30,))
        moves = self.env['account.move']
        # Keep native posting and payment-state computation separate from timing.
        for start in range(0, n, 20):
            batch = moves.create([
                dict(move_type='out_invoice', partner_id=self.partner_a.id, invoice_date='2019-01-01',
                     invoice_payment_term_id=term.id, invoice_line_ids=[Command.create(dict(
                         name='Test', price_unit=1000, tax_ids=[Command.clear()]))])
                for i in range(start, min(start + 20, n))])
            batch.action_post()
            self.env.flush_all()
            moves |= batch
            _logger.info('Posted %s of %s benchmark invoices', len(moves), n)
        # Fresh test databases may lack statistics on the large native joins.
        self.cr.execute("ANALYZE account_move_line, account_move, account_partial_reconcile, account_payment")
        unrelated = self.invoice(10)
        self.match(unrelated, self.init_payment(10, post=True))
        partial = self.ar(unrelated).matched_credit_ids
        d = self.automatic(1000*n-500)

        def baseline():
            return ([self.env[m].search_count([]) for m in
                     ('account.move','account.payment','account.partial.reconcile')],
                    moves.mapped('payment_state'), self.ar(d.payment_id.move_id).amount_residual,
                    self.ar(unrelated).matched_credit_ids.ids)

        before = baseline()
        self.assertTrue(partial)
        self.env.invalidate_all()
        t = perf_counter()
        q = self.cr.sql_log_count
        d.action_load_outstanding()
        loaded = perf_counter()
        d.action_auto_allocate()
        allocated = perf_counter()
        d.action_prepare_allocation()
        end = perf_counter()
        _logger.info('BENCH %s load %.4f auto %.4f ready %.4f queries %s', n, loaded-t,
                     allocated-loaded, end-allocated, self.cr.sql_log_count-q)
        self.assertEqual(before, baseline())
        self.assertEqual((d.selected_count, d.full_count, d.partial_count), (n,n-1,1))
        self.money(d.remaining_invoice_balance, 500)
        self.money(d.unallocated_cash_amount, 0)
        self.assertEqual(d.line_ids.mapped('cash_allocation_amount'), [1000]*(n-1)+[500])

        return d

    def test_36_60_65_primary(self):
        self.benchmark(10)

    def test_66_hundred(self):
        self.benchmark(100)

    def test_67_five_hundred(self):
        self.benchmark(500)


