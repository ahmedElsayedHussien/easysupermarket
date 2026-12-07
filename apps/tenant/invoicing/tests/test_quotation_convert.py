"""مراجعة المبيعات 4: «تحويل» عرض السعر بيمشي من مسار فاتورة المكتب (حد الائتمان، العميل النقدي، عرض ساري ومؤكد)،
وفورم عرض السعر من غير مخازن العربيات."""
import datetime
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.core.tests.factories import assertInventoryMatchesLedger, build_world, login, make_user
from apps.tenant.invoicing.models import Invoice, Quotation, QuotationLine


class ConvertTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.user = make_user(role='ACCOUNTANT', branch=cls.w.branch,
                             perms=('invoicing.add_office_sale', 'invoicing.change_quotation',
                                    'invoicing.view_quotation', 'invoicing.view_invoice'))

    def setUp(self):
        from apps.tenant.core.tests.factories import make_invoice
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 50, 4)], payment_type='CREDIT')
        login(self.client, self.user)

    def quotation(self, partner=None, status=Quotation.POSTED, valid_until=None, tax=None):
        q = Quotation.objects.create(partner=partner or self.w.customer, branch=self.w.branch,
                                     warehouse=self.w.warehouse, status=status, valid_until=valid_until)
        QuotationLine.objects.create(quotation=q, product=self.w.product, quantity=D('3'), unit_price=D('10'),
                                     tax_rate=self.w.product.tax_rate if tax is None else tax)
        q.recalculate_totals()
        return q

    def convert(self, q):
        return self.client.post(reverse('invoicing:quotation_convert', args=[q.pk]), follow=True)

    def sales(self):
        return Invoice.objects.filter(invoice_type=Invoice.SALE, status=Invoice.POSTED)

    def test_a_sound_quotation_posts_and_is_converted(self):
        q = self.quotation(valid_until=timezone.localdate() + datetime.timedelta(days=5))
        self.convert(q)
        inv = self.sales().get()
        q.refresh_from_db()
        self.assertEqual((q.status, q.converted_invoice_id), (Quotation.CONVERTED, inv.pk))
        # priced by the office sale's rules: the quoted 10 a unit, the product's VAT (14%) on top
        self.assertEqual((inv.source, inv.payment_type, inv.total_amount), (Invoice.SOURCE_OFFICE, Invoice.CREDIT,
                                                                          D('34.20')))
        assertInventoryMatchesLedger(self)

    def test_over_the_credit_limit_is_refused(self):
        type(self.w.customer).objects.filter(pk=self.w.customer.pk).update(credit_limit=D('10'))
        r = self.convert(self.quotation())
        self.assertContains(r, 'حد الائتمان')
        self.assertContains(r, 'تفتحه كفاتورة بيع من المكتب وتغيّر طريقة السداد')
        self.assertFalse(self.sales().exists())

    def test_the_walk_in_customer_is_refused(self):
        from apps.tenant.partners.models import Partner
        r = self.convert(self.quotation(partner=Partner.cash_customer()))
        self.assertContains(r, 'لعميل مسجّل')
        self.assertFalse(self.sales().exists())

    def test_an_expired_or_unconfirmed_quotation_is_refused(self):
        r = self.convert(self.quotation(valid_until=timezone.localdate() - datetime.timedelta(days=1)))
        self.assertContains(r, 'انتهى')
        r = self.convert(self.quotation(status=Quotation.DRAFT))
        self.assertContains(r, 'مش متأكد')
        self.assertFalse(self.sales().exists())


    def test_a_quotation_at_another_vat_is_refused_with_both_totals(self):
        r = self.convert(self.quotation(tax=D('0')))
        self.assertContains(r, 'العرض اتعمل بضريبة 0% والصنف')
        self.assertContains(r, 'عليه 14% — الإجمالي هيبقى 34.20 بدل 30.00')
        self.assertFalse(self.sales().exists())


class QuotationLineTaxTests(TestCase):
    """The quotation line's VAT is the product's; another rate needs the office sale's price permission; an old
    quotation keeps its rate."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def form(self, user, tax, instance=None):
        from apps.tenant.invoicing.forms import QuotationLineForm
        data = {'product': self.w.product.pk, 'quantity': '1', 'unit_price': '10', 'tax_rate': tax}
        return QuotationLineForm(data=data, user=user, instance=instance)

    def test_empty_takes_the_products_and_another_needs_the_permission(self):
        clerk = make_user(role='CASHIER', branch=self.w.branch)
        f = self.form(clerk, '')
        self.assertTrue(f.is_valid(), f.errors)
        self.assertEqual(f.cleaned_data['tax_rate'], self.w.product.tax_rate)
        f = self.form(clerk, '0')
        self.assertFalse(f.is_valid())
        self.assertIn('صلاحية', f.errors['tax_rate'][0])
        boss = make_user(role='CASHIER', branch=self.w.branch, perms=('invoicing.change_office_sale_price',))
        boss = type(boss).objects.get(pk=boss.pk)
        self.assertTrue(self.form(boss, '0').is_valid())

    def test_an_old_line_keeps_its_rate(self):
        q = Quotation.objects.create(partner=self.w.customer, branch=self.w.branch, warehouse=self.w.warehouse)
        old = QuotationLine.objects.create(quotation=q, product=self.w.product, quantity=D('1'), unit_price=D('10'),
                                           tax_rate=D('0'))
        clerk = make_user(role='CASHIER', branch=self.w.branch)
        self.assertTrue(self.form(clerk, '0', instance=old).is_valid())


class QuotationFormVanTests(TestCase):

    def test_a_van_is_not_offered_nor_accepted(self):
        from apps.tenant.inventory.models import Warehouse
        from apps.tenant.invoicing.forms import QuotationForm
        from apps.tenant.invoicing.models import SalesRep
        w = build_world()
        van = Warehouse.objects.create(name='عربية', branch=w.branch)
        SalesRep.objects.create(employee=make_user(role='SALES_REP', branch=w.branch).employee_profile,
                                van_warehouse=van)
        form = QuotationForm(data={'partner': w.customer.pk, 'branch': w.branch.pk, 'warehouse': van.pk,
                                   'date': timezone.localdate().isoformat()})
        self.assertNotIn(van, list(form.fields['warehouse'].queryset))
        self.assertFalse(form.is_valid())
        self.assertIn('warehouse', form.errors)


class ApplyVatSettingTests(TestCase):
    """«تطبيق الضريبة الافتراضي» off or on: the quotation line and the office invoice take the same rate (one
    function, office_line_tax_rate), so the quotation converts either way."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.user = make_user(role='ACCOUNTANT', branch=cls.w.branch,
                             perms=('invoicing.add_office_sale', 'invoicing.change_quotation',
                                    'invoicing.view_quotation', 'invoicing.view_invoice'))

    def setUp(self):
        from apps.tenant.core.tests.factories import make_invoice
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 50, 4)], payment_type='CREDIT')

    def run_with(self, apply_vat):
        from apps.tenant.core.tests.factories import system_settings
        from apps.tenant.invoicing.forms import QuotationLineForm
        from apps.tenant.invoicing.office_sale import convert_quotation, office_line_tax_rate
        system_settings(apply_vat_by_default=apply_vat)
        q = Quotation.objects.create(partner=self.w.customer, branch=self.w.branch, warehouse=self.w.warehouse,
                                     status=Quotation.POSTED)
        f = QuotationLineForm(data={'product': self.w.product.pk, 'quantity': '3', 'unit_price': '10',
                                    'tax_rate': ''}, user=self.user)
        self.assertTrue(f.is_valid(), f.errors)
        line = f.save(commit=False)
        line.quotation = q
        line.save()
        q.recalculate_totals()
        self.assertEqual(line.tax_rate, office_line_tax_rate(self.w.product))
        inv = convert_quotation(q, self.user)
        self.assertEqual(inv.lines.get().tax_rate, line.tax_rate)               # the same rate both sides
        self.assertEqual(inv.total_amount, Quotation.objects.get(pk=q.pk).total_amount)
        return line.tax_rate

    def test_off_and_on_both_sides_agree(self):
        self.assertEqual(self.run_with(False), D('14'))
        self.assertEqual(self.run_with(True), D('14'))
