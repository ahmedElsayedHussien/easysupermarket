"""After a sale at the point of sale: one screen, not two. With the automatic printing on, the receipt prints itself and
a message says the invoice's number and the change; the summary screen is for no automatic printing or a blocked print
window, and it carries the company's name and logo, not the program's."""
import json
import shutil
import subprocess
from pathlib import Path
from unittest import skipUnless

from django.conf import settings
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.tenant.core.models import SystemSetting
from apps.tenant.core.tests.factories import build_world, login
from apps.tenant.invoicing.models import POSSession

# pos.js itself (no page: the DOM and the server are stubbed), one sale through _completeSale
RUN_POS = r"""
const c = JSON.parse(process.argv[1]), out = {opened: 0, toasts: []};
const el = () => ({style: {}, dataset: {}, classList: {add() {}, remove() {}}, innerHTML: '', value: '',
                   options: [], selectedIndex: -1});
const els = {receiptModal: el(), receiptContent: el(), posCompanyBrand: {innerHTML: '<b>BRAND</b>'}};
global.window = {open: () => { out.opened++; return c.blocked ? null : {focus() {}}; }, addEventListener() {}};
global.localStorage = global.sessionStorage = {getItem: () => null, setItem() {}, removeItem() {}};
global.document = {readyState: 'loading', getElementById: id => els[id] || null, querySelector: () => null, querySelectorAll: () => [],
                   addEventListener() {}, cookie: '', createElement: el, body: {appendChild() {}}};
global.fetch = async () => ({ok: true, json: async () => ({success: true, invoice_id: 7, invoice_number: 'S-7',
                                                          total_amount: '85', paid_cash: c.paid, items: []})});
(0, eval)(require('fs').readFileSync(c.file, 'utf8'));
const P = window.POS;
P.autoPrintReceipt = c.auto;
P.cart = [{id: 1, name: 'x', price: 85, quantity: 1, uoms: []}];
P.calculateTotals = () => ({total: 85, subtotal: 85, tax: 0, wht: 0, discount: 0});
P.checkLargeAmountCustomer = () => true;
P.ensureDiscountReasons = async () => true;
for (const f of ['closeTab', 'checkConsecutiveCustomerWarning', 'updateGridStockDisplay', 'refreshShiftStats']) P[f] = () => {};
P.showNotification = (msg, type, ms) => out.toasts.push([msg, type, ms]);
P._completeSale(c.type, c.received).then(() => {
    out.summary = els.receiptModal.style.display === 'flex';
    out.html = els.receiptContent.innerHTML;
    out.last = P.lastInvoiceId;
    console.log(JSON.stringify(out));
});
"""


@skipUnless(shutil.which('node'), 'node is not installed')
class AfterSaleTests(SimpleTestCase):
    def sale(self, auto=True, blocked=False, type='CASH', received=100, paid='85'):
        case = {'file': str(Path(settings.BASE_DIR) / 'static/js/pos.js'), 'auto': auto, 'blocked': blocked,
                'type': type, 'received': received, 'paid': paid}
        r = subprocess.run(['node', '-e', RUN_POS, json.dumps(case)], capture_output=True, encoding='utf-8', timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_automatic_printing_shows_the_print_window_only_and_the_change_in_the_message(self):
        out = self.sale()
        self.assertEqual((out['opened'], out['summary'], out['last']), (1, False, 7))
        msg, kind, ms = out['toasts'][-1]
        self.assertIn('S-7', msg)
        self.assertIn('الباقي للعميل 15.00', msg)
        self.assertEqual((kind, ms), ('success', 10000))

    def test_a_credit_sale_has_no_change_in_the_message(self):
        out = self.sale(type='CREDIT', received=None, paid='0')
        self.assertEqual((out['opened'], out['summary']), (1, False))
        self.assertNotIn('الباقي', out['toasts'][-1][0])

    def test_a_blocked_print_window_shows_the_summary(self):
        out = self.sale(blocked=True)
        self.assertTrue(out['summary'])
        self.assertIn('warning', [t[1] for t in out['toasts']])

    def test_without_automatic_printing_the_summary_carries_the_company_not_the_program(self):
        out = self.sale(auto=False)
        self.assertEqual((out['opened'], out['summary']), (0, True))
        self.assertIn('<b>BRAND</b>', out['html'])
        self.assertIn('15.00', out['html'])
        self.assertNotIn('مسار', out['html'])


class CompanyBrandTests(TestCase):
    def test_the_screen_gives_the_summary_the_company_name_and_logo(self):
        w = build_world()
        SystemSetting.objects.filter(pk=1).update(store_name='شركة <الاختبار>', company_logo='logos/pos-test.png')
        POSSession.objects.create(branch=w.branch, treasury=w.treasury, user=w.cashier, opening_balance=0)
        login(self.client, w.cashier)
        r = self.client.get(reverse('invoicing:pos'))
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        brand = html[html.index('id="posCompanyBrand"'):].split('</template>')[0]
        self.assertIn('شركة &lt;الاختبار&gt;', brand)
        self.assertIn('logos/pos-test.png', brand)
