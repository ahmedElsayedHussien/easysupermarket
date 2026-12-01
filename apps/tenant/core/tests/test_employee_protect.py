"""An employee with history is never deleted by deleting its user, nor its history by deleting the
employee: Employee.user and the HR records on an employee are PROTECT, not CASCADE."""
import datetime
from decimal import Decimal as D

from django.db.models import ProtectedError
from django.test import TestCase

from apps.tenant.core.models import Employee
from apps.tenant.core.tests.factories import make_user


class EmployeeProtectTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.emp = Employee.objects.get(user=self.user)

    def test_deleting_the_user_of_an_employee_is_refused(self):
        with self.assertRaises(ProtectedError):
            self.user.delete()
        self.assertTrue(Employee.objects.filter(pk=self.emp.pk).exists())

    def test_deleting_an_employee_with_any_hr_record_is_refused_and_the_record_stays(self):
        from apps.tenant.hr.models import (Attendance, EmployeeAsset, EmployeeDocument, LeaveAllocation,
                                           LeaveRequest, LeaveType, LoanRequest)
        lt = LeaveType.objects.create(name='اعتيادي', days_per_year=D('21'))
        today = datetime.date(2026, 12, 1)
        makers = [
            lambda: Attendance.objects.create(employee=self.emp, date=today),
            lambda: LeaveAllocation.objects.create(employee=self.emp, leave_type=lt, year=2026, days=D('5')),
            lambda: LeaveRequest.objects.create(employee=self.emp, leave_type=lt, start_date=today, end_date=today),
            lambda: EmployeeDocument.objects.create(employee=self.emp, title='بطاقة'),
            lambda: EmployeeAsset.objects.create(employee=self.emp, item='لابتوب'),
            lambda: LoanRequest.objects.create(employee=self.emp, amount=D('100')),
        ]
        for make in makers:
            record = make()
            with self.subTest(type(record).__name__):
                with self.assertRaises(ProtectedError):
                    self.emp.delete()
                self.assertTrue(type(record).objects.filter(pk=record.pk).exists())
            record.delete()
        self.emp.delete()                                   # nothing left on it: deleted normally
        self.assertFalse(Employee.objects.filter(pk=self.emp.pk).exists())
        self.user.delete()                                  # and the user is free again
