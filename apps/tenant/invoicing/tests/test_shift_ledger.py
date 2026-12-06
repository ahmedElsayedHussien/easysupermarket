"""مراجعة المبيعات 1: الرصيد المتوقع للوردية من أستاذ خزنتها — مصروف أو قيد يدوي على الدرج داخل في المتوقع،
ويظهر سطر «حركات تانية على الخزنة» بقيوده."""
import importlib
import inspect
from decimal import Decimal as D

from django.test import TestCase, override_settings
from django.urls import reverse

from apps.tenant.accounting.models import Expense, JournalEntry, JournalItem
from apps.tenant.core.tests.factories import account, build_world, login
from apps.tenant.invoicing.models import POSSession
from apps.tenant.invoicing.shift_services import shift_cash_summary
from apps.tenant.invoicing.tests.test_shift_drawer import put_cash


class ShiftLedgerTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        put_cash(cls.w.treasury, D('2000'))

    def open_shift(self):
        c = login(self.client, self.w.cashier)
        c.post(reverse('invoicing:pos_open_shift'), {'treasury_id': self.w.treasury.pk})
        return POSSession.objects.get(user=self.w.cashier, status='OPEN')

    def close(self, s, counted):
        self.client.post(reverse('invoicing:pos_close_shift'), {'session_id': s.pk, 'actual_balance': str(counted)})
        s.refresh_from_db()
        return s

    def test_an_expense_from_the_drawer_lowers_the_expected_cash(self):
        s = self.open_shift()
        exp = Expense.objects.create(branch=self.w.branch, expense_account=account('5310'), amount=D('500'),
                                     payment_account=self.w.treasury.ensure_account(), description='كهربا',
                                     created_by=self.w.cashier)
        exp.confirm_expense()
        summary = shift_cash_summary(s)
        self.assertEqual(summary['expected_balance'], D('1500'))
        self.assertEqual(summary['total_other_movements'], D('-500'))
        self.assertEqual([r['reference'] for r in summary['other_movements']], [exp.journal_entry.reference])
        r = self.client.get(f"{reverse('invoicing:pos_close_shift')}?session_id={s.pk}")
        self.assertContains(r, 'حركات تانية على الخزنة')
        self.assertContains(r, exp.journal_entry.reference)
        s = self.close(s, D('1500'))
        self.assertEqual((s.closing_balance_expected, s.difference, s.variance_entry_id), (D('1500'), D('0'), None))
        login(self.client, self.w.admin)
        r = self.client.get(reverse('core:report_shift_detail', args=[s.pk]))
        self.assertContains(r, exp.journal_entry.reference)

    def test_a_manual_entry_on_the_drawer_counts_too(self):
        s = self.open_shift()
        e = JournalEntry.objects.create(reference='MANUAL-DRAWER', description='سحب شخصي', date=s.start_time.date())
        JournalItem.objects.create(entry=e, account=account('3100'), debit=D('300'), credit=0)
        JournalItem.objects.create(entry=e, account=self.w.treasury.ensure_account(), debit=0, credit=D('300'))
        e.post()
        summary = shift_cash_summary(s)
        self.assertEqual(summary['expected_balance'], D('1700'))
        self.assertEqual([(r['reference'], r['amount']) for r in summary['other_movements']],
                         [('MANUAL-DRAWER', D('-300'))])
        s = self.close(s, D('1700'))
        self.assertEqual(s.difference, D('0'))


# ---- parity: every existing shift test, with the ledger forced to equal the old breakdown -------------------------
PARITY_MODULES = (
    'apps.tenant.invoicing.tests.test_shift_drawer', 'apps.tenant.invoicing.tests.test_closed_shift_correction',
    'apps.tenant.invoicing.tests.test_eservice_shift', 'apps.tenant.invoicing.tests.test_return_refunds',
    'apps.tenant.invoicing.tests.test_pos_damaged_return', 'apps.tenant.invoicing.tests.test_invoice_service_guards',
    'apps.tenant.core.tests.test_shift_report_corrections', 'apps.tenant.rentals.tests', 'apps.tenant.maintenance.tests',
)


def _strict(cls):
    sub = type(f'LedgerParity{cls.__name__}', (cls,), {'__module__': __name__})
    return override_settings(SHIFT_LEDGER_STRICT=True)(sub)


for _name in PARITY_MODULES:
    for _cls_name, _cls in inspect.getmembers(importlib.import_module(_name), inspect.isclass):
        if issubclass(_cls, TestCase) and _cls.__module__ == _name:
            globals()[f'LedgerParity{_cls_name}'] = _strict(_cls)
