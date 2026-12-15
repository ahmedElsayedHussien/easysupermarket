"""The composite reports: «الصنف: بيع ومخزون وتغطية»، «العميل: صورة كاملة»، «المورد: صورة كاملة» (engine.composite)."""
from decimal import Decimal

from django.db.models import Case, ExpressionWrapper, F, Q, Value, When
from django.db.models.functions import Greatest
from django.urls import reverse

from .engine.composite import DEC, Column, Composite, Figure, Filter, register_composite
from .engine.definition import Selection
from .sources.open_invoices import PERMISSION_OF, _terms

ZERO = Value(Decimal('0'), output_field=DEC)
NONE = Value(None, output_field=DEC)
STALE = 'راكد'
LIVE_RECEIVED = ['UNDER_COLLECTION', 'COLLECTED']          # received and not bounced / cancelled
LIVE_ISSUED = ['ISSUED', 'CLEARED']


def _dec(expr):
    return ExpressionWrapper(expr, output_field=DEC)


def _number(value):
    return Value(Decimal(value), output_field=DEC)


# ------------------------------------------------------------------------------------------------------- the product
def _warehouses(request):
    from apps.tenant.core.access import filter_by_branch
    from apps.tenant.inventory.models import Warehouse
    qs = filter_by_branch(Warehouse.objects.filter(is_damaged=False), request, 'branch')
    return list(qs.order_by('name').values_list('pk', 'name'))


def _categories(request):
    from apps.tenant.inventory.models import Category
    return [(c.pk, '— ' * c.level + c.name) for c in Category.objects.all()]


def _suppliers(request):
    from apps.tenant.partners.models import Partner
    return list(Partner.objects.filter(partner_type__in=('SUPPLIER', 'BOTH')).order_by('name').values_list('pk', 'name'))


def _cover(ctx):
    """الرصيد ÷ متوسط البيع اليومي (a negative balance covers 0 days); nothing sold: none."""
    return Case(When(c_sold_qty__gt=0, then=_dec(Greatest(F('c_stock_qty'), ZERO) * _number(ctx['days'])
                                                 / F('c_sold_qty'))), default=NONE, output_field=DEC)


def _suggested(ctx):
    """(أيام التغطية المطلوبة × متوسط البيع اليومي) − الرصيد, never below 0."""
    return Greatest(_dec(_number(ctx['cover']) * F('c_sold_qty') / _number(ctx['days']) - F('c_stock_qty')), ZERO,
                    output_field=DEC)


class ProductCover(Composite):
    key = 'product_cover'
    title = 'الصنف: بيع ومخزون وتغطية'
    row_label = 'الصنف'
    description = 'لكل صنف: اتباع كام، فاضل كام، يكفي كام يوم، وتطلب كام'
    permissions = ('core.view_sales_reports', 'core.view_inventory_reports')
    search_fields = ('name', 'barcode')
    default_sort, default_direction = 'cover_days', 'asc'
    notes = ('الكميات بالوحدة الأساسية، والرصيد من غير مخازن التوالف.',
             'المورد الأساسي من كارت الصنف، ولو فاضي فآخر مورد اشترينا منه (نفس قاعدة اقتراح أوامر الشراء).')
    columns = (
        Column('name', 'الصنف', 'text', field='name'),
        Column('category', 'القسم', 'text', field='category__name'),
        Column('supplier', 'المورد الأساسي', 'text', field='_supplier_name'),
        Column('sold_qty', 'الكمية المباعة', 'qty', (Figure('sales_lines', 'product', 'qty', detail='invoice'),),
               total=False),
        Column('sold_value', 'قيمة المبيعات', 'money',
               (Figure('sales_lines', 'product', 'net_sales', detail='invoice'),)),
        Column('stock_qty', 'الرصيد دلوقتي', 'qty', (Figure('stock_balance', 'product', 'qty', {'warehouse_kind': [
            'NORMAL']}, now=True, detail='warehouse'),), total=False),
        Column('stock_value', 'قيمة الرصيد بالتكلفة', 'money', (Figure('stock_balance', 'product', 'value', {
            'warehouse_kind': ['NORMAL']}, now=True, detail='warehouse'),)),
        Column('daily', 'متوسط البيع اليومي', 'qty', needs=('sold_qty',), total=False,
               expr=lambda ctx: _dec(F('c_sold_qty') / _number(ctx['days']))),
        Column('cover_days', 'يكفي كام يوم', 'number', needs=('sold_qty', 'stock_qty'), expr=_cover, total=False),
        Column('suggested', 'كمية مقترحة للطلب', 'qty', needs=('sold_qty', 'stock_qty'), expr=_suggested, total=False),
        Column('state', 'الحالة', 'text', needs=('sold_qty',), sortable=False,
               text=lambda row, ctx: STALE if row.c_sold_qty <= 0 else ''),
    )
    filters = (
        Filter('warehouse', 'المخزن', options=_warehouses),
        Filter('category', 'القسم', options=_categories),
        Filter('supplier', 'المورد الأساسي', options=_suppliers),
        Filter('cover', 'أيام التغطية المطلوبة', 'number', default='30'),
        Filter('below', 'يكفي أقل من (يوم)', 'number', needs=('cover_days',)),
        Filter('stale', 'راكد بس', 'flag', needs=('sold_qty',)),
        Filter('zero', 'اعرض اللي مالهاش بيع ولا رصيد', 'flag'),
    )

    def rows(self, ctx):
        from apps.tenant.inventory.models import Category, Product
        qs = Product.objects.exclude(product_type='SERVICE')
        if ctx['category']:
            category = Category.objects.filter(pk=ctx['category']).first()
            qs = qs.filter(category__in=category.get_descendants(include_self=True)) if category else qs.none()
        return qs

    def prepare(self, qs, ctx):
        from apps.tenant.invoicing.purchase_orders import primary_supplier_field
        qs = qs.annotate(_supplier_name=primary_supplier_field('name'))
        if ctx['supplier']:
            qs = qs.annotate(_supplier=primary_supplier_field()).filter(_supplier=ctx['supplier'])
        return qs

    def restrict(self, qs, ctx, keys):
        if not ctx['zero']:
            qs = qs.filter(~Q(c_sold_qty=0) | ~Q(c_sold_value=0) | ~Q(c_stock_qty=0))
        if ctx['below']:
            qs = qs.filter(c_cover_days__lt=ctx['below'])
        if ctx['stale']:
            qs = qs.filter(c_sold_qty__lte=0)
        return qs


# ------------------------------------------------------------------------------------------------------- the partner
def _sectors(request):
    from apps.tenant.pricing.models import CustomerSector
    return list(CustomerSector.objects.order_by('name').values_list('pk', 'name'))


def _reps(request):
    from apps.tenant.core.access import filter_by_branch
    from apps.tenant.core.usernames import display_username
    from apps.tenant.invoicing.models import SalesRep
    qs = filter_by_branch(SalesRep.objects.all(), request, 'employee__branch')
    return [(pk, display_username(name)) for pk, name in
            qs.order_by('employee__user__username').values_list('pk', 'employee__user__username')]


def _rep_name(row, ctx):
    from apps.tenant.core.usernames import display_username
    return display_username(row.c_rep) if row.c_rep else ''


def _statement(row, ctx):
    """His statement (the whole company's: not behind one branch's figure)."""
    if ctx['branch_ids'] is not None or not ctx['user'].has_perm('partners.view_partner'):
        return ''
    return reverse('partners:partner_ledger', args=[row.pk])


def _debt_link(side, measure):
    """The open invoices' own report of the figure — today, the partner, the branch."""
    def link(row, ctx):
        filters = {'side': [side], 'partner': [str(row.pk)]}
        if ctx['branch']:
            filters['branch'] = [str(ctx['branch'])]
        return Selection('open_invoices', d1='invoice', measures=[measure], period='today', filters=filters,
                         attrs={'invoice': ['date', 'due', 'days_overdue']})
    return link


def _late(row, ctx):
    return f'{(ctx["today"] - row.c_oldest).days:,} يوم' if row.c_oldest else ''


def _over_limit(row, ctx):
    return ctx['branch_ids'] is None and row.credit_limit > 0 and row.customer_ledger > row.credit_limit


class PartnerPicture(Composite):
    """One row per partner of a side (SALE: the customers / PURCHASE: the suppliers)."""
    side = ''
    types = ()
    search_fields = ('name', 'phone', 'mobile')
    default_sort = 'balance'
    activity = ()                         # the columns that make a partner of the other type one of this side

    def rows(self, ctx):
        from apps.tenant.partners.models import Partner
        return Partner.objects.all()

    def prepare(self, qs, ctx):
        from apps.tenant.accounting.allocation_services import debt_annotations
        from apps.tenant.partners.balances import with_net_balance
        qs = with_net_balance(qs, as_of=ctx['today'], branch_ids=ctx['branch_ids'])
        return qs.annotate(**debt_annotations(self.side, ctx['today'], ctx['branch_ids']))

    def restrict(self, qs, ctx, keys):
        active = Q()
        for k in self.activity:
            if k in keys:
                active |= ~Q(**{f'c_{k}': 0})
        qs = qs.filter(Q(partner_type__in=self.types) | active)
        if not ctx['zero']:
            qs = qs.filter(active | ~Q(c_balance=0))
        if ctx['late']:
            qs = qs.filter(c_overdue__gt=0)
        return qs


def debt_columns(side, sign):
    """The figures of today: the ledger's balance, and the allocation service's debts — the due schedule's."""
    return (
        Column('balance', 'الرصيد', branch_label='رصيد فرعك', link=_statement,
               expr=lambda ctx: _dec(F('net_ledger') * _number(sign))),
        Column('overdue', 'المستحق', expr=lambda ctx: F('debt_overdue'), link=_debt_link(side, 'overdue')),
        Column('not_due', 'غير المستحق', expr=lambda ctx: _dec(F('debt_open') - F('debt_overdue')),
               link=_debt_link(side, 'not_due')),
        Column('on_account', 'تحت الحساب (−)', expr=lambda ctx: _dec(F('debt_on_account') * _number(-1)),
               link=_debt_link(side, 'on_account')),
        Column('oldest', 'أقدم فاتورة متأخرة', 'days', expr=lambda ctx: F('debt_oldest'), text=_late, total=False),
    )


class CustomerPicture(PartnerPicture):
    key = 'customer_picture'
    title = 'العميل: صورة كاملة'
    row_label = 'العميل'
    description = 'لكل عميل: مبيعاته وتحصيلاته في الفترة، ورصيده والمستحق عليه وحده الائتماني دلوقتي'
    permissions = (PERMISSION_OF['SALE'],)
    side, types = 'SALE', ('CUSTOMER', 'BOTH')
    activity = ('net_sales', 'returns', 'collected', 'overdue', 'not_due', 'on_account')
    notes = ('المستحق وغير المستحق وتحت الحساب بنفس أرقام «جدول الاستحقاقات».',
             'المتبقي من الحد بيتحسب على رصيد العميل في كل الفروع، فمش بيظهر جوه فرع واحد.')
    branch_note = 'الرصيد الكامل للعميل في كشف الحساب'
    columns = (
        Column('name', 'العميل', 'text', field='name'),
        Column('net_sales', 'المبيعات الصافية', 'money',
               (Figure('sales_lines', 'customer', 'net_sales', detail='invoice'),)),
        Column('returns', 'المرتجعات', 'money',
               (Figure('sales_lines', 'customer', 'returns_value', detail='invoice'),)),
        Column('collected', 'التحصيلات (سندات + شيكات)', 'money', (
            Figure('vouchers', 'partner', 'amount', {'voucher_type': ['RECEIPT']}),
            Figure('cheques', 'partner', 'amount', {'direction': ['RECEIVABLE'], 'status': LIVE_RECEIVED},
                   date_field='received_date'))),
        *debt_columns('SALE', 1),
        Column('limit', 'الحد الائتماني', total=False, expr=lambda ctx: Case(
            When(credit_limit__gt=0, then=_dec(F('credit_limit'))), default=NONE, output_field=DEC)),
        # what the sale screen calls «المتاح» (office_sale.customer_panel): on the customer's whole balance,
        # the one check_credit_limit judges by
        Column('limit_left', 'المتبقي من الحد', total=False, expr=lambda ctx: NONE if ctx['branch_ids'] is not None
               else Case(When(credit_limit__gt=0, then=Greatest(_dec(F('credit_limit') - F('customer_ledger')), ZERO,
                                                                output_field=DEC)),
                         default=NONE, output_field=DEC)),
        Column('terms', 'شروط السداد', 'text', text=lambda row, ctx: _terms(row), sortable=False),
        Column('sector', 'القطاع', 'text', field='sector__name'),
        Column('rep', 'المندوب المسئول', 'text', field='sales_rep__employee__user__username', text=_rep_name),
        Column('state', 'الحالة', 'text', sortable=False, text=lambda row, ctx: ' — '.join(
            x for x in ('🚫 موقوف' if row.is_suspended else '', 'عدّى الحد' if _over_limit(row, ctx) else '') if x)),
    )
    filters = (
        Filter('sector', 'القطاع', options=_sectors),
        Filter('rep', 'المندوب', options=_reps),
        Filter('late', 'متأخر بس', 'flag'),
        Filter('over', 'عدّى الحد', 'flag', company_only=True),
        Filter('zero', 'اعرض اللي مالهمش حركة ولا رصيد', 'flag'),
    )

    def rows(self, ctx):
        qs = super().rows(ctx)
        if ctx['sector']:
            qs = qs.filter(sector=ctx['sector'])
        if ctx['rep']:
            qs = qs.filter(sales_rep=ctx['rep'])
        return qs

    def prepare(self, qs, ctx):
        from apps.tenant.partners.balances import with_customer_balance
        qs = super().prepare(qs, ctx)
        return qs if ctx['branch_ids'] is not None else with_customer_balance(qs)      # the limit: company-wide only

    def restrict(self, qs, ctx, keys):
        qs = super().restrict(qs, ctx, keys)
        if ctx['over']:
            qs = qs.filter(credit_limit__gt=0, customer_ledger__gt=F('credit_limit'))
        return qs


class SupplierPicture(PartnerPicture):
    key = 'supplier_picture'
    title = 'المورد: صورة كاملة'
    row_label = 'المورد'
    description = 'لكل مورد: مشترياتنا ومدفوعاتنا في الفترة، ورصيده والمستحق له دلوقتي'
    permissions = (PERMISSION_OF['PURCHASE'],)
    side, types = 'PURCHASE', ('SUPPLIER', 'BOTH')
    activity = ('net_purchases', 'returns', 'paid', 'overdue', 'not_due', 'on_account')
    notes = ('المستحق وغير المستحق وتحت الحساب بنفس أرقام «جدول الاستحقاقات».',)
    branch_note = 'الرصيد الكامل للمورد في كشف الحساب'
    columns = (
        Column('name', 'المورد', 'text', field='name'),
        Column('net_purchases', 'المشتريات الصافية', 'money',
               (Figure('purchase_lines', 'supplier', 'net_purchases', detail='invoice'),)),
        Column('returns', 'المرتجعات', 'money',
               (Figure('purchase_lines', 'supplier', 'returns_value', detail='invoice'),)),
        Column('paid', 'المدفوع (سندات + شيكات)', 'money', (
            Figure('vouchers', 'partner', 'amount', {'voucher_type': ['PAYMENT']}),
            Figure('cheques', 'partner', 'amount', {'direction': ['PAYABLE'], 'status': LIVE_ISSUED},
                   date_field='received_date'))),
        *debt_columns('PURCHASE', -1),
        Column('terms', 'شروط السداد', 'text', text=lambda row, ctx: _terms(row), sortable=False),
        Column('state', 'الحالة', 'text', sortable=False,
               text=lambda row, ctx: '🚫 موقوف' if row.is_suspended else ''),
    )
    filters = (
        Filter('late', 'متأخر بس', 'flag'),
        Filter('zero', 'اعرض اللي مالهمش حركة ولا رصيد', 'flag'),
    )


for composite in (ProductCover(), CustomerPicture(), SupplierPicture()):
    register_composite(composite)
