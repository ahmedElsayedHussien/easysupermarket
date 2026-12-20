"""An admin closes any cashier's open shift of the branch he is on, from a button — never by typing its number."""
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import (add_perms, build_world, login, make_branch, make_treasury, make_user)
from apps.tenant.invoicing.models import POSSession
from apps.tenant.invoicing.tests.test_shift_drawer import put_cash


class AdminClosesShiftTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        put_cash(cls.w.treasury, D('1000'))
        cls.branch_b = make_branch('فرع ب', code='CLS-B')
        box = make_treasury(cls.branch_b, 'خزنة ب')
        put_cash(box, D('500'))
        cashier_b = make_user('close_b', role='CASHIER', branch=cls.branch_b, perms=('invoicing.add_invoice',))
        cls.mine = POSSession.objects.create(branch=cls.w.branch, treasury=cls.w.treasury, user=cls.w.cashier,
                                             opening_balance=D('1000'))
        cls.other = POSSession.objects.create(branch=cls.branch_b, treasury=box, user=cashier_b,
                                              opening_balance=D('500'))
        cls.close = reverse('invoicing:pos_close_shift')

    def link(self, session):
        return f'{self.close}?session_id={session.pk}'

    def admin_on(self, branch):
        login(self.client, self.w.admin)
        self.client.get(f"/?branch={branch.pk if branch else 'all'}")

    def status(self, session):
        return POSSession.objects.get(pk=session.pk).status

    def test_the_button_is_on_the_three_screens_for_the_shifts_of_the_branch(self):
        self.admin_on(self.w.branch)
        for url in (reverse('invoicing:pos_open_shift'), reverse('core:report_shifts'),
                    reverse('core:report_shift_detail', args=[self.mine.pk])):
            r = self.client.get(url)
            self.assertContains(r, self.link(self.mine), msg_prefix=url)
            self.assertNotContains(r, self.link(self.other), msg_prefix=url)
        r = self.client.get(self.close)                             # no shift of his own: the list, not a dead end
        self.assertRedirects(r, reverse('invoicing:pos_open_shift'))

    def test_closing_it(self):
        self.admin_on(self.w.branch)
        self.assertContains(self.client.get(self.link(self.mine)), 'دي وردية')
        self.client.post(self.close, {'session_id': self.mine.pk, 'actual_balance': '1000'})
        self.mine.refresh_from_db()
        self.assertEqual((self.mine.status, self.mine.difference), (POSSession.CLOSED, D('0')))
        r = self.client.get(reverse('core:report_shift_detail', args=[self.mine.pk]))
        self.assertNotContains(r, self.link(self.mine))

    def test_a_shift_of_another_branch_is_refused_till_he_is_on_it(self):
        self.admin_on(self.w.branch)
        data = {'session_id': self.other.pk, 'actual_balance': '500'}
        self.assertContains(self.client.get(self.link(self.other), follow=True), 'اختار الفرع ده')
        self.client.post(self.close, data)
        self.assertEqual(self.status(self.other), POSSession.OPEN)
        self.admin_on(self.branch_b)
        self.client.post(self.close, data)
        self.assertEqual(self.status(self.other), POSSession.CLOSED)

    def test_a_cashier_closes_his_own_only(self):
        colleague = make_user('colleague', role='CASHIER', branch=self.w.branch, perms=('invoicing.add_invoice',))
        add_perms(colleague, 'invoicing.view_invoice', 'core.view_sales_reports')
        login(self.client, colleague)
        for url in (reverse('invoicing:pos_open_shift'), reverse('core:report_shifts')):
            self.assertNotContains(self.client.get(url), self.link(self.mine))
        self.client.post(self.close, {'session_id': self.mine.pk, 'actual_balance': '1000'})
        self.assertEqual(self.status(self.mine), POSSession.OPEN)

    def test_the_shift_screens_carry_the_company_name_and_logo(self):
        from apps.tenant.core.models import SystemSetting
        SystemSetting.objects.filter(pk=1).update(store_name='شركة الاختبار', company_logo='logos/shift-test.png')
        self.admin_on(self.w.branch)
        r = self.client.get(reverse('core:report_shifts'), {'date_from': '2026-01-01', 'date_to': '2026-01-31'})
        self.assertContains(r, 'من 2026-01-01 إلى 2026-01-31')
        login(self.client, self.w.cashier)
        for r in (r, self.client.get(reverse('invoicing:shift_report'))):
            self.assertContains(r, 'class="company-header"')
            self.assertContains(r, 'شركة الاختبار')
            self.assertContains(r, 'logos/shift-test.png')
