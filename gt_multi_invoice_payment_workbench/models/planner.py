"""Deterministic planning. Inputs contain only primitives and currency-rounded amounts."""
import hashlib
import json


from odoo.exceptions import ValidationError


def fingerprint(plan):
    data = json.dumps(plan, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def calculate(currency, method, available, rows):
    rnd = currency.round
    cmp = currency.compare_amounts
    remaining = available
    selected = [r for r in rows if r['selected']]
    queue = [(r, t) for r in selected for t in r['terms']]
    result = {r['invoice']: dict(cash=0., discount=0., after=r['open']) for r in rows}
    steps = []

    def take(row, term, amount, discount=0.):
        nonlocal remaining
        if currency.is_zero(amount):
            return
        after = rnd(term['open'] - amount - discount)
        remaining = rnd(remaining - amount)
        if cmp(remaining, 0) < 0:
            raise ValidationError(currency.env._("Reduce cash allocations to the available receipt credit."))
        if cmp(after, 0) < 0 or cmp(amount, 0) < 0:
            raise ValidationError(currency.env._("Invalid installment amount."))
        item = result[row['invoice']]
        item['cash'] = rnd(item['cash'] + amount)
        item['discount'] = discount
        item['after'] = rnd(item['after'] - amount - discount)
        steps.append(dict(invoice=row['invoice'], line=term['line'], cash=amount,
                          discount=discount, after=after))

    if method == 'manual':
        for row in rows:
            amount = row['manual']
            if cmp(amount, 0) < 0 or cmp(amount, row['open'] if row['selected'] else 0) > 0:
                raise ValidationError(currency.env._("Check selection and cash for invoice #%s.", row['invoice']))
            for term in row['terms']:
                cash = min(amount, term['open'])
                discount = row['offer'] if not cmp(cash, row['required']) else 0.
                take(row, term, cash, discount)
                amount = rnd(amount - cash)
    else:
        if method == 'discount_first':
            offers = sorted((r for r in selected if r['offer']),
                            key=lambda r: (r['deadline'], -r['offer'], r['terms'][0]['due'], r['invoice']))
            for row in offers:
                if cmp(remaining, row['required']) >= 0:
                    take(row, row['terms'][0], row['required'], row['offer'])

        def order(pair):
            row, term = pair
            maturity = term['due'], term['line']
            if method == 'newest_invoice_first':
                return -int(row['date'].replace('-', '')), -row['invoice'], maturity
            if method == 'custom_priority':
                return row['priority'], row['invoice'], maturity
            return term['due'], row['date'], row['invoice'], term['line']

        for row, term in sorted(queue, key=order):
            if not result[row['invoice']]['discount']:
                take(row, term, min(remaining, term['open']))

    for row in rows:
        row.update(result[row['invoice']])
    return dict(method=method, available=available, remaining=remaining, rows=rows, steps=steps)

