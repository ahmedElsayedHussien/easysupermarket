"""After closing his shift the cashier lands on a page he may open (his own shift's summary)."""
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import add_perms, build_world, login
from apps.tenant.invoicing.models import POSSession
from apps.tenant.invoicing.tests.test_shift_drawer import put_cash


class CloseShiftRedirectTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        put_cash(cls.w.treasury, D('1000'))

    def close_shift(self):
        login(self.client, self.w.cashier)
        self.client.post(reverse('invoicing:pos_open_shift'), {'treasury_id': self.w.treasury.pk})
        s = POSSession.objects.get(user=self.w.cashier, status='OPEN')
        r = self.client.post(reverse('invoicing:pos_close_shift'), {'session_id': s.pk, 'actual_balance': '1000'},
                             follow=True)
        s.refresh_from_db()
        self.assertEqual(s.status, POSSession.CLOSED)
        return s, r

    def test_cashier_without_sales_reports_sees_his_shift_summary(self):
        self.assertFalse(self.w.cashier.has_perm('core.view_sales_reports'))
        s, r = self.close_shift()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.redirect_chain[-1][0], reverse('invoicing:shift_report'))
        self.assertEqual(r.context['session_obj'], s)
        self.assertContains(r, 'افتح وردية جديدة')

    def test_with_sales_reports_the_shift_report_opens(self):
        add_perms(self.w.cashier, 'core.view_sales_reports')
        s, r = self.close_shift()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.redirect_chain[-1][0], reverse('core:report_shift_detail', args=[s.pk]))
