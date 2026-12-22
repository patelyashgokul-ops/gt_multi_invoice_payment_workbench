from odoo.tests import tagged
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
