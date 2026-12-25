{
    'name': 'Multi-Invoice Payment Workbench',
    'version': '20.0.1.0.0',
    'author': 'Golok Technology',
    'support': 'patelyash.gokul@gmail.com',
    'live_test_url': 'https://mail.google.com/mail/?view=cm&fs=1&to=patelyash.gokul%40gmail.com&su=Schedule%20Demo%20-%20Multi-Invoice%20Payment%20Workbench',
    'category': 'Accounting',
    'summary': 'Allocate one customer receipt across invoices and track native reconciliations',
    'description': 'Review installment balances, allocate exact amounts or use automatic ordering, '
                   'then reconcile existing company-currency receipts and print settlement history.',
    'license': 'OPL-1',
    'price': 59.0,
    'currency': 'USD',
    'images': ['static/description/banner.gif'],
    'depends': ['account'],
    'data': ['security/groups.xml', 'security/ir.access.csv', 'views/allocation.xml', 'views/summary.xml'],
    'assets': {'web.assets_backend': ['gt_multi_invoice_payment_workbench/static/src/workbench.scss']},
    'installable': True,
}
