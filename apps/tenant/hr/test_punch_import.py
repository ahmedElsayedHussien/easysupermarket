"""Attendance imported from the fingerprint device's punch file (Excel / CSV)."""
import datetime
import io
from decimal import Decimal as D

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.core.tests.factories import build_world, login, make_user
from apps.tenant.hr.attendance_services import save_manual_day
from apps.tenant.hr.models import Attendance, AttendanceImport, Payroll
from apps.tenant.hr.punch_files import guess_mapping, read_table

Y, M = 2026, 11            # November 2026: the 1st is a Sunday, Fridays (6, 13, …) are the weekly off days

CSV = """AC-No.,Name,Date/Time,State
101,Ahmed,02/11/2026 09:30:00,C/In
101,Ahmed,02/11/2026 17:30:00,C/Out
101,Ahmed,03/11/2026 09:00:00,C/In
101,Ahmed,03/11/2026 09:01:00,C/In
101,Ahmed,03/11/2026 17:00:00,C/Out
101,Ahmed,04/11/2026 08:55:00,C/In
202,Samy,02/11/2026 22:15:00,C/In
202,Samy,03/11/2026 07:00:00,C/Out
999,Ghost,02/11/2026 09:00:00,C/In
999,Ghost,02/11/2026 17:00:00,C/Out
"""


def day(d):
    return datetime.date(Y, M, d)


class PunchImportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        joined = timezone.make_aware(datetime.datetime(2020, 1, 1))
        cls.day_worker = make_user(role='CASHIER', branch=cls.w.branch, date_joined=joined).employee_profile
        cls.night_worker = make_user(role='CASHIER', branch=cls.w.branch, date_joined=joined).employee_profile
        for emp, code, start, end in ((cls.day_worker, '101', (9, 0), (17, 0)),
                                      (cls.night_worker, '202', (22, 0), (6, 0))):
            emp.device_code = code
            emp.shift_start_time, emp.shift_end_time = datetime.time(*start), datetime.time(*end)
            emp.base_salary, emp.deduction_per_hour, emp.overtime_per_hour = D('3000'), D('100'), D('50')
            emp.save()

    def setUp(self):
        login(self.client, self.w.admin)

    # -- driving the screen ------------------------------------------------------------------
    def upload(self, content=CSV, name='punches.csv'):
        if isinstance(content, str):
            content = content.encode('utf-8')
        r = self.client.post(reverse('hr:attendance_import'),
                             {'action': 'upload', 'file': SimpleUploadedFile(name, content)})
        self.assertEqual(r.status_code, 200, r.content[:300])
        return r.context

    def post(self, action, ctx, **extra):
        m = ctx['mapping']
        data = {'token': ctx['token'], 'file_name': ctx['file_name'], 'order': 'DMY',
                'date_from': day(1).isoformat(), 'date_to': day(7).isoformat(),
                **{f'col_{k}': '' if m[k] is None else m[k] for k in ('code', 'date', 'time', 'state')}}
        if action:
            data['action'] = action
        data.update(extra)
        return self.client.post(reverse('hr:attendance_import'), data)

    def preview(self, ctx=None, **extra):
        r = self.post('preview', ctx or self.upload(), **extra)
        self.assertEqual(r.status_code, 200)
        return r.context['plan']

    def save(self, ctx=None, **extra):
        self.post('save', ctx or self.upload(), **extra)
        return AttendanceImport.objects.first()

    def att(self, emp, d):
        return Attendance.objects.get(employee=emp, date=day(d))

    # -- the days ----------------------------------------------------------------------------
    def test_punches_become_days_with_delay_and_overtime(self):
        ctx = self.upload()
        self.assertEqual(ctx['mapping']['code'], 0)        # AC-No.
        self.assertEqual(ctx['mapping']['date'], 2)        # Date/Time
        self.assertEqual(ctx['mapping']['state'], 3)
        plan = self.preview(ctx)
        self.assertEqual(plan['counts']['new'], 4)
        self.assertEqual(plan['unmatched'], {'999': 2})
        imp = self.save(ctx)
        self.assertEqual((imp.created_count, imp.updated_count), (4, 0))

        a = self.att(self.day_worker, 2)
        self.assertEqual((a.source, a.status, a.device_import), (Attendance.SOURCE_DEVICE, 'present', imp))
        self.assertEqual((a.delay_hours, a.overtime_hours), (D('0.50'), D('0.50')))
        a = self.att(self.day_worker, 3)                   # 09:00 and 09:01 are one punch
        self.assertEqual(timezone.localtime(a.check_in).time(), datetime.time(9, 0))
        self.assertEqual(timezone.localtime(a.check_out).time(), datetime.time(17, 0))
        self.assertEqual((a.delay_hours, a.overtime_hours), (D('0.00'), D('0.00')))
        a = self.att(self.day_worker, 4)                   # one punch: in, no out
        self.assertIsNone(a.check_out)
        self.assertIn('بصمة واحدة', a.notes)
        a = self.att(self.night_worker, 2)                 # 22:15 → 07:00 next morning: the 2nd's shift
        self.assertEqual(timezone.localtime(a.check_out).date(), day(3))
        self.assertEqual((a.delay_hours, a.overtime_hours), (D('0.25'), D('1.00')))
        self.assertFalse(Attendance.objects.filter(employee=self.night_worker, date=day(3)).exists())

    def test_single_punch_is_flagged_in_the_preview(self):
        plan = self.preview()
        row = next(r for r in plan['rows'] if r['employee'] == self.day_worker and r['date'] == day(4))
        self.assertIn('بصمة واحدة', row['warnings'])

    def test_unlinked_number_listed_not_recorded_and_can_be_linked(self):
        other = make_user(role='CASHIER', branch=self.w.branch).employee_profile
        ctx = self.upload()
        r = self.post(None, ctx, link_code='999', **{'link_to_999': other.id})
        self.assertNotIn('999', r.context['plan']['unmatched'])
        other.refresh_from_db()
        self.assertEqual(other.device_code, '999')

    def test_number_not_linked_never_recorded(self):
        self.save()
        self.assertEqual(Attendance.objects.exclude(employee__in=[self.day_worker, self.night_worker]).count(), 0)

    # -- manual first, locked months --------------------------------------------------------
    def test_manual_day_skipped_unless_overwrite(self):
        save_manual_day(self.day_worker, day(2), 'present', check_in=datetime.time(9, 0),
                        check_out=datetime.time(17, 0), user=self.w.admin)
        plan = self.preview()
        row = next(r for r in plan['rows'] if r['employee'] == self.day_worker and r['date'] == day(2))
        self.assertEqual(row['action'], 'skipped')
        self.save()
        self.assertEqual(self.att(self.day_worker, 2).source, Attendance.SOURCE_MANUAL)
        self.assertEqual(self.att(self.day_worker, 2).delay_hours, D('0.00'))

        imp = self.save(overwrite_manual='1')
        a = self.att(self.day_worker, 2)
        self.assertEqual((a.source, a.delay_hours, a.device_import), (Attendance.SOURCE_DEVICE, D('0.50'), imp))

    def test_month_with_posted_payroll_is_locked(self):
        Payroll.objects.create(employee=self.day_worker, month=M, year=Y, base_pay=D('3000'),
                               net_salary=D('3000'), is_paid=True)
        plan = self.preview()
        self.assertTrue(all(r['action'] == 'locked' for r in plan['rows'] if r['employee'] == self.day_worker))
        self.save()
        self.assertFalse(Attendance.objects.filter(employee=self.day_worker).exists())
        self.assertTrue(Attendance.objects.filter(employee=self.night_worker).exists())

    def test_device_day_imported_again_is_updated(self):
        self.save()
        csv2 = CSV.replace('02/11/2026 09:30:00', '02/11/2026 09:15:00')
        plan = self.preview(self.upload(csv2))
        row = next(r for r in plan['rows'] if r['employee'] == self.day_worker and r['date'] == day(2))
        self.assertEqual(row['action'], 'update')
        self.save(self.upload(csv2))
        self.assertEqual(self.att(self.day_worker, 2).delay_hours, D('0.25'))

    def test_same_file_twice_warns(self):
        self.save()
        r = self.client.post(reverse('hr:attendance_import'),
                             {'action': 'upload', 'file': SimpleUploadedFile('again.csv', CSV.encode())})
        self.assertContains(r, 'اتستورد قبل كده')

    # -- absence ------------------------------------------------------------------------------
    def test_mark_absent_only_on_working_days(self):
        self.save(mark_absent='1')
        absent = set(Attendance.objects.filter(employee=self.day_worker, status='absent').values_list('date', flat=True))
        # 1..7: present 2, 3, 4; Friday the 6th is the weekly off day
        self.assertEqual(absent, {day(1), day(5), day(7)})
        self.assertFalse(Attendance.objects.filter(date=day(6)).exists())

    def test_absent_off_by_default(self):
        self.save()
        self.assertFalse(Attendance.objects.filter(status='absent').exists())

    # -- file formats -------------------------------------------------------------------------
    def _plan_of(self, ctx):
        return sorted((r['employee'].id, r['date'], r['att'].check_in, r['att'].check_out, r['att'].delay_hours,
                       r['att'].overtime_hours) for r in self.preview(ctx)['rows'])

    def test_xlsx_gives_the_same_days(self):
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        for i, line in enumerate(CSV.strip().splitlines()):
            cells = line.split(',')
            if i:
                cells[0] = int(cells[0])
                cells[2] = datetime.datetime.strptime(cells[2], '%d/%m/%Y %H:%M:%S')
            ws.append(cells)
        buf = io.BytesIO()
        wb.save(buf)
        self.assertEqual(self._plan_of(self.upload(buf.getvalue(), 'punches.xlsx')), self._plan_of(self.upload()))

    def test_windows_1256_with_arabic_names(self):
        text = ('الرقم,الاسم,التاريخ,الوقت,الحالة\n'
                '101,أحمد محمود,02/11/2026,09:30,دخول\n'
                '101,أحمد محمود,02/11/2026,17:30,خروج\n')
        headers, rows = read_table('p.csv', text.encode('cp1256'))
        self.assertEqual(headers[1], 'الاسم')
        self.assertEqual(rows[0][1], 'أحمد محمود')
        self.assertEqual(guess_mapping(headers), {'code': 0, 'date': 2, 'time': 3, 'state': 4, 'order': ''})
        ctx = self.upload(text.encode('cp1256'))
        plan = self.preview(ctx)
        row = next(r for r in plan['rows'] if r['employee'] == self.day_worker and r['date'] == day(2))
        self.assertEqual((row['att'].delay_hours, row['att'].overtime_hours), (D('0.50'), D('0.50')))

    def test_mapping_is_remembered(self):
        ctx = self.upload()
        self.post('preview', ctx, col_state='')               # the user drops the type column
        self.assertIsNone(self.upload()['mapping']['state'])

    # -- undo ---------------------------------------------------------------------------------
    def test_undo_deletes_new_days_and_restores_updated(self):
        save_manual_day(self.day_worker, day(2), 'present', check_in=datetime.time(9, 0),
                        check_out=datetime.time(17, 0), notes='يدوي', user=self.w.admin)
        imp = self.save(overwrite_manual='1')
        self.assertEqual(self.att(self.day_worker, 2).source, Attendance.SOURCE_DEVICE)
        self.client.post(reverse('hr:attendance_import_undo', args=[imp.pk]))
        a = self.att(self.day_worker, 2)
        self.assertEqual((a.source, a.delay_hours, a.notes, a.device_import),
                         (Attendance.SOURCE_MANUAL, D('0.00'), 'يدوي', None))
        self.assertEqual(timezone.localtime(a.check_in).time(), datetime.time(9, 0))
        self.assertFalse(Attendance.objects.filter(date__in=[day(3), day(4)]).exists())
        imp.refresh_from_db()
        self.assertIsNotNone(imp.reverted_at)

    def test_undo_refused_when_the_month_is_locked(self):
        imp = self.save()
        Payroll.objects.create(employee=self.day_worker, month=M, year=Y, base_pay=D('3000'),
                               net_salary=D('3000'), is_paid=True)
        self.client.post(reverse('hr:attendance_import_undo', args=[imp.pk]))
        self.assertEqual(Attendance.objects.filter(employee=self.day_worker).count(), 3)
        imp.refresh_from_db()
        self.assertIsNone(imp.reverted_at)

    # -- payroll ------------------------------------------------------------------------------
    def test_imported_days_reach_payroll_like_manual_ones(self):
        twin = make_user(role='CASHIER', branch=self.w.branch,
                         date_joined=timezone.make_aware(datetime.datetime(2020, 1, 1))).employee_profile
        for f in ('shift_start_time', 'shift_end_time', 'base_salary', 'deduction_per_hour', 'overtime_per_hour'):
            setattr(twin, f, getattr(self.day_worker, f))
        twin.save()
        save_manual_day(twin, day(2), 'present', check_in=datetime.time(9, 30), check_out=datetime.time(17, 30))
        save_manual_day(twin, day(3), 'present', check_in=datetime.time(9, 0), check_out=datetime.time(17, 0))
        save_manual_day(twin, day(4), 'present', check_in=datetime.time(8, 55))
        self.save()
        self.client.post(reverse('hr:payroll_process'), {'month': M, 'year': Y})
        mine, theirs = (Payroll.objects.get(employee=e, month=M, year=Y) for e in (self.day_worker, twin))
        for f in ('absence_deduction', 'delay_deduction', 'overtime_pay', 'net_salary'):
            self.assertEqual(getattr(mine, f), getattr(theirs, f), f)
        self.assertGreater(mine.absence_deduction, 0)
        self.assertGreater(mine.delay_deduction, 0)

    def test_screen_needs_change_attendance(self):
        viewer = make_user(role='CASHIER', branch=self.w.branch)
        login(self.client, viewer)
        r = self.client.get(reverse('hr:attendance_import'))
        self.assertNotEqual(r.status_code, 200)
