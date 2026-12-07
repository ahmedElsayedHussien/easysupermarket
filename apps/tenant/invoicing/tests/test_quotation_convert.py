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
        QuotationLine.objects.create(quotation=q, product=self.w.product, quantity=D('3'), unit_price=D('10'))
        from apps.tenant.invoicing.line_taxes import apply_quotation_taxes
        apply_quotation_taxes(q)                         # the engine's taxes, as the quotation screen writes them
        if tax is not None:                              # quoted at another rate than the engine's now
            from apps.tenant.accounting.models import TaxType
            TaxType.objects.filter(code='VAT').update(rate=tax)
        q.refresh_from_db()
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
        r = self.convert(self.quotation(tax=D('10')))                 # quoted at 14%, the VAT is 10% now
        self.assertContains(r, 'العرض اتعمل بضريبة 14% والصنف')
        self.assertContains(r, 'عليه 10% — الإجمالي هيبقى 33.00 بدل 34.20')
        self.assertFalse(self.sales().exists())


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
