"""البونص والعروض — phase 2: the bonus line, its checks at posting, its entry, returns waiting, sources, reports."""
import datetime
import json
import uuid
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_partner, make_user)
from apps.tenant.invoicing.bonus import make_bonus_line
from apps.tenant.invoicing.models import Invoice
from apps.tenant.pricing import promotions as promos
from apps.tenant.pricing.models import Promotion
from apps.tenant.services.invoice_service import cancel_invoice, confirm_invoice


def balance(code, date_from=None, date_to=None):
    from django.db.models import Sum
    from apps.tenant.accounting.models import JournalItem
    qs = JournalItem.objects.filter(account__code=code, entry__status='POSTED')
    if date_from:
        qs = qs.filter(entry__date__gte=date_from, entry__date__lte=date_to)
    agg = qs.aggregate(d=Sum('debit'), c=Sum('credit'))
    return (agg['d'] or D('0')) - (agg['c'] or D('0'))


class BonusBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        from apps.tenant.inventory.models import Product
        cls.w = build_world()
        Product.objects.filter(pk=cls.w.product.pk).update(sale_price=D('100'), tax_rate=D('14'))
        cls.w.product.refresh_from_db()
        make_invoice(cls.w, invoice_type='PURCHASE', lines=[(cls.w.product, 500, 4)], payment_type='CREDIT')
        cls.promo = promos.save_promotion(Promotion(
            name='10 + 1', buy_product=cls.w.product, buy_qty=D('10'), free_product=cls.w.product, free_qty=D('1'),
            for_rep_app=True, for_office=True, date_from=datetime.date(2026, 1, 1)), [])

    def draft(self, qty=10, source=Invoice.SOURCE_OFFICE, bonus=None, promotion='default', **kw):
        inv = make_invoice(self.w, lines=[(self.w.product, qty, 100, 14)], confirm=False, source=source, **kw)
        if bonus:
            make_bonus_line(inv, self.promo if promotion == 'default' else promotion, bonus)
        inv.recalculate_totals()
        return Invoice.objects.get(pk=inv.pk)

    def post(self, inv):
        confirm_invoice(inv.id)
        return Invoice.objects.get(pk=inv.pk)


class BonusPostingTests(BonusBase):

    def test_an_earned_bonus_posts_free_and_its_cost_goes_to_the_promotions_account(self):
        inv = self.post(self.draft(10, bonus=1))
        bonus = inv.lines.get(is_bonus=True)
        self.assertEqual((bonus.unit_price, bonus.discount_pct, bonus.subtotal, bonus.tax_amount),
                         (D('100'), D('100'), D('0'), D('0')))
        self.assertEqual((bonus.bonus_buy_qty, bonus.bonus_free_qty, bonus.promotion_id), (D('10'), D('1'), self.promo.pk))
        self.assertEqual((inv.subtotal, inv.tax_amount, inv.total_amount), (D('1000'), D('140'), D('1140')))
        self.assertEqual(bonus.cogs_amount, D('4'))
        self.assertEqual((balance('5260'), balance('5100'), balance('4100')), (D('4'), D('40'), D('-1000')))
        assertInventoryMatchesLedger(self)

    def test_more_than_earned_is_refused_less_is_fine(self):
        with self.assertRaisesMessage(ValidationError, 'البونص أكتر من المستحق'):
            self.post(self.draft(19, bonus=2))
        inv = self.post(self.draft(20, bonus=1))                         # earned 2, gives 1
        self.assertEqual(inv.status, Invoice.POSTED)
        assertInventoryMatchesLedger(self)

    def test_a_bonus_line_without_its_promotion_is_refused(self):
        inv = self.draft(10, bonus=1)
        inv.lines.filter(is_bonus=True).update(promotion=None)
        with self.assertRaisesMessage(ValidationError, 'من غير عرض'):
            self.post(inv)

    def test_never_on_the_pos_a_shortage_invoice_or_an_unknown_source(self):
        for source in (Invoice.SOURCE_POS, Invoice.SOURCE_REP_SHORTAGE, Invoice.SOURCE_UNKNOWN):
            with self.subTest(source), self.assertRaisesMessage(ValidationError, 'البونص لتطبيق المندوب وفاتورة المكتب بس'):
                self.post(self.draft(10, source=source, bonus=1))
        assertInventoryMatchesLedger(self)

    def test_the_invoice_date_and_branch_decide(self):
        from apps.tenant.core.tests.factories import make_branch
        old = self.draft(10, bonus=1, date=datetime.date(2025, 12, 31))   # before the promotion
        with self.assertRaisesMessage(ValidationError, 'البونص أكتر من المستحق'):
            self.post(old)
        b2 = make_branch('فرع بونص 2')
        self.promo.branches.set([b2])
        with self.assertRaisesMessage(ValidationError, 'البونص أكتر من المستحق'):
            self.post(self.draft(10, bonus=1))                           # the world's branch: not in it

    def test_an_unmapped_promotions_account_refuses_with_a_clear_message(self):
        from apps.tenant.accounting.account_mapping import clear_cache
        from apps.tenant.accounting.models import Account, AccountMapping
        self.addCleanup(clear_cache)
        AccountMapping.objects.filter(code='5260').delete()
        Account.objects.filter(code='5260').update(name='مصاريف دعاية')
        clear_cache()
        with self.assertRaisesMessage(ValidationError, 'اربطه من شاشة ربط الحسابات'):
            self.post(self.draft(10, bonus=1))

    def test_cancelling_brings_the_expense_back(self):
        inv = self.post(self.draft(10, bonus=1))
        cancel_invoice(inv.id, user=self.w.admin)
        self.assertEqual((balance('5260'), balance('5100')), (D('0'), D('0')))
        assertInventoryMatchesLedger(self)

    def test_the_promotion_is_now_used_delete_refused_and_rule_locked(self):
        self.post(self.draft(10, bonus=1))
        self.assertTrue(promos.promotion_used(self.promo))
        fresh = Promotion.objects.get(pk=self.promo.pk)
        fresh.buy_qty = D('5')
        with self.assertRaisesMessage(ValidationError, 'اعمل عرض جديد بالشرط الجديد'):
            promos.save_promotion(fresh, [])


class BonusPriceTests(BonusBase):

    def test_the_paid_lines_price_else_the_customers_price_never_the_pos_margin(self):
        from apps.tenant.core.models import SystemSetting
        from apps.tenant.core.tests.factories import make_product
        from apps.tenant.invoicing.bonus import bonus_price
        s = SystemSetting.get_settings()
        s.pos_price_margin_percent = D('10')
        s.save()
        inv = make_invoice(self.w, lines=[(self.w.product, 10, 95)], confirm=False, source=Invoice.SOURCE_OFFICE)
        self.assertEqual(bonus_price(inv, self.w.product), D('95'))          # the paid line's price
        gift = make_product(self.w.category, 'هدية السعر', sale_price=D('30'))
        self.assertEqual(bonus_price(inv, gift), D('30'))                    # the sale price, no margin


class BonusReturnsWaitTests(BonusBase):

    def test_a_return_of_the_bonus_or_from_an_invoice_with_a_bonus_is_refused(self):
        inv = self.post(self.draft(10, bonus=1))
        login(self.client, self.w.admin)
        url = reverse('invoicing:process_invoice_return', args=[inv.id])
        for line in (inv.lines.get(is_bonus=True), inv.lines.get(is_bonus=False)):
            r = self.client.post(url, data=json.dumps({'items': [{'line_id': line.id, 'quantity': 1}],
                                                       'payment_type': 'CASH'}), content_type='application/json')
            with self.subTest(bonus=line.is_bonus):
                self.assertNotEqual(r.json().get('status'), 'success')
                self.assertIn('بونص', r.json().get('message', ''))
        self.assertFalse(Invoice.objects.filter(invoice_type=Invoice.RETURN_SALE).exists())
        assertInventoryMatchesLedger(self)


class BonusDoesNotCountTests(BonusBase):

    def test_commission_target_and_credit_limit_ignore_the_bonus(self):
        from apps.tenant.invoicing.models import SalesRep
        from apps.tenant.invoicing.rep_services import month_performance, rep_credit_exposure
        user = make_user('bonus_rep', role='SALES_REP', branch=self.w.branch)
        rep = SalesRep.objects.create(employee=user.employee_profile, source_warehouse=self.w.warehouse,
                                      commission_rate=D('2'), monthly_target=D('1000'), credit_limit=D('5000'))
        inv = self.draft(10, bonus=1, sales_rep=rep, payment_type='CREDIT', partner=make_partner('عميل بونص'))
        Invoice.objects.filter(pk=inv.pk).update(paid_cash=0, paid_credit=inv.total_amount)
        inv = self.post(inv)
        perf = month_performance([rep], inv.date.year, inv.date.month)[rep.pk]
        self.assertEqual((perf['net'], perf['commission']), (D('1000'), D('20')))
        self.assertEqual(rep_credit_exposure([rep])[rep.pk]['used'], D('1140'))
        assertInventoryMatchesLedger(self)

    def test_cost_of_sales_in_the_income_statement_equals_the_ledger(self):
        self.post(self.draft(10, bonus=1))
        self.post(self.draft(25, bonus=2))
        today = datetime.date.today()
        login(self.client, self.w.admin)
        r = self.client.get(reverse('core:report_income_statement'),
                            {'date_from': (today - datetime.timedelta(days=1)).isoformat(),
                             'date_to': (today + datetime.timedelta(days=1)).isoformat()})
        self.assertEqual(D(str(r.context['net_cogs'])), balance('5100'))     # bonus cost not in it
        self.assertEqual(balance('5260'), D('12'))                            # 3 bonus units × 4
        assertInventoryMatchesLedger(self)


class InvoiceSourceTests(BonusBase):
    """Every creation path sets the source."""

    def test_rep_sale_and_return_rep_shortage_quotation_and_returns(self):
        from apps.tenant.invoicing import van_services as van
        from apps.tenant.invoicing.models import Quotation, QuotationLine, SalesRep
        from apps.tenant.invoicing.rep_shortage import create_shortage_invoice  # noqa: F401  (exists)
        user = make_user('source_rep', role='SALES_REP', branch=self.w.branch, perms=('invoicing.use_rep_app',))
        rep = SalesRep.objects.create(employee=user.employee_profile, source_warehouse=self.w.warehouse)
        van.ensure_rep_setup(rep, create_van=True, create_treasury=True)
        rep.refresh_from_db()
        order = van.create_loading_request(rep, [{'product_id': self.w.product.id, 'qty': 20}], user)
        van.approve_loading(order, {l.id: l.requested_qty for l in order.lines.all()}, self.w.admin)
        van.issue_loading(order, self.w.admin)
        customer = make_partner('عميل المصادر')
        sale = van.rep_sale(rep, user, [{'product_id': self.w.product.id, 'qty': 3}], partner=customer)
        ret = van.rep_return(rep, user, [{'product_id': self.w.product.id, 'qty': 1}], customer)
        self.assertEqual((sale.source, ret.source), (Invoice.SOURCE_REP_APP, Invoice.SOURCE_REP_APP))
        q = Quotation.objects.create(partner=customer, branch=self.w.branch, warehouse=self.w.warehouse)
        QuotationLine.objects.create(quotation=q, product=self.w.product, quantity=D('2'), unit_price=D('100'))
        q.status = Quotation.CONFIRMED if hasattr(Quotation, 'CONFIRMED') else q.status
        q.save()
        converted = q.convert_to_invoice(user=self.w.admin)
        self.assertEqual(converted.source, Invoice.SOURCE_OFFICE)
        assertInventoryMatchesLedger(self)

    def test_pos_and_its_return_and_the_return_without_invoice(self):
        from apps.tenant.invoicing.models import POSSession
        POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.admin)
        login(self.client, self.w.admin)
        r = self.client.post(reverse('invoicing:complete_sale'), content_type='application/json', data=json.dumps({
            'idempotency_key': str(uuid.uuid4()), 'cart': [{'product_id': self.w.product.id, 'quantity': 2}],
            'payment_type': 'CASH', 'warehouse_id': self.w.warehouse.id, 'branch_id': self.w.branch.id,
            'treasury_id': self.w.treasury.id, 'invoice_type': 'SALE', 'discount_percentage': 0}))
        pos = Invoice.objects.get(pk=r.json()['invoice_id'])
        self.assertEqual(pos.source, Invoice.SOURCE_POS)
        line = pos.lines.get()
        self.client.post(reverse('invoicing:process_invoice_return', args=[pos.id]), content_type='application/json',
                         data=json.dumps({'items': [{'line_id': line.id, 'quantity': 1}], 'payment_type': 'CASH'}))
        self.assertEqual(Invoice.objects.get(parent_invoice=pos).source, Invoice.SOURCE_POS)   # its invoice's
        assertInventoryMatchesLedger(self)

    def test_the_rep_shortage_invoice_never_gets_a_bonus(self):
        from apps.tenant.partners.models import rep_shortage_partner
        inv = self.draft(10, bonus=1, partner=rep_shortage_partner(), source=Invoice.SOURCE_REP_SHORTAGE)
        with self.assertRaisesMessage(ValidationError, 'فواتير العجز'):
            self.post(inv)
        self.assertEqual(promos.compute_bonus(inv.lines.all(), inv.branch_id, None, inv.date), [])

    def test_the_migration_fills_old_invoices(self):
        import importlib
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        from apps.tenant.invoicing.models import POSSession, SalesRep
        from apps.tenant.partners.models import rep_shortage_partner
        user = make_user('mig_rep', role='SALES_REP', branch=self.w.branch)
        rep = SalesRep.objects.create(employee=user.employee_profile, source_warehouse=self.w.warehouse,
                                      van_warehouse=self.w.warehouse)
        session = POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.admin)
        pos = make_invoice(self.w, lines=[(self.w.product, 1, 100)], pos_session=session)
        shortage = make_invoice(self.w, lines=[(self.w.product, 1, 100)], partner=rep_shortage_partner(),
                                sales_rep=rep)
        van = make_invoice(self.w, lines=[(self.w.product, 1, 100)], sales_rep=rep)
        office = make_invoice(self.w, lines=[(self.w.product, 1, 100)])
        ret = make_invoice(self.w, invoice_type='RETURN_SALE', lines=[(self.w.product, 1, 100)], parent_invoice=van)
        Invoice.objects.all().update(source=Invoice.SOURCE_UNKNOWN)
        historical = MigrationExecutor(connection).loader.project_state(
            ('invoicing', '0055_invoice_source_bonus_lines')).apps
        importlib.import_module('apps.tenant.invoicing.migrations.0055_invoice_source_bonus_lines') \
            .fill_sources(historical, None)
        got = dict(Invoice.objects.filter(pk__in=[pos.pk, shortage.pk, van.pk, office.pk, ret.pk])
                   .values_list('pk', 'source'))
        self.assertEqual(got, {pos.pk: 'POS', shortage.pk: 'REP_SHORTAGE', van.pk: 'REP_APP', office.pk: 'OFFICE',
                               ret.pk: 'REP_APP'})
        assertInventoryMatchesLedger(self)


from apps.tenant.einvoicing.tests import ETATestBase                                     # noqa: E402


class BonusEInvoiceTests(ETATestBase):
    def test_the_bonus_line_goes_with_its_price_100_percent_discount_and_zero_tax(self):
        promo = promos.save_promotion(Promotion(
            name='عرض الضرائب', buy_product=self.w.product, buy_qty=D('2'), free_product=self.w.product,
            free_qty=D('1'), for_office=True, for_rep_app=False, date_from=datetime.date(2026, 1, 1)), [])
        inv = make_invoice(self.w, lines=[(self.w.product, 2, 10, 14)], confirm=False, source=Invoice.SOURCE_OFFICE)
        make_bonus_line(inv, promo, 1)
        inv.recalculate_totals()
        Invoice.objects.filter(pk=inv.pk).update(paid_cash=Invoice.objects.get(pk=inv.pk).total_amount)
        confirm_invoice(inv.id)
        from apps.tenant.einvoicing.services import build_invoice_json
        doc = build_invoice_json(inv.id)
        self.check_identities(doc)
        bonus = doc['invoiceLines'][1]
        self.assertEqual((bonus['unitValue']['amountEGP'], bonus['discount']['rate'], bonus['netTotal'],
                          bonus['taxableItems'][0]['amount']), (10, 100, 0, 0))


class SourceGuardAndReturnsWithoutInvoiceTests(BonusBase):

    def test_the_guard_catches_an_application_path_that_forgets_the_source(self):
        from pathlib import Path
        from django.conf import settings
        fake = Path(settings.BASE_DIR) / 'apps' / 'tenant' / 'invoicing' / 'a_new_path.py'
        code = compile('def make(w):\n    from apps.tenant.invoicing.models import Invoice\n'
                       '    return Invoice.objects.create(invoice_type="SALE", partner=w.customer, branch=w.branch,\n'
                       '                                  warehouse=w.warehouse, status="DRAFT")\n', str(fake), 'exec')
        scope = {}
        exec(code, scope)
        with self.assertRaisesMessage(AssertionError, 'apps/tenant/invoicing/a_new_path.py:3'):
            scope['make'](self.w)
        made_by_the_test = Invoice.objects.create(invoice_type='SALE', partner=self.w.customer, branch=self.w.branch,
                                                  warehouse=self.w.warehouse, status='DRAFT',
                                                  date=datetime.date.today())
        self.assertEqual(made_by_the_test.source, Invoice.SOURCE_UNKNOWN)   # a test's own invoice: not checked
        self.assertEqual(make_invoice(self.w, lines=[(self.w.product, 1, 100)]).source, Invoice.SOURCE_OFFICE)

    def test_a_return_without_invoice_at_the_office_is_office(self):
        login(self.client, self.w.admin)
        self.client.post(reverse('invoicing:sales_return_no_invoice'), {
            'partner_id': self.w.customer.pk, 'warehouse_id': self.w.warehouse.pk, 'payment_type': 'CREDIT',
            'product_ids[]': [self.w.product.pk], 'quantities[]': ['1'], 'prices[]': ['100'], 'uom_ids[]': ['']})
        ret = Invoice.objects.get(invoice_type=Invoice.RETURN_SALE)
        self.assertEqual(ret.source, Invoice.SOURCE_OFFICE)
        assertInventoryMatchesLedger(self)

    def test_a_rep_return_without_invoice_is_rep_app(self):
        from apps.tenant.invoicing import van_services as van
        from apps.tenant.invoicing.models import SalesRep
        user = make_user('noinv_rep', role='SALES_REP', branch=self.w.branch, perms=('invoicing.use_rep_app',))
        rep = SalesRep.objects.create(employee=user.employee_profile, source_warehouse=self.w.warehouse)
        van.ensure_rep_setup(rep, create_van=True, create_treasury=True)
        rep.refresh_from_db()
        ret = van.rep_return(rep, user, [{'product_id': self.w.product.id, 'qty': 1}], make_partner('عميل بدون فاتورة'),
                             without_invoice=True)
        self.assertEqual(ret.source, Invoice.SOURCE_REP_APP)
        assertInventoryMatchesLedger(self)
