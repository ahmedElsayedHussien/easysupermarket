"""أسباب الحركات — الشاشات بتعرض اختيار السبب فعلًا: كل شاشة فيها اختيار باسم الخانة اللي الخدمة مستنياها، بالأسباب
النشطة بس من النوع الصح (من غير الموقوفة، ولا أسباب الأنواع التانية، ولا «تلقائي من النظام»). وفورم الشاشة زي ما
بيتبعت من المتصفح — من غير الدالة المساعدة (default_reasons_off) — بيتسجل بالسبب، ومن غير الخانة بيترفض."""
import json
import re
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from apps.public.tenants.test_runner import default_reasons_off
from apps.tenant.core import reasons
from apps.tenant.core.models import ReasonCode
from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              system_settings)
from apps.tenant.invoicing import van_services as van
from apps.tenant.invoicing.models import Invoice, POSSession, SalesRep

KINDS = (reasons.RETURN, reasons.CANCEL, reasons.STOCK_ADJ, reasons.DISCOUNT)
OPTION = re.compile(r'<option value="(\d+)"[^>]*>([^<]*)</option>')


def select_after(html, marker):
    """The (id, name) options of the <select> that starts at ``marker`` (the field the screen sends)."""
    start = html.index(marker)
    end = html.index('</select>', start)
    return [(int(v), name.strip()) for v, name in OPTION.findall(html[start:end])]


def json_list(html, element_id):
    """[(id, name)] of a json_script list the page's script builds its choice from."""
    m = re.search(r'<script id="%s" type="application/json">(.*?)</script>' % element_id, html, re.S)
    return [(r['id'], r['name']) for r in json.loads(m.group(1))]


class ReasonScreensTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        reasons.ensure_defaults()
        cls.mine = {}
        for kind in KINDS:            # one active and one stopped reason of every kind, each named apart
            cls.mine[kind] = ReasonCode.objects.create(kind=kind, name=f'نشط {kind}')
            ReasonCode.objects.create(kind=kind, name=f'موقوف {kind}', is_active=False)
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.w.product, 100, 4)], payment_type='CREDIT')
        system_settings(rep_allow_cancel_invoice=True)
        from apps.tenant.core.tests.factories import make_user
        cls.rep_user = make_user('screen_rep', role='SALES_REP', branch=cls.w.branch)
        cls.rep = SalesRep.objects.create(employee=cls.rep_user.employee_profile, source_warehouse=cls.w.warehouse)
        van.ensure_rep_setup(cls.rep, create_van=True, create_treasury=True)
        cls.rep.refresh_from_db()
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.w.product, 20, 4)], payment_type='CREDIT',
                     warehouse=cls.rep.van_warehouse)

    def setUp(self):
        login(self.client, self.w.admin)

    def assertOnly(self, options, kind):
        """Exactly the active, non-system reasons of ``kind`` — none stopped, none of another kind."""
        names = {name for _, name in options}
        self.assertEqual(names, {r.name for r in reasons.choices(kind)}, kind)
        self.assertIn(f'نشط {kind}', names)
        self.assertNotIn(f'موقوف {kind}', names)
        for other in KINDS:
            if other != kind:
                self.assertNotIn(f'نشط {other}', names, f'{kind} shows a reason of {other}')
        self.assertNotIn('تلقائي من النظام', names)
        self.assertTrue(all(ReasonCode.objects.get(pk=pk).kind == kind for pk, _ in options))

    # --- the screens -----------------------------------------------------------------------------------------------
    def test_the_invoice_page_return_and_cancel(self):
        sale = make_invoice(self.w, lines=[(self.w.product, 2, 10)], payment_type='CREDIT')
        html = self.client.get(reverse('invoicing:invoice_detail', args=[sale.pk])).content.decode()
        self.assertOnly(select_after(html, 'id="return_reason_id"'), reasons.RETURN)
        self.assertOnly(select_after(html, 'id="cancel_reason_id"'), reasons.CANCEL)
        # what the page's script sends: the field the services read
        self.assertIn("reason_id: reasonBox ? reasonBox.value : null", html)
        self.assertIn("body: JSON.stringify({reason_id: reason})", html)

    def test_the_return_without_invoice(self):
        html = self.client.get(reverse('invoicing:sales_return_no_invoice')).content.decode()
        self.assertOnly(select_after(html, 'name="reason_id"'), reasons.RETURN)

    def test_the_rep_return_and_his_discount(self):
        login(self.client, self.rep_user)
        html = self.client.get(reverse('invoicing:rep_app_sell') + '?mode=return').content.decode()
        self.assertOnly(select_after(html, 'id="returnReason"'), reasons.RETURN)
        self.assertIn("reason_id: mode === 'return' ? $('returnReason').value : null", html)
        listed = re.search(r'var DISC_REASONS = \[(.*?)\];', html).group(1)
        self.assertOnly([(int(i), n) for i, n in re.findall(r"\{id: (\d+), name: '([^']*)'\}", listed)],
                        reasons.DISCOUNT)
        self.assertIn("reason_id: mode === 'sale' ? (l.reason_id || null) : null", html)

    def test_the_rep_cancel(self):
        sale = van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': '1'}],
                            partner=self.w.customer, payment='CREDIT')
        login(self.client, self.rep_user)
        html = self.client.get(reverse('invoicing:rep_app_invoice', args=[sale.pk])).content.decode()
        self.assertOnly(select_after(html, 'name="reason_id"'), reasons.CANCEL)
        assertInventoryMatchesLedger(self)

    def test_the_stock_adjustment_line(self):
        html = self.client.get(reverse('inventory:adjustment_create')).content.decode()
        self.assertGreaterEqual(html.count('name="reason_id[]"'), 2)            # the first row and the new-row one
        self.assertOnly(select_after(html, 'name="reason_id[]"'), reasons.STOCK_ADJ)

    def test_the_pos_discount_window(self):
        POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.admin)
        html = self.client.get(reverse('invoicing:pos')).content.decode()
        self.assertOnly(json_list(html, 'pos-disc-reasons'), reasons.DISCOUNT)
        self.assertIn('POS.discountReasonAbove = 10', html)
        from django.contrib.staticfiles import finders
        script = open(finders.find('js/pos.js'), encoding='utf-8').read()
        self.assertIn('discount_reason_id: item.discount_reason_id || null', script)
        self.assertIn('await this.ensureDiscountReasons()', script)

    def test_the_office_discount_line(self):
        html = self.client.get(reverse('invoicing:office_sale_create')).content.decode()
        self.assertOnly(json_list(html, 'os-disc-reasons'), reasons.DISCOUNT)
        self.assertIn('discount_reason_id: l.discount_reason_id || null', html)

    def test_the_quotation_conversion_confirmation(self):
        from apps.tenant.invoicing.models import Quotation, QuotationLine
        q = Quotation.objects.create(partner=self.w.customer, branch=self.w.branch, warehouse=self.w.warehouse,
                                     created_by=self.w.admin)
        QuotationLine.objects.create(quotation=q, product=self.w.product, quantity=D('2'), unit_price=D('10'),
                                     discount_pct=D('15'))
        html = self.client.get(reverse('invoicing:quotation_convert', args=[q.pk])).content.decode()
        self.assertOnly(select_after(html, 'name="discount_reason_id"'), reasons.DISCOUNT)

    # --- the form as the browser sends it (no default reasons) --------------------------------------------------
    def test_the_adjustment_form_as_the_browser_sends_it(self):
        from apps.tenant.inventory.models import StockAdjustment
        form = {'warehouse': self.w.warehouse.pk, 'reason': 'كسر', 'date': '', 'adjustment_type': 'OUT',
                'product_id[]': [self.w.product.pk], 'uom_id[]': [''], 'quantity[]': ['1'], 'unit_cost[]': ['']}
        with default_reasons_off():
            self.client.post(reverse('inventory:adjustment_create'), form)
            self.assertFalse(StockAdjustment.objects.exists())                  # no reason chosen: refused
            self.client.post(reverse('inventory:adjustment_create'),
                             {**form, 'reason_id[]': [self.mine[reasons.STOCK_ADJ].pk]})
        adj = StockAdjustment.objects.get()
        self.assertEqual(adj.lines.get().reason_code, self.mine[reasons.STOCK_ADJ])

    def test_the_return_without_invoice_form_as_the_browser_sends_it(self):
        form = {'partner_id': self.w.customer.id, 'warehouse_id': self.w.warehouse.id, 'payment_type': 'CREDIT',
                'product_ids[]': [self.w.product.id], 'quantities[]': ['1'],
                'prices[]': [str(self.w.product.sale_price)], 'uom_ids[]': ['']}
        with default_reasons_off():
            self.client.post(reverse('invoicing:sales_return_no_invoice'), form)
            self.assertFalse(Invoice.objects.filter(invoice_type=Invoice.RETURN_SALE).exists())
            self.client.post(reverse('invoicing:sales_return_no_invoice'),
                             {**form, 'reason_id': self.mine[reasons.RETURN].pk})
        ret = Invoice.objects.get(invoice_type=Invoice.RETURN_SALE)
        self.assertEqual((ret.status, ret.return_reason), (Invoice.POSTED, self.mine[reasons.RETURN]))
        page = self.client.get(reverse('invoicing:invoice_detail', args=[ret.pk]))
        self.assertContains(page, f'نشط {reasons.RETURN}')                     # the reason on the return
        assertInventoryMatchesLedger(self)
