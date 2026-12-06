"""مراجعة العملاء والموردين: كشف الحساب لتاريخ قديم، قفل الرصيد الافتتاحي، تضييق نوع الشريك، وإيقاف شريك عليه رصيد."""
import datetime
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse

from apps.tenant.accounting.models import JournalItem
from apps.tenant.core.tests.factories import add_perms, build_world, login, make_invoice, make_partner, make_user
from apps.tenant.partners.balances import _accounts
from apps.tenant.partners.models import Partner, adjust_partner_opening_balance
from apps.tenant.partners.services import get_partner_full_statement
from apps.tenant.services.journal_service import reverse_journal_entry

Y = datetime.date.today().year - 1


def ledger(partner, as_of=None):
    qs = JournalItem.objects.filter(account_id__in=[a for a in _accounts(partner) if a], entry__status='POSTED')
    if as_of:
        qs = qs.filter(entry__date__lte=as_of)
    agg = qs.aggregate(d=Sum('debit'), c=Sum('credit'))
    return (agg['d'] or D('0')) - (agg['c'] or D('0'))


class StatementTests(TestCase):
    """1) a document cancelled after the statement's end stays on it; the balance is always the ledger's."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        make_invoice(cls.w, invoice_type='PURCHASE', lines=[(cls.w.product, 100, 4)], payment_type='CREDIT',
                     date=datetime.date(Y, 1, 1))

    def sale(self, day, amount=1000):
        inv = make_invoice(self.w, lines=[(self.w.product, 1, amount)], payment_type='CREDIT', date=day)
        return inv

    def statement(self, start, end):
        return get_partner_full_statement(self.w.customer, start, end)

    def test_november_invoice_cancelled_in_december(self):
        inv = self.sale(datetime.date(Y, 11, 10), 10000)
        reverse_journal_entry(inv.journal_entry, reason='إلغاء', date=datetime.date(Y, 12, 5))
        nov = self.statement(datetime.date(Y, 11, 1), datetime.date(Y, 11, 30))
        self.assertIn(inv.invoice_number, [t.get('reference') for t in nov['transactions']])
        self.assertEqual(nov['final_balance'], ledger(self.w.customer, datetime.date(Y, 11, 30)))
        dec = self.statement(datetime.date(Y, 12, 1), datetime.date(Y, 12, 31))
        self.assertEqual(dec['opening_balance'], ledger(self.w.customer, datetime.date(Y, 11, 30)))
        self.assertTrue(any(t['doc_type'].startswith('إلغاء') and inv.invoice_number in t['doc_type']
                            for t in dec['transactions']))
        self.assertEqual(dec['final_balance'], ledger(self.w.customer, datetime.date(Y, 12, 31)))

    def test_cancelled_in_the_same_month_is_not_shown(self):
        inv = self.sale(datetime.date(Y, 10, 5))
        reverse_journal_entry(inv.journal_entry, reason='إلغاء', date=datetime.date(Y, 10, 20))
        octo = self.statement(datetime.date(Y, 10, 1), datetime.date(Y, 10, 31))
        self.assertNotIn(inv.invoice_number, [t.get('reference') for t in octo['transactions']])
        self.assertFalse(any(t['doc_type'].startswith('إلغاء') for t in octo['transactions']))
        self.assertEqual(octo['final_balance'], ledger(self.w.customer, datetime.date(Y, 10, 31)))

    def test_the_balance_is_always_the_ledger_s(self):
        a = self.sale(datetime.date(Y, 3, 3), 500)
        b = self.sale(datetime.date(Y, 4, 4), 700)
        reverse_journal_entry(a.journal_entry, reason='x', date=datetime.date(Y, 4, 10))
        reverse_journal_entry(b.journal_entry, reason='x', date=datetime.date(Y, 6, 1))
        for start, end in ((None, None), (None, datetime.date(Y, 3, 31)), (datetime.date(Y, 4, 1), datetime.date(Y, 4, 30)),
                           (datetime.date(Y, 5, 1), datetime.date(Y, 6, 30)), (datetime.date(Y, 3, 15), datetime.date(Y, 5, 15))):
            s = self.statement(start, end)
            self.assertEqual(s['final_balance'], ledger(self.w.customer, end), (start, end))


class OpeningBalanceTests(TestCase):
    """2) locked on the card after creation; «تعديل الرصيد الافتتاحي» with the permission and a reason."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.manager = make_user(role='MANAGER', branch=cls.w.branch,
                                perms=('partners.change_partner', 'partners.change_opening_balance'))

    def test_the_card_refuses_the_adjustment_reverses_and_rebooks(self):
        p = make_partner('عميل بافتتاحي', 'CUSTOMER', opening_balance=D('500'), opening_balance_type='DEBIT',
                         opening_balance_date=datetime.date(Y, 1, 1))
        self.assertEqual(ledger(p), D('500'))
        p.opening_balance = D('900')
        with self.assertRaisesMessage(ValidationError, 'مقفول بعد الإنشاء'):
            p.save()
        clerk = make_user(role='ACCOUNTANT', branch=self.w.branch, perms=('partners.change_partner',))
        with self.assertRaisesMessage(ValidationError, 'صلاحية'):
            adjust_partner_opening_balance(Partner.objects.get(pk=p.pk), '900', 'DEBIT', None, clerk, 'سبب كافي')
        with self.assertRaisesMessage(ValidationError, 'اكتب سبب'):
            adjust_partner_opening_balance(Partner.objects.get(pk=p.pk), '900', 'DEBIT', None, self.manager, '')
        adjust_partner_opening_balance(Partner.objects.get(pk=p.pk), '900', 'DEBIT', None, self.manager, 'تصحيح')
        self.assertEqual(ledger(p), D('900'))
        from apps.tenant.core.models import AuditLog
        self.assertTrue(AuditLog.objects.filter(object_id=str(p.pk), changes__has_key='الرصيد الافتتاحي').exists())

    def test_the_edit_screen_no_longer_touches_it(self):
        p = make_partner('عميل كارت', 'CUSTOMER', opening_balance=D('300'), opening_balance_type='DEBIT')
        login(self.client, self.manager)
        self.client.post(reverse('partners:partner_edit', args=[p.pk]), {
            'name': 'عميل كارت معدل', 'partner_type': 'CUSTOMER', 'opening_balance': '0'})
        p = Partner.objects.get(pk=p.pk)
        self.assertEqual((p.name, p.opening_balance), ('عميل كارت معدل', D('300')))
        self.assertEqual(ledger(p), D('300'))


class TypeAndDeactivationTests(TestCase):
    """3) widening always, narrowing only while the dropped side has no movement, a valid type; 4) stopping a
    partner with a balance needs an explicit confirmation."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_narrowing_a_customer_with_movement_is_refused_widening_is_fine(self):
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 10, 4)], payment_type='CREDIT')
        make_invoice(self.w, lines=[(self.w.product, 1, 50)], payment_type='CREDIT')
        p = Partner.objects.get(pk=self.w.customer.pk)
        p.partner_type = Partner.SUPPLIER
        with self.assertRaisesMessage(ValidationError, 'حسابه عليه حركات'):
            p.save()
        p = Partner.objects.get(pk=self.w.customer.pk)
        p.partner_type = Partner.BOTH
        p.save()
        p = Partner.objects.get(pk=p.pk)
        p.partner_type = Partner.CUSTOMER                                   # the supplier side never moved
        p.save()
        self.assertEqual(Partner.objects.get(pk=p.pk).partner_type, Partner.CUSTOMER)

    def test_an_invalid_type_is_refused(self):
        p = Partner.objects.get(pk=self.w.customer.pk)
        p.partner_type = 'HACKER'
        with self.assertRaisesMessage(ValidationError, 'نوع الشريك غير صالح'):
            p.save()

    def test_stopping_a_partner_with_a_balance(self):
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 10, 4)], payment_type='CREDIT')
        make_invoice(self.w, lines=[(self.w.product, 1, 50)], payment_type='CREDIT')
        p = Partner.objects.get(pk=self.w.customer.pk)
        p.is_active = False
        with self.assertRaisesMessage(ValidationError, 'أوقفه رغم الرصيد'):
            p.save()
        user = make_user(role='MANAGER', branch=self.w.branch, perms=('partners.change_partner',))
        login(self.client, user)
        data = {'name': p.name, 'partner_type': 'CUSTOMER', 'is_active_shown': '1'}
        self.client.post(reverse('partners:partner_edit', args=[p.pk]), data)
        self.assertTrue(Partner.objects.get(pk=p.pk).is_active)                    # refused without the box
        self.client.post(reverse('partners:partner_edit', args=[p.pk]), {**data, 'confirm_deactivate': '1'})
        self.assertFalse(Partner.objects.get(pk=p.pk).is_active)
        from apps.tenant.core.models import AuditLog
        self.assertTrue(AuditLog.objects.filter(object_id=str(p.pk), changes__has_key='إيقاف رغم الرصيد').exists())
        quiet = make_partner('عميل من غير رصيد', 'CUSTOMER')
        quiet.is_active = False
        quiet.save()                                                               # nothing on him: fine
