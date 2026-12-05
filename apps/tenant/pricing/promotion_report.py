"""تقرير العروض: per promotion in a period — the buy product's quantity on the invoices that got its bonus, the bonus
quantity and its cost, all NET of returns — with the detail per rep and customer. Grouped by promotion_id (two
promotions on one product never mix). The cost is the bonus lines' FIFO cost, the very amounts posted to
«مصروف عروض وبونص», so the report's total equals that account's movement in the period."""
from decimal import Decimal

from django.db.models import DecimalField, F, Sum, Value
from django.db.models.functions import Coalesce

ZERO = Decimal('0')
QTY = DecimalField(max_digits=20, decimal_places=4)


def _base():
    return F('quantity') * Coalesce(F('conversion_factor'), F('uom__conversion_factor'), Value(Decimal('1')),
                                    output_field=QTY)


def promotion_report(date_from, date_to, scope=None):
    """[{promotion, buy_qty, bonus_qty, cost, rows: [{rep, partner, buy_qty, bonus_qty, cost}]}] for the period;
    ``scope(qs, field)`` narrows a line queryset to the user's branches. A fixed number of queries."""
    from apps.tenant.invoicing.models import Invoice, InvoiceLine
    from .models import Promotion
    scope = scope or (lambda qs, field: qs)
    lines = InvoiceLine.objects.filter(invoice__status=Invoice.POSTED, invoice__date__gte=date_from,
                                       invoice__date__lte=date_to)
    lines = scope(lines, 'invoice__branch')
    sign = {Invoice.SALE: 1, Invoice.RETURN_SALE: -1}
    keys = ('invoice__sales_rep_id', 'invoice__partner_id')
    acc = {}                                         # {(promotion_id, rep_id, partner_id): [buy, bonus, cost]}

    def add(key, i, value):
        row = acc.setdefault(key, [ZERO, ZERO, ZERO])
        row[i] += value

    # the bonus: quantity and cost, sales minus returns (by the document's own date, like the entries)
    for r in (lines.filter(is_bonus=True, invoice__invoice_type__in=list(sign)).order_by()
              .values('promotion_id', 'invoice__invoice_type', *keys)
              .annotate(q=Coalesce(Sum(_base(), output_field=QTY), Value(ZERO), output_field=QTY),
                        c=Coalesce(Sum('cogs_amount'), Value(ZERO), output_field=QTY))):
        s = sign[r['invoice__invoice_type']]
        key = (r['promotion_id'], r['invoice__sales_rep_id'], r['invoice__partner_id'])
        add(key, 1, s * r['q'])
        add(key, 2, s * r['c'])
    # the buy product on the sales that got the bonus, minus its returns from those sales
    promos = {p.pk: p for p in Promotion.objects.filter(pk__in={k[0] for k in acc}).select_related('buy_product')}
    carried = {}                                     # sale invoice id -> promotion ids it carried
    for inv_id, pid in (InvoiceLine.objects.filter(is_bonus=True, promotion_id__in=list(promos),
                                                   invoice__invoice_type=Invoice.SALE,
                                                   invoice__status=Invoice.POSTED)
                        .values_list('invoice_id', 'promotion_id').distinct()):
        carried.setdefault(inv_id, set()).add(pid)
    for r in (lines.filter(is_bonus=False, invoice__invoice_type__in=list(sign)).order_by()
              .values('invoice_id', 'invoice__parent_invoice_id', 'invoice__invoice_type', 'product_id', *keys)
              .annotate(q=Coalesce(Sum(_base(), output_field=QTY), Value(ZERO), output_field=QTY))):
        sale_id = r['invoice_id'] if r['invoice__invoice_type'] == Invoice.SALE else r['invoice__parent_invoice_id']
        for pid in carried.get(sale_id, ()):
            if promos[pid].buy_product_id == r['product_id']:
                add((pid, r['invoice__sales_rep_id'], r['invoice__partner_id']), 0,
                    sign[r['invoice__invoice_type']] * r['q'])

    from apps.tenant.invoicing.models import SalesRep
    from apps.tenant.partners.models import Partner
    reps = SalesRep.objects.select_related('employee__user').in_bulk({k[1] for k in acc if k[1]})
    partners = Partner.objects.in_bulk({k[2] for k in acc if k[2]})
    out = {}
    for (pid, rep_id, partner_id), (buy, bonus, cost) in acc.items():
        promo = promos.get(pid)
        if promo is None:
            continue
        entry = out.setdefault(pid, {'promotion': promo, 'buy_qty': ZERO, 'bonus_qty': ZERO, 'cost': ZERO, 'rows': []})
        entry['buy_qty'] += buy
        entry['bonus_qty'] += bonus
        entry['cost'] += cost
        entry['rows'].append({'rep': reps.get(rep_id), 'partner': partners.get(partner_id), 'buy_qty': buy,
                              'bonus_qty': bonus, 'cost': cost})
    result = sorted(out.values(), key=lambda e: e['promotion'].name)
    for e in result:
        e['rows'].sort(key=lambda r: (str(r['rep'] or ''), str(r['partner'] or '')))
    return result
