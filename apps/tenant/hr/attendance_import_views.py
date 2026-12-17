"""
«استيراد من جهاز البصمة»: upload the device's punch file -> confirm its columns -> preview the days
-> save (an AttendanceImport that can be undone). The file waits between the steps in a private temp
folder, named by its sha256 (never under MEDIA).
"""
import hashlib
import os
import re
import tempfile

from django.contrib import messages
from django.db import connection
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.tenant.core.decorators import custom_permission_required, is_admin_user
from apps.tenant.core.models import Employee
from apps.tenant.core.usernames import display_username

from . import attendance_services as svc
from .models import AttendanceImport
from .punch_files import DMY, MDY, PunchFileError, detect_order, guess_mapping, parse_punches, read_table
from apps.tenant.core.access import filter_by_user_branch

from .views import _parse_day

MAX_UPLOAD = 20 * 1024 * 1024
TOKEN_RE = re.compile(r'^[0-9a-f]{64}\.(xlsx|xlsm|csv|txt|tsv|dat)$')
MAPPING_KEYS = ('code', 'date', 'time', 'state')
SESSION_KEY = 'punch_file_mapping'


def _folder():
    path = os.path.join(tempfile.gettempdir(), 'masar_punch_files', getattr(connection, 'schema_name', '') or 'default')
    os.makedirs(path, exist_ok=True)
    return path


def _store(upload):
    data = upload.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise PunchFileError('الملف أكبر من 20 ميجا.')
    ext = (upload.name or '').lower().rsplit('.', 1)[-1]
    digest = hashlib.sha256(data).hexdigest()
    token = f'{digest}.{ext}'
    if not TOKEN_RE.match(token):
        raise PunchFileError('ارفع ملف ‎.xlsx أو ‎.csv.')
    with open(os.path.join(_folder(), token), 'wb') as fh:
        fh.write(data)
    return token, data


def _load(token):
    if not TOKEN_RE.match(token or ''):
        raise PunchFileError('الملف مش موجود — ارفعه تاني.')
    try:
        with open(os.path.join(_folder(), token), 'rb') as fh:
            return fh.read()
    except OSError:
        raise PunchFileError('الملف مش موجود — ارفعه تاني.')


def _employees(request):
    return list(filter_by_user_branch(Employee.objects.filter(user__is_active=True).select_related('user', 'branch'),
                                 request.user, 'branch').order_by('user__first_name', 'user__username'))


def _saved_mapping(request, headers):
    """The columns chosen last time, when the new file has the same headers."""
    last = request.session.get(SESSION_KEY)
    if not last:
        imp = AttendanceImport.objects.exclude(mapping={}).first()
        last = imp.mapping if imp else None
    if last and last.get('headers') == headers:
        return {k: last.get(k) for k in (*MAPPING_KEYS, 'order')}
    return None


def _mapping_from_post(post, width):
    mapping = {}
    for k in MAPPING_KEYS:
        v = post.get(f'col_{k}', '')
        mapping[k] = int(v) if v.isdigit() and int(v) < width else None
    mapping['order'] = post.get('order') if post.get('order') in (DMY, MDY) else ''
    return mapping


def _context(request, token, name, headers, rows, mapping, **extra):
    return {
        'title': 'استيراد من جهاز البصمة',
        'token': token, 'file_name': name, 'headers': list(enumerate(headers)),
        'sample': rows[:5], 'mapping': mapping, 'rows_count': len(rows),
        'mapping_fields': [(k, label, required, mapping.get(k)) for k, label, required in (
            ('code', 'رقم الموظف في الجهاز', True), ('date', 'التاريخ (أو التاريخ والوقت)', True),
            ('time', 'الوقت (لو في عمود لوحده)', False), ('state', 'نوع الحركة (اختياري)', False))],
        **extra,
    }


@custom_permission_required('hr.change_attendance', redirect_url='core:main_screen')
def attendance_import(request):
    if request.method != 'POST':
        return render(request, 'hr/attendance_import.html', {
            'title': 'استيراد من جهاز البصمة', 'step': 'upload',
            'imports': filter_by_user_branch(AttendanceImport.objects.select_related('created_by', 'reverted_by'),
                                             request.user, 'created_by__employee_profile__branch')[:15],
        })

    action = request.POST.get('action')
    try:
        if action == 'upload':
            upload = request.FILES.get('file')
            if not upload:
                raise PunchFileError('اختار الملف.')
            token, data = _store(upload)
            name = os.path.basename(upload.name)[:255]
        else:
            token, name = request.POST.get('token', ''), request.POST.get('file_name', '')[:255]
            data = _load(token)
        headers, rows = read_table(token, data)
    except PunchFileError as e:
        messages.error(request, str(e))
        return redirect('hr:attendance_import')

    file_hash = token.split('.')[0]
    if action == 'upload':
        mapping = _saved_mapping(request, headers) or guess_mapping(headers)
        if not mapping.get('order'):
            mapping['order'] = detect_order(rows, mapping)
        if AttendanceImport.objects.filter(file_hash=file_hash, reverted_at__isnull=True).exists():
            messages.warning(request, 'الملف ده نفسه اتستورد قبل كده — لو كمّلت، الأيام هتتحدّث بنفس القيم.')
        punches = []
        try:
            punches, _ = parse_punches(rows, {**mapping, 'order': mapping.get('order') or DMY})
        except PunchFileError:
            pass
        dates = [p[1].date() for p in punches]
        return render(request, 'hr/attendance_import.html', _context(
            request, token, name, headers, rows, mapping, step='map',
            ambiguous_order=not detect_order(rows, mapping),
            date_from=min(dates) if dates else timezone.localdate(),
            date_to=max(dates) if dates else timezone.localdate()))

    mapping = _mapping_from_post(request.POST, len(headers))
    today = timezone.localdate()
    date_from = _parse_day(request.POST.get('date_from'), today)
    date_to = _parse_day(request.POST.get('date_to'), today)
    overwrite = request.POST.get('overwrite_manual') == '1'
    mark_absent = request.POST.get('mark_absent') == '1'
    employees = _employees(request)

    if request.POST.get('link_code'):                   # «ربط» a number of the file to an employee
        code = request.POST['link_code'].strip()[:30]
        emp = next((e for e in employees if str(e.id) == request.POST.get(f'link_to_{code}')), None)
        if emp is None or not code:
            messages.error(request, 'اختار الموظف.')
        elif Employee.objects.filter(device_code=code).exclude(pk=emp.pk).exists():
            messages.error(request, f'الرقم {code} مربوط بموظف تاني.')
        else:
            emp.device_code = code
            emp.save(update_fields=['device_code'])
            messages.success(request, f'الرقم {code} اتربط بـ {display_username(emp.user)}.')

    try:
        punches, errors = parse_punches(rows, mapping)
    except PunchFileError as e:
        messages.error(request, str(e))
        return render(request, 'hr/attendance_import.html', _context(
            request, token, name, headers, rows, mapping, step='map', date_from=date_from, date_to=date_to))
    if date_from > date_to:
        date_from, date_to = date_to, date_from
    request.session[SESSION_KEY] = {**mapping, 'headers': headers}
    plan = svc.import_punches(punches, employees, date_from, date_to,
                              overwrite_manual=overwrite, mark_absent=mark_absent)

    if action == 'save':
        imp = svc.save_import(plan, name, file_hash, {**mapping, 'headers': headers}, user=request.user)
        messages.success(request, f'اتسجّل الاستيراد: {imp.created_count} يوم جديد، {imp.updated_count} اتحدّث، '
                                  f'{imp.skipped_count} متساب.')
        return redirect('hr:attendance_import')

    linked = {e.device_code for e in employees if e.device_code}
    return render(request, 'hr/attendance_import.html', _context(
        request, token, name, headers, rows, mapping, step='preview', plan=plan, errors=errors[:20],
        errors_count=len(errors), date_from=date_from, date_to=date_to, overwrite=overwrite,
        mark_absent=mark_absent, unlinked_employees=[e for e in employees if not e.device_code],
        linked=linked))


@custom_permission_required('hr.change_attendance', redirect_url='core:main_screen')
@require_POST
def attendance_import_undo(request, pk):
    imp = get_object_or_404(AttendanceImport, pk=pk)
    if not (is_admin_user(request.user) or imp.created_by_id == request.user.id):
        messages.error(request, 'التراجع عن الاستيراد للي عمله أو لمدير النظام بس.')
        return redirect('hr:attendance_import')
    try:
        svc.undo_import(imp, user=request.user)
        messages.success(request, f'اتلغى استيراد «{imp.file_name}»: الأيام الجديدة اتمسحت والمحدّثة رجعت زي ما كانت.')
    except svc.AttendanceError as e:
        messages.error(request, str(e))
    return redirect('hr:attendance_import')
