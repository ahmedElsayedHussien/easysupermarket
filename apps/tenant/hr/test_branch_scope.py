"""A branch employee sees only his branch's employees on every HR screen (core.access.filter_by_user_branch);
an admin sees every branch."""
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.core.tests.factories import add_perms, build_world, login, make_branch, make_user
from apps.tenant.hr.models import Payroll

HR_PERMS = ('hr.change_attendance', 'hr.view_attendance', 'hr.view_leaverequest', 'hr.view_payroll',
            'hr.view_employeeprofile', 'hr.view_employeeloan')
SCREENS = ('hr:attendance_manage', 'hr:attendance_report', 'hr:attendance_import', 'hr:leave_list',
           'hr:payroll_list', 'hr:employee_list', 'hr:loan_list')


class HrBranchScopeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.other = make_branch('فرع بعيد')
        cls.mine = make_user(role='CASHIER', branch=cls.w.branch, first_name='موظفهنا', last_name='أ')
        cls.theirs = make_user(role='CASHIER', branch=cls.other, first_name='موظفهناك', last_name='ب')
        cls.manager = make_user(role='MANAGER', branch=cls.w.branch, first_name='مدير', last_name='الفرع')
        add_perms(cls.manager, *HR_PERMS)
        today = timezone.localdate()
        for u in (cls.mine, cls.theirs):
            Payroll.objects.create(employee=u.employee_profile, month=today.month, year=today.year,
                                   base_pay=D('1000'), net_salary=D('1000'))

    def test_a_branch_employee_sees_only_his_branch(self):
        login(self.client, self.manager)
        for name in SCREENS:
            r = self.client.get(reverse(name))
            self.assertEqual(r.status_code, 200, name)
            self.assertNotContains(r, 'موظفهناك', msg_prefix=name)
        for name in ('hr:attendance_manage', 'hr:payroll_list', 'hr:employee_list'):
            self.assertContains(self.client.get(reverse(name)), 'موظفهنا', msg_prefix=name)

    def test_the_admin_sees_every_branch(self):
        login(self.client, self.w.admin)
        for name in ('hr:attendance_manage', 'hr:payroll_list', 'hr:employee_list'):
            r = self.client.get(reverse(name))
            self.assertContains(r, 'موظفهنا', msg_prefix=name)
            self.assertContains(r, 'موظفهناك', msg_prefix=name)

    def test_a_branchless_employee_sees_nobody(self):
        from apps.tenant.core.access import filter_by_user_branch
        from apps.tenant.core.models import Employee
        loose = make_user(role='MANAGER', branch=None)
        self.assertFalse(filter_by_user_branch(Employee.objects.all(), loose).exists())
        self.assertEqual(filter_by_user_branch(Employee.objects.all(), self.manager).count(),
                         Employee.objects.filter(branch=self.w.branch).count())
