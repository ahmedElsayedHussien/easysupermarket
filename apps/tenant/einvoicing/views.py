from django.utils import timezone
from django.urls import reverse_lazy
from django.views.generic import UpdateView, ListView
from django.shortcuts import redirect, get_object_or_404
from django.contrib import messages
from django import forms
import logging

logger = logging.getLogger(__name__)
from .models import TaxIntegrationSettings, EInvoiceLog
from apps.tenant.core.access import filter_by_user_branch
from apps.tenant.core.mixins import CustomPermissionRequiredMixin
from apps.tenant.core.decorators import custom_permission_required

def scope_logs(qs, user):
    """The e-invoices of the user's branch (by their invoice); admins every one."""
    return filter_by_user_branch(qs, user, 'invoice__branch')


class TaxIntegrationSettingsForm(forms.ModelForm):
    client_secret = forms.CharField(
        label="كلمة السر (Client Secret)",
        required=False,
        max_length=255,
        widget=forms.PasswordInput(render_value=False),
        help_text="اتركه فارغاً للإبقاء على كلمة السر الحالية.",
    )
    # leaving the simulation sends its documents back to the queue: asked once, with their count
    confirm_leave_simulation = forms.BooleanField(required=False)

    class Meta:
        model = TaxIntegrationSettings
        fields = ['enable_einvoicing', 'mode', 'client_id', 'client_secret', 'taxpayer_activity_code',
                  'company_id',
                  'branch_code', 'governate', 'region_city', 'street', 'building_number',
                  'postal_code', 'floor', 'room', 'landmark',
                  'wht_subtype', 'receiver_id_threshold', 'max_submission_days', 'on_behalf_of']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._old_secret = self.instance.client_secret if self.instance and self.instance.pk else ''
        self._old_mode = self.instance.mode if self.instance and self.instance.pk else None

    def clean(self):
        data = super().clean()
        mode = data.get('mode')
        if not data.get('client_secret'):
            data['client_secret'] = self._old_secret             # keep the stored secret
        if mode and mode != TaxIntegrationSettings.SIMULATION:
            # the ETA itself (or its preprod) needs the credentials; the simulation does not
            if not (data.get('client_id') or '').strip():
                self.add_error('client_id', 'معرف العميل مطلوب (إلا في وضع المحاكاة).')
            if not data.get('client_secret'):
                self.add_error('client_secret', 'كلمة السر مطلوبة (إلا في وضع المحاكاة).')
        if self._old_mode == TaxIntegrationSettings.SIMULATION and mode and mode != TaxIntegrationSettings.SIMULATION:
            from .simulator import simulated_logs
            count = simulated_logs().count()
            if count and not data.get('confirm_leave_simulation'):
                self.add_error('mode', f'فيه {count} مستند اتعمل في المحاكاة: هيرجعوا كلهم لطابور الاعتماد علشان '
                                       'يتبعتوا بجد — علّم على «أكّد» وبعدين احفظ.')
        return data


class TaxIntegrationSettingsUpdateView(CustomPermissionRequiredMixin, UpdateView):
    permission_required = 'einvoicing.change_taxintegrationsettings'
    model = TaxIntegrationSettings
    form_class = TaxIntegrationSettingsForm
    template_name = 'einvoicing/settings.html'
    success_url = reverse_lazy('einvoicing:tax_settings')

    def get_object(self, queryset=None):
        obj, created = TaxIntegrationSettings.objects.get_or_create(id=1)
        if not obj.api_token:
            obj.save(update_fields=['api_token'])
        return obj

    def post(self, request, *args, **kwargs):
        if request.POST.get('action') == 'regenerate_token':
            self.get_object().regenerate_api_token()
            messages.success(request, 'تم توليد مفتاح ربط جديد لبرنامج التوقيع. حدّث ملف config.ini في جهاز التوقيع.')
            return redirect(self.success_url)
        return super().post(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['api_token'] = self.object.api_token
        context['has_client_secret'] = bool(self.object.client_secret)
        from .services import issuer_name, settings_errors
        context['issuer_name'] = issuer_name(self.object)
        context['readiness_errors'] = settings_errors(self.object)
        from .simulator import simulated_logs
        context['simulated_count'] = simulated_logs().count()
        context['modes'] = TaxIntegrationSettings.MODE_CHOICES
        return context

    def form_valid(self, form):
        from django.db import transaction
        with transaction.atomic():
            response = super().form_valid(form)
            if form._old_mode == TaxIntegrationSettings.SIMULATION and not self.object.is_simulation:
                from .simulator import leave_simulation
                back, dropped = leave_simulation()
                if back or dropped:
                    messages.info(self.request, f'رجع {back} مستند من المحاكاة لطابور الاعتماد'
                                  + (f'، واتشال {dropped} لفواتير ملغاة' if dropped else '') + '.')
        messages.success(self.request, 'تم حفظ إعدادات الفاتورة الإلكترونية بنجاح.')
        return response

    def form_invalid(self, form):
        messages.error(self.request, 'يرجى مراجعة الأخطاء في النموذج.')
        return super().form_invalid(form)

class InvoiceApprovalListView(CustomPermissionRequiredMixin, ListView):
    permission_required = 'einvoicing.view_einvoicelog'
    model = EInvoiceLog
    template_name = 'einvoicing/invoice_list.html'
    context_object_name = 'logs'
    paginate_by = 25

    def get_queryset(self):
        from apps.tenant.core.models import SystemSetting
        qs = scope_logs(EInvoiceLog.objects, self.request.user).filter(status='WAITING_APPROVAL').select_related('invoice__partner').order_by('-created_at')
        if not SystemSetting.get_settings().einvoice_rep_shortage:
            qs = qs.exclude(invoice__partner__is_rep_shortage=True)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.tenant.core.models import SystemSetting
        from apps.tenant.invoicing.models import Invoice
        if not SystemSetting.get_settings().einvoice_rep_shortage:
            # the reps' shortage invoices kept out by the setting: listed, never sendable
            context['excluded'] = (filter_by_user_branch(Invoice.objects.filter(
                status=Invoice.POSTED, invoice_type=Invoice.SALE, partner__is_rep_shortage=True), self.request.user)
                                   .select_related('sales_rep__employee__user').order_by('-date', '-id')[:30])
        return context

class EInvoiceHistoryListView(CustomPermissionRequiredMixin, ListView):
    permission_required = 'einvoicing.view_einvoicelog'
    model = EInvoiceLog
    template_name = 'einvoicing/invoice_history.html'
    context_object_name = 'logs'
    paginate_by = 25

    def get_context_data(self, **kwargs):
        import datetime
        context = super().get_context_data(**kwargs)
        context['sync_to'] = timezone.localdate()
        context['sync_from'] = context['sync_to'] - datetime.timedelta(days=6)
        return context

    def get_queryset(self):
        # Exclude 'WAITING_APPROVAL' so we only see ones that have entered the pipeline
        return (scope_logs(EInvoiceLog.objects, self.request.user).exclude(status='WAITING_APPROVAL')
                .select_related('invoice__partner').order_by('-updated_at'))

@custom_permission_required('einvoicing.change_einvoicelog', redirect_url='core:main_screen')
def approve_invoice_for_eta(request, log_id):
    if request.method == 'POST':
        log = get_object_or_404(scope_logs(EInvoiceLog.objects.all(), request.user), id=log_id)
        from .models import excluded_from_eta
        if excluded_from_eta(log.invoice):
            messages.error(request, f'الفاتورة {log.invoice.invoice_number} فاتورة عجز مندوب — مستثناة من '
                                    'الفاتورة الإلكترونية (الإعدادات).')
            return redirect('einvoicing:invoice_approval_list')
        if log.status == 'WAITING_APPROVAL':
            from .services import ETAValidationError, build_invoice_json
            try:
                document = build_invoice_json(log.invoice_id)
                log.record_eta_totals(document, save=False)
            except ETAValidationError as e:
                messages.error(request, f'الفاتورة {log.invoice.invoice_number} لن تقبلها الضرائب بحالتها — '
                                        + ' • '.join(e.errors))
                return redirect('einvoicing:invoice_approval_list')
            from .services import LATE_MESSAGE, late_submission
            if late_submission(document.get('dateTimeIssued'), TaxIntegrationSettings.objects.first()):
                messages.warning(request, f'{log.invoice.invoice_number}: {LATE_MESSAGE}.')
            if _simulation():
                from .simulator import approve
                approve(log, document)                       # no Local Signer: SIGNED with the unsigned document
                messages.success(request, f'محاكاة: الفاتورة {log.invoice.invoice_number} جاهزة للرفع (من غير توقيع).')
                return redirect('einvoicing:invoice_approval_list')
            log.status = 'PENDING'
            log.save()
            messages.success(request, f'تم إرسال الفاتورة رقم {log.invoice.invoice_number} إلى برنامج التوقيع بنجاح.')
    return redirect('einvoicing:invoice_approval_list')

from .services import submit_to_eta


def _simulation():
    s = TaxIntegrationSettings.objects.first()
    return bool(s and s.is_simulation)


def _mode_mismatch(log):
    """A real document never enters the simulation, a simulated one never reaches the ETA."""
    if _simulation() and not log.simulated:
        return (f'الفاتورة {log.invoice.invoice_number} مستند فعلي (مش محاكاة) — مش بيتلمس في وضع المحاكاة. '
                'رجّع الإعداد لفعلي / تجريبي.')
    if log.simulated and not _simulation():
        return f'الفاتورة {log.invoice.invoice_number} اتعملت في المحاكاة — مش بتتبعت من غير وضع المحاكاة.'
    return ''


def _simulation_only(request, target='einvoicing:invoice_history'):
    if _simulation():
        messages.error(request, TaxIntegrationSettings.SIMULATION_ONLY)
        return redirect(target)
    return None

@custom_permission_required('einvoicing.change_einvoicelog', redirect_url='core:main_screen')
def confirm_eta_submission(request, log_id):
    if request.method == 'POST':
        from django.db import transaction
        with transaction.atomic():
            # locked: a second click waits, then finds it sent — never two submissions of one document
            log = get_object_or_404(scope_logs(EInvoiceLog.objects.select_for_update(of=('self',)), request.user),
                                    id=log_id)
            if log.status != 'SIGNED' or not log.signed_payload:
                if log.status in ('SUBMITTED',) + EInvoiceLog.ACCEPTED_STATES + ('INVALID', 'CANCELLED'):
                    messages.warning(request, f'الفاتورة {log.invoice.invoice_number} اتبعتت بالفعل.')
                else:
                    messages.error(request, 'الفاتورة ليست جاهزة للرفع (غير موقعة).')
                return redirect('einvoicing:invoice_history')
            mismatch = _mode_mismatch(log)
            if mismatch:
                messages.error(request, mismatch)
                return redirect('einvoicing:invoice_history')
            if log.simulated:
                from .simulator import submit
                submit(log)
                for w in (log.eta_response or {}).get('warnings') or ():
                    messages.warning(request, f'{log.invoice.invoice_number}: {w}.')
                messages.success(request, f'محاكاة: الفاتورة {log.invoice.invoice_number} — {log.get_status_display()}.')
                return redirect('einvoicing:invoice_history')
            _submit_signed(request, log)
    return redirect('einvoicing:invoice_history')


def _submit_signed(request, log):
    """Send the signed document (the caller holds its row locked, status SIGNED)."""
    import requests
    settings_obj = TaxIntegrationSettings.objects.first()
    try:
        eta_res = submit_to_eta(log.signed_payload, settings_obj)
    except requests.RequestException:
        # no answer from the ETA (connection / timeout): it may or may not have the document — a resend
        # looks it up there first
        logger.warning('ETA submission: no answer for log %s', log.id, exc_info=True)
        log.status = 'ERROR'
        log.eta_response = {'connection_error': True,
                            'error_text': 'مفيش رد من منظومة الضرائب (اتصال / مهلة). «إعادة الإرسال» '
                                          'بتدوّر عليها هناك الأول.'}
        log.save()
        messages.error(request, 'مفيش رد من منظومة الضرائب — جرّب «إعادة الإرسال» (بيدوّر عليها هناك الأول).')
        return
    except Exception:
        logger.exception('ETA submission failed for log %s', log.id)
        log.status = 'ERROR'
        log.eta_response = {"error_text": "حدث خطأ أثناء الاتصال بمنظومة الضرائب. راجع سجل الخادم."}
        log.save()
        messages.error(request, 'حدث خطأ غير متوقع أثناء الرفع لمصلحة الضرائب.')
        return
    try:
        if eta_res.status_code in [200, 202]:
            eta_data = eta_res.json()
            log.status = 'SUBMITTED'
            # Official response: submissionUUID (+ acceptedDocuments[uuid, longId, internalId])
            log.submission_id = eta_data.get('submissionUUID') or eta_data.get('submissionId')
            from .services import correlation_id
            log.eta_response = dict(eta_data, correlationId=correlation_id(eta_res))
            if eta_data.get('rejectedDocuments') and len(eta_data.get('rejectedDocuments')) > 0:
                log.status = 'INVALID'
                from .services import _error_messages
                log.eta_response['errors'] = [m for d in eta_data['rejectedDocuments']
                                              for m in (_error_messages(d.get('error') or {}) or ['مرفوضة'])]
            elif eta_data.get('acceptedDocuments') and len(eta_data.get('acceptedDocuments')) > 0:
                # Received by the ETA; the final Valid/Invalid comes from its validation.
                accepted = eta_data['acceptedDocuments'][0]
                log.uuid = accepted.get('uuid')
                log.long_id = accepted.get('longId') or ''
                log.status = 'SUBMITTED'
            log.save()
            if log.status == 'SUBMITTED':
                try:
                    from .services import refresh_status
                    refresh_status(log, settings_obj)
                except Exception:
                    logger.warning('Status refresh after submit failed for log %s', log.id, exc_info=True)
            messages.success(request, f'تم رفع الفاتورة لمصلحة الضرائب — الحالة: {log.get_status_display()}.')
        elif eta_res.status_code == 422:
            # DuplicateSubmission: identical payload within 10 minutes — retry later
            retry = eta_res.headers.get('Retry-After', '')
            messages.warning(request, 'الضرائب رفضت الإرسال لأنه مكرر خلال آخر 10 دقائق'
                             + (f' — أعد المحاولة بعد {retry} ثانية.' if retry else '.')
                             + ' استخدم "تحديث الحالة" لمعرفة نتيجة الإرسال السابق.')
            return
        else:
            log.status = 'ERROR'
            try:
                error_json = eta_res.json()
                log.eta_response = {"error_code": eta_res.status_code, "details": error_json}
            except ValueError:
                log.eta_response = {"error_code": eta_res.status_code, "text": eta_res.text}
            log.save()
            messages.error(request, 'حدث خطأ أثناء الرفع، يرجى التحقق من التفاصيل.')
    except Exception:
        logger.exception('ETA submission failed for log %s', log.id)
        log.status = 'ERROR'
        log.eta_response = {"error_text": "حدث خطأ أثناء الاتصال بمنظومة الضرائب. راجع سجل الخادم."}
        log.save()
        messages.error(request, 'حدث خطأ غير متوقع أثناء الرفع لمصلحة الضرائب.')


@custom_permission_required('einvoicing.change_einvoicelog', redirect_url='core:main_screen')
def resend_invoice(request, log_id):
    """Back to the approval screen — only a document the ETA does not hold (ERROR / INVALID). After a connection
    error the ETA is searched first (today and yesterday, by internalId): found there, it takes its uuid and status
    and is not sent again."""
    if request.method == 'POST':
        from django.db import transaction
        with transaction.atomic():
            log = get_object_or_404(scope_logs(EInvoiceLog.objects.select_for_update(of=('self',)), request.user),
                                    id=log_id)
            if log.status not in ('ERROR', 'INVALID'):
                messages.error(request, f'الفاتورة {log.invoice.invoice_number} حالتها «{log.get_status_display()}» '
                                        '— الإعادة بس للي حصل فيها خطأ أو اترفضت.')
                return redirect('einvoicing:invoice_history')
            mismatch = _mode_mismatch(log)
            if mismatch:
                messages.error(request, mismatch)
                return redirect('einvoicing:invoice_history')
            if isinstance(log.eta_response, dict) and log.eta_response.get('connection_error'):
                from .services import found_at_eta
                try:
                    found = found_at_eta(log)
                except Exception as e:
                    logger.warning('ETA lookup before resend failed for log %s', log.id, exc_info=True)
                    messages.error(request, f'تعذر التأكد من الضرائب إن الفاتورة مش عندهم — جرّب تاني: {e}')
                    return redirect('einvoicing:invoice_history')
                if found:
                    messages.success(request, f'الفاتورة {log.invoice.invoice_number} طلعت موجودة لدى الضرائب — '
                                              f'الحالة: {log.get_status_display()}. مش هتتبعت تاني.')
                    return redirect('einvoicing:invoice_history')
            log.status = 'WAITING_APPROVAL'
            log.signed_payload = None
            log.eta_response = None
            log.uuid = None
            log.submission_id = None
            log.simulated = False
            log.save()
        messages.success(request, 'تم إعادة الفاتورة لشاشة الاعتماد بنجاح.')
    return redirect('einvoicing:invoice_history')


@custom_permission_required('einvoicing.change_einvoicelog', redirect_url='core:main_screen')
def refresh_eta_status(request, log_id):
    """Ask the Tax Authority whether the document was accepted (Valid) or not."""
    if request.method == 'POST':
        from .services import refresh_status
        log = get_object_or_404(scope_logs(EInvoiceLog.objects.all(), request.user), id=log_id)
        try:
            refresh_status(log)
            messages.success(request, f'{log.invoice.invoice_number}: {log.get_status_display()}')
        except Exception as e:
            logger.warning('ETA status refresh failed for log %s', log.id, exc_info=True)
            messages.error(request, f'تعذر الاستعلام من الضرائب: {e}')
    return redirect('einvoicing:invoice_history')


@custom_permission_required('einvoicing.change_einvoicelog', redirect_url='core:main_screen')
def refresh_all_eta_status(request):
    if request.method == 'POST':
        from .services import refresh_status
        done = failed = 0
        for log in scope_logs(EInvoiceLog.objects, request.user).filter(status__in=['SUBMITTED', 'CANCEL_REQUESTED'],
                                              simulated=_simulation()).order_by('id')[:100]:
            try:
                refresh_status(log)
                done += 1
            except Exception:
                logger.warning('ETA status refresh failed for log %s', log.id, exc_info=True)
                failed += 1
        messages.success(request, f'تم تحديث حالة {done} فاتورة' + (f'، وتعذر {failed}' if failed else '') + '.')
    return redirect('einvoicing:invoice_history')


@custom_permission_required('einvoicing.cancel_einvoice', redirect_url='core:main_screen')
def cancel_eta_document(request, log_id):
    """Ask the Tax Authority to cancel an accepted (Valid) document; once it is CANCELLED there, its invoice may be
    cancelled in the program."""
    if request.method == 'POST':
        from .services import cancel_on_eta
        log = get_object_or_404(scope_logs(EInvoiceLog.objects.all(), request.user), id=log_id)
        if log.status not in ('VALID', 'CANCEL_PENDING'):          # CANCEL_PENDING: old records only
            messages.error(request, 'هذه الفاتورة ليست في حالة تسمح بطلب الإلغاء.')
        else:
            try:
                cancel_on_eta(log, request.POST.get('reason', ''))
                messages.success(request, f'تم طلب إلغاء الفاتورة {log.invoice.invoice_number} لدى الضرائب.')
            except Exception as e:
                logger.warning('ETA cancel failed for log %s', log.id, exc_info=True)
                messages.error(request, f'تعذر طلب الإلغاء: {e}')
    return redirect('einvoicing:invoice_history')


@custom_permission_required('einvoicing.change_einvoicelog', redirect_url='core:main_screen')
def sync_eta_documents(request):
    """Reconcile the log with the Tax Authority records for a period (Search Documents API)."""
    if _simulation_only(request):
        return redirect('einvoicing:invoice_history')
    if request.method == 'POST':
        import datetime
        from django.utils.dateparse import parse_date
        from .services import sync_with_eta
        today = timezone.localdate()
        date_from = parse_date(request.POST.get('date_from') or '') or today - datetime.timedelta(days=6)
        date_to = parse_date(request.POST.get('date_to') or '') or today
        try:
            s = sync_with_eta(date_from, date_to)
            messages.success(request, f'مطابقة {date_from} إلى {date_to}: راجعنا {s["checked"]} مستند لدى الضرائب، '
                                      f'وتم تحديث {s["updated"]}.')
            if s['unknown']:
                messages.warning(request, f'مستندات لدى الضرائب غير موجودة في البرنامج ({len(s["unknown"])}): '
                                 + '، '.join(s['unknown'][:15]))
        except ValueError as e:
            messages.error(request, str(e))
        except Exception as e:
            logger.warning('ETA sync failed', exc_info=True)
            messages.error(request, f'تعذرت المطابقة مع الضرائب: {e}')
    return redirect('einvoicing:invoice_history')


def _received_period(params):
    import datetime
    from django.utils.dateparse import parse_date
    today = timezone.localdate()
    date_from = parse_date(params.get('date_from') or '') or today - datetime.timedelta(days=6)
    date_to = parse_date(params.get('date_to') or '') or today
    return date_from, date_to


@custom_permission_required('einvoicing.view_einvoicelog', redirect_url='core:main_screen')
def received_documents_view(request):
    """Invoices suppliers issued to us at the Tax Authority, with rejection of wrong ones."""
    from django.shortcuts import render
    from .services import REJECT_REASONS, received_documents
    date_from, date_to = _received_period(request.GET)
    docs, error = [], ''
    if request.GET.get('load') and _simulation():
        error = TaxIntegrationSettings.SIMULATION_ONLY
    elif request.GET.get('load'):
        try:
            docs = received_documents(date_from, date_to)
        except ValueError as e:
            error = str(e)
        except Exception as e:
            logger.warning('ETA received search failed', exc_info=True)
            error = f'تعذر جلب الفواتير الواردة من الضرائب: {e}'
    return render(request, 'einvoicing/received.html', {
        'docs': docs, 'error': error, 'loaded': bool(request.GET.get('load')),
        'date_from': date_from, 'date_to': date_to, 'reject_reasons': REJECT_REASONS,
        'title': 'الفواتير الواردة من الموردين',
    })


@custom_permission_required('einvoicing.reject_received_einvoice', redirect_url='core:main_screen')
def reject_received_document(request):
    from django.urls import reverse
    from .services import reject_document
    date_from, date_to = _received_period(request.POST)
    if _simulation():
        messages.error(request, TaxIntegrationSettings.SIMULATION_ONLY)
    elif request.method == 'POST':
        internal = request.POST.get('internal_id') or request.POST.get('uuid')
        try:
            reject_document(request.POST.get('uuid'), request.POST.get('reason'))
            messages.success(request, f'تم رفض الفاتورة {internal} لدى الضرائب — سيُبلَّغ المورد.')
        except Exception as e:
            logger.warning('ETA reject failed', exc_info=True)
            messages.error(request, f'تعذر رفض الفاتورة {internal}: {e}')
    return redirect(f"{reverse('einvoicing:received_documents')}?load=1&date_from={date_from}&date_to={date_to}")


EGS_BATCH_LIMIT = 50


@custom_permission_required('einvoicing.manage_egs_codes', redirect_url='core:main_screen')
def egs_codes_view(request):
    """Register products' EGS codes at the Tax Authority (Create EGS Code Usage API)."""
    from django.core.paginator import Paginator
    from django.db.models import Q
    from django.shortcuts import render
    from apps.tenant.inventory.models import Product
    from .egs import egs_code_for, request_egs_code
    settings_obj = TaxIntegrationSettings.objects.first()

    if request.method == 'POST' and request.POST.get('action') in ('sync', 'request', 'request_categories') \
            and _simulation():
        messages.error(request, 'طلبات أكواد EGS ' + TaxIntegrationSettings.SIMULATION_ONLY)
        return redirect(request.get_full_path())
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'sync':
            from .egs import sync_egs_requests
            try:
                s = sync_egs_requests(settings_obj)
                messages.success(request, f'تم تحديث {s["checked"]} صنف من الضرائب: معتمد {s["approved"]}، '
                                          f'مرفوض {s["rejected"]}، قيد الموافقة {s["pending"]}.')
            except Exception as e:
                logger.warning('EGS requests sync failed', exc_info=True)
                messages.error(request, f'تعذر تحديث حالات الأكواد: {e}')
            return redirect(request.get_full_path())
        if action == 'request_categories':
            from apps.tenant.inventory.models import Category
            from .egs import request_category_egs_code
            ids = [i for i in request.POST.getlist('cat_selected') if i.isdigit()][:EGS_BATCH_LIMIT]
            ok = 0
            for c in Category.objects.filter(pk__in=ids):
                c.gpc_code = (request.POST.get(f'cat_gpc_{c.id}') or c.gpc_code or '').strip()
                c.name_en = (request.POST.get(f'cat_name_en_{c.id}') or c.name_en or '').strip()
                c.save(update_fields=['gpc_code', 'name_en'])
                success, msg = request_category_egs_code(c, settings_obj)
                if success:
                    ok += 1
                else:
                    messages.error(request, f'فئة {c.name}: {msg}')
            if ok:
                messages.success(request, f'تم إرسال {ok} طلب كود فئة — في انتظار موافقة الضرائب.')
            elif not ids:
                messages.warning(request, 'اختر فئة واحدة على الأقل.')
            return redirect(request.get_full_path())
        if action == 'approve_category':
            from apps.tenant.inventory.models import Category
            c = get_object_or_404(Category, pk=request.POST.get('category_id'))
            c.egs_status = 'APPROVED'
            c.egs_message = 'تم تأكيد اعتماد الكود من بوابة الضرائب.'
            c.save(update_fields=['egs_status', 'egs_message'])
            messages.success(request, f'تم اعتماد كود الفئة {c.name}.')
            return redirect(request.get_full_path())
        if action == 'approve':
            p = get_object_or_404(Product, pk=request.POST.get('product_id'))
            p.egs_status = Product.EGS_APPROVED
            p.egs_message = 'تم تأكيد اعتماد الكود من بوابة الضرائب.'
            p.save(update_fields=['egs_status', 'egs_message', 'updated_at'])
            messages.success(request, f'تم اعتماد كود {p.egs_code} للصنف {p.name}.')
        elif action == 'request':
            ids = [i for i in request.POST.getlist('selected') if i.isdigit()][:EGS_BATCH_LIMIT]
            if not ids:
                messages.warning(request, 'اختر صنفاً واحداً على الأقل.')
            ok = failed = 0
            for p in Product.objects.filter(pk__in=ids):
                p.gpc_code = (request.POST.get(f'gpc_{p.id}') or p.gpc_code or '').strip()
                p.name_en = (request.POST.get(f'name_en_{p.id}') or p.name_en or '').strip()
                p.save(update_fields=['gpc_code', 'name_en', 'updated_at'])
                success, msg = request_egs_code(p, settings_obj)
                if success:
                    ok += 1
                else:
                    failed += 1
                    messages.error(request, f'{p.name}: {msg}')
            if ok:
                messages.success(request, f'تم إرسال {ok} طلب تسجيل كود — في انتظار موافقة الضرائب.')
        return redirect(request.get_full_path())

    q = (request.GET.get('q') or '').strip()
    show = request.GET.get('show') or 'missing'
    qs = Product.objects.filter(is_active=True).order_by('name')
    if show == 'pending':
        qs = qs.filter(egs_status__in=[Product.EGS_REQUESTED, Product.EGS_FAILED])
    else:
        qs = qs.filter(
            Q(egs_code__isnull=True) | Q(egs_code='') | Q(egs_status__in=[Product.EGS_REQUESTED, Product.EGS_FAILED]))
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(barcode__icontains=q) | Q(sku__icontains=q))
    page = Paginator(qs, 50).get_page(request.GET.get('page'))
    from .services import category_code_holder
    from .egs import category_egs_code
    from apps.tenant.inventory.models import Category
    for p in page:
        p.proposed_egs = egs_code_for(p, settings_obj) if settings_obj and settings_obj.company_id else ''
        p.covered_by = category_code_holder(p)
    categories = list(Category.objects.filter(is_active=True).order_by('tree_id', 'lft'))
    for c in categories:
        c.proposed_egs = category_egs_code(c, settings_obj) if settings_obj and settings_obj.company_id else ''
    return render(request, 'einvoicing/egs_codes.html', {
        'page_obj': page, 'q': q, 'show': show, 'batch_limit': EGS_BATCH_LIMIT, 'categories': categories,
        'company_ready': bool(settings_obj and (settings_obj.company_id or '').strip()),
        'title': 'تسجيل أكواد الأصناف لدى الضرائب',
    })
