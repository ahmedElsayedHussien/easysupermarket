from django.shortcuts import render, redirect, get_object_or_404
from decimal import Decimal, InvalidOperation
from django.contrib.auth.decorators import login_required
from .models import Partner
from apps.tenant.core.decorators import custom_permission_required

ZERO = Decimal('0')


def _dec(value):
    """Money for the Excel statement: always Decimal (openpyxl writes it as a number)."""
    return value if isinstance(value, Decimal) else Decimal(str(value or 0))


@login_required
@custom_permission_required('partners.view_partner', redirect_url='core:main_screen')
def supplier_list(request):
    from django.core.paginator import Paginator
    q = request.GET.get('q', '').strip()
    suppliers = Partner.objects.filter(partner_type__in=['SUPPLIER', 'BOTH']).select_related('account', 'receivable_account', 'payable_account').order_by('name')
    
    if q:
        suppliers = suppliers.filter(name__icontains=q)
        
    paginator = Paginator(suppliers, 25)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    from apps.tenant.partners.services import batch_get_partners_balances
    balances = batch_get_partners_balances(partner_qs=list(page_obj.object_list))
    for supplier in page_obj:
        data = balances.get(supplier.id)
        # batch final_balance is debit - credit (customer perspective); suppliers show what we owe
        supplier.balance = -data['final_balance'] if data else Decimal('0')
        
    context = {
        'partners': page_obj,
        'page_obj': page_obj,
        'is_paginated': page_obj.has_other_pages(),
        'total_count': paginator.count,
        'title': 'الموردين',
        'type': 'supplier',
        'search_query': q,
    }
    return render(request, 'partners/list.html', context)

@login_required
@custom_permission_required('partners.view_partner', redirect_url='core:main_screen')
def customer_list(request):
    from django.core.paginator import Paginator
    q = request.GET.get('q', '').strip()
    customers = Partner.objects.filter(partner_type__in=['CUSTOMER', 'BOTH']).select_related('account', 'receivable_account', 'payable_account', 'sector').order_by('name')
    
    if q:
        customers = customers.filter(name__icontains=q)
        
    paginator = Paginator(customers, 25)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    from apps.tenant.partners.services import batch_get_partners_balances
    balances = batch_get_partners_balances(partner_qs=list(page_obj.object_list))
    for customer in page_obj:
        data = balances.get(customer.id)
        customer.balance = data['final_balance'] if data else Decimal('0')
        
    context = {
        'partners': page_obj,
        'page_obj': page_obj,
        'is_paginated': page_obj.has_other_pages(),
        'total_count': paginator.count,
        'title': 'العملاء',
        'type': 'customer',
        'search_query': q,
    }
    return render(request, 'partners/list.html', context)

from django.contrib import messages
from apps.tenant.core.crypto import keep_unreadable
from apps.tenant.pricing.models import CustomerSector

def _identity_fields(request):
    """Tax / national id (9 / 14 digits, dashes removed) + the card's e-invoice address. ValidationError if bad."""
    tax_id, national_id = Partner.clean_identity(request.POST.get('tax_id'), request.POST.get('national_id'))

    def g(key, n):
        return (request.POST.get(key) or '').strip()[:n]
    return {'tax_id': tax_id, 'national_id': national_id or None, 'address': g('address', 2000),
            'eta_governate': g('eta_governate', 100), 'eta_region_city': g('eta_region_city', 100),
            'eta_building_number': g('eta_building_number', 50)}


def _assignable_reps(request):
    """The reps offered on the partner screen: active, of the user's branches."""
    from apps.tenant.core.access import filter_by_branch
    from apps.tenant.invoicing.models import SalesRep
    return filter_by_branch(SalesRep.objects.filter(is_active=True).select_related('employee__user'), request,
                            'employee__branch')


def _rep_field_context(request):
    """«المندوب المسؤول» on the partner screen: shown to invoicing.manage_rep_routes only."""
    from apps.tenant.core.modules import module_enabled
    if not request.user.has_perm('invoicing.manage_rep_routes') or not module_enabled('sales_reps'):
        return {'can_assign_rep': False}
    return {'can_assign_rep': True, 'sales_reps': _assignable_reps(request)}


def _assign_rep_from_form(request, partner):
    """Set the responsible rep posted on the partner screen (route_services.transfer_customers: the route stops
    move and it is audited). Without the permission, or without the field, nothing changes."""
    if 'sales_rep' not in request.POST or not request.user.has_perm('invoicing.manage_rep_routes'):
        return
    from django.core.exceptions import ValidationError
    from apps.tenant.core.modules import module_enabled
    from apps.tenant.invoicing.route_services import transfer_customers
    if not module_enabled('sales_reps'):
        if (request.POST.get('sales_rep') or '') != str(partner.sales_rep_id or ''):
            messages.error(request, 'المندوب المسؤول ما اتغيرش: وحدة «مناديب المبيعات» مش مفعّلة.')
        return
    rep_id = request.POST.get('sales_rep') or ''
    rep = _assignable_reps(request).filter(pk=rep_id).first() if rep_id else None
    if rep_id and rep is None:
        messages.error(request, 'اتحفظ الشريك، بس المندوب المسؤول ما اتغيرش: المندوب ده مش من فروعك.')
        return
    if (rep.pk if rep else None) == partner.sales_rep_id:
        return
    try:
        transfer_customers([partner], rep, user=request.user)
    except ValidationError as e:
        messages.error(request, 'اتحفظ الشريك، بس المندوب المسؤول ما اتغيرش: ' + ' '.join(e.messages))


def _terms_context():
    from apps.tenant.partners.terms import PAYMENT_TERMS_CHOICES, PAYMENT_TERMS_BASIS_CHOICES
    return {'payment_terms_choices': PAYMENT_TERMS_CHOICES, 'payment_terms_basis_choices': PAYMENT_TERMS_BASIS_CHOICES}


def _terms_fields(request, partner=None):
    """the card's «مدة السداد» + «الاستحقاق محسوب» -> (days, basis); a field not posted keeps the partner's value.
    Only from the fixed list (partners.terms) — anything else is a ValidationError shown on the card."""
    from apps.tenant.partners.terms import clean_payment_terms, BASIS_INVOICE_DATE
    days = request.POST.get('payment_terms_days')
    basis = request.POST.get('payment_terms_basis')
    if days is None:
        days = partner.payment_terms_days if partner else 30
    if basis is None:
        basis = partner.payment_terms_basis if partner else BASIS_INVOICE_DATE
    return clean_payment_terms(days, basis)


@login_required
@custom_permission_required('partners.add_partner', redirect_url='core:main_screen')
def partner_create(request):
    from decimal import Decimal, InvalidOperation
    from django.core.exceptions import ValidationError
    from django.utils import timezone
    import datetime

    today_date = timezone.localdate().strftime('%Y-%m-%d')
    sectors = CustomerSector.objects.filter(is_active=True).order_by('name')

    if request.method == 'POST':
        name = request.POST.get('name')
        phone = (request.POST.get('phone') or '').strip()
        mobile = (request.POST.get('mobile') or '').strip()
        email = (request.POST.get('email') or '').strip() or None
        try:
            identity = _identity_fields(request)
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
            return redirect(request.path)
        partner_type = request.POST.get('partner_type')
        try:
            terms_days, terms_basis = _terms_fields(request)
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
            return redirect(request.path)
        sector_id = request.POST.get('sector')
        opening_balance = request.POST.get('opening_balance', '0').strip()
        opening_balance_type = request.POST.get('opening_balance_type', 'DEBIT')
        opening_balance_date_str = request.POST.get('opening_balance_date', '').strip()

        try:
            op_balance = Decimal(opening_balance) if opening_balance else Decimal('0')
            if not op_balance.is_finite():
                raise InvalidOperation
        except InvalidOperation:
            op_balance = None
        if op_balance is None or op_balance < 0:
            messages.error(request, 'رصيد أول المدة يجب أن يكون رقماً موجباً أو صفراً. استخدم نوع الرصيد (مدين/دائن) لتحديد الاتجاه.')
            return redirect(request.path)
        if opening_balance_type not in (Partner.OPENING_DEBIT, Partner.OPENING_CREDIT):
            messages.error(request, 'نوع رصيد أول المدة غير صالح.')
            return redirect(request.path)

        op_date = None
        if opening_balance_date_str:
            try:
                op_date = datetime.datetime.strptime(opening_balance_date_str, '%Y-%m-%d').date()
            except ValueError:
                op_date = timezone.localdate()
        elif op_balance > 0:
            op_date = timezone.localdate()

        taxes = _tax_fields(request)
        if taxes is None:
            messages.error(request, 'نسبة الضريبة لازم تكون رقم بين 0 و 100.')
            return redirect(request.path)

        sector = None
        if partner_type in ['CUSTOMER', 'BOTH'] and sector_id:
            try:
                sector = CustomerSector.objects.get(id=sector_id)
            except (CustomerSector.DoesNotExist, ValueError):
                sector = None
        
        try:
            # the partner, its accounts and its opening entry in one transaction (Partner.save): a ledger error
            # (missing parent account, closed period…) is shown here, never a server error, nothing half-saved
            created = Partner.objects.create(
                name=name,
                phone=phone,
                mobile=mobile,
                email=email,
                partner_type=partner_type,
                **identity,
                sector=sector,
                opening_balance=op_balance,
                opening_balance_type=opening_balance_type,
                opening_balance_date=op_date,
                payment_terms_days=terms_days,
                payment_terms_basis=terms_basis,
                **taxes,
            )
        except (ValidationError, ValueError) as e:
            messages.error(request, 'لم يتم حفظ الشريك: ' + ' '.join(getattr(e, 'messages', None) or [str(e)]))
            return redirect(request.path)
        _assign_rep_from_form(request, created)
        messages.success(request, 'تم إضافة الشريك وتسجيل رصيد أول مدة بنجاح!')
        if partner_type == 'SUPPLIER':
            return redirect('partners:supplier_list')
        else:
            return redirect('partners:customer_list')
            
    from apps.tenant.accounting.taxes import active_types
    return render(request, 'partners/form.html', {
        'deduct_taxes': active_types('DEDUCT'),
        'title': 'إضافة شريك جديد',
        'today_date': today_date,
        **_terms_context(),
        'sectors': sectors,
        **_rep_field_context(request),
    })

@login_required
@custom_permission_required('partners.change_partner', redirect_url='core:main_screen')
def partner_edit(request, pk):
    from decimal import Decimal, InvalidOperation
    from django.core.exceptions import ValidationError
    from django.utils import timezone
    from django.db.models import Q
    import datetime

    partner = get_object_or_404(Partner, pk=pk)
    today_date = timezone.localdate().strftime('%Y-%m-%d')
    sectors = CustomerSector.objects.filter(Q(is_active=True) | Q(id=partner.sector_id if partner.sector_id else 0)).order_by('name')

    if request.method == 'POST' and request.POST.get('action') == 'adjust_opening':
        # «تعديل الرصيد الافتتاحي»: partners.change_opening_balance, a reason — reversal + new entry, logged
        from .models import adjust_partner_opening_balance
        raw_date = (request.POST.get('opening_balance_date') or '').strip()
        try:
            when = datetime.date.fromisoformat(raw_date) if raw_date else None
            adjust_partner_opening_balance(partner, request.POST.get('opening_balance'),
                                           request.POST.get('opening_balance_type'), when, request.user,
                                           request.POST.get('reason'))
            messages.success(request, 'اتعدّل الرصيد الافتتاحي (قيد عكسي للقديم + قيد جديد) واتسجّل.')
        except (ValidationError, ValueError, InvalidOperation) as e:
            messages.error(request, ' '.join(getattr(e, 'messages', None) or ['قيمة غير صالحة.']))
        return redirect(request.path)

    if request.method == 'POST':
        partner_type = request.POST.get('partner_type')
        if partner_type not in dict(Partner.PARTNER_TYPE_CHOICES):
            messages.error(request, 'نوع الشريك غير صالح.')
            return redirect(request.path)
        # the opening balance stays as it is here (locked after creation: «تعديل الرصيد الافتتاحي»)
        partner.name = request.POST.get('name')
        partner.phone = (request.POST.get('phone') or '').strip()       # never None: the column is NOT NULL
        partner.mobile = (request.POST.get('mobile') or '').strip()
        partner.email = (request.POST.get('email') or '').strip() or None
        try:
            identity = _identity_fields(request)
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
            return redirect(request.path)
        # a national id the current key does not open stays as it is when the field is left blank (core.crypto)
        identity['national_id'] = keep_unreadable(partner.national_id, identity['national_id'])
        for k, v in identity.items():
            setattr(partner, k, v)
        try:
            partner.payment_terms_days, partner.payment_terms_basis = _terms_fields(request, partner)
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
            return redirect(request.path)
        partner.partner_type = partner_type
        was_active = partner.is_active
        partner.is_active = request.POST.get('is_active') == 'on' if 'is_active_shown' in request.POST else was_active
        partner._confirm_deactivate = bool(request.POST.get('confirm_deactivate'))
        taxes = _tax_fields(request)
        if taxes is None:
            messages.error(request, 'نسبة الضريبة لازم تكون رقم بين 0 و 100.')
            return redirect(request.path)
        for k, v in taxes.items():
            setattr(partner, k, v)

        sector_id = request.POST.get('sector')
        if partner.partner_type in ['CUSTOMER', 'BOTH'] and sector_id:
            try:
                partner.sector = CustomerSector.objects.get(id=sector_id)
            except (CustomerSector.DoesNotExist, ValueError):
                partner.sector = None
        else:
            partner.sector = None

        try:
            hidden_money = partner.deactivation_block() if was_active and not partner.is_active else None
            partner.save()                     # one transaction with its accounts and opening entry
        except (ValidationError, ValueError) as e:
            messages.error(request, 'لم يتم حفظ التعديل: ' + ' '.join(getattr(e, 'messages', None) or [str(e)]))
            return redirect(request.path)
        if hidden_money:                       # stopped on purpose although money is still on him
            from apps.tenant.core.audit import _write
            _write('UPDATE', partner, changes={'إيقاف رغم الرصيد': [hidden_money, 'اتوقف بتأكيد']}, user=request.user)
        _assign_rep_from_form(request, partner)
        messages.success(request, 'تم تحديث بيانات الشريك والرصيد الافتتاحي بنجاح!')
        if partner.partner_type == 'SUPPLIER':
            return redirect('partners:supplier_list')
        else:
            return redirect('partners:customer_list')
            
    from apps.tenant.accounting.taxes import active_types
    return render(request, 'partners/form.html', {
        'deduct_taxes': active_types('DEDUCT'),
        'partner': partner,
        'title': 'تعديل الشريك',
        'today_date': today_date,
        **_terms_context(),
        'can_adjust_opening': request.user.has_perm('partners.change_opening_balance'),
        'sectors': sectors,
        **_rep_field_context(request),
    })


def _detail_lines_with_adjustment(t):
    """
    Yields (line_dict, debit, credit) for an invoice transaction of the statement in detailed
    mode. Line totals do not include invoice-level discounts / withholding tax / rounding, so an
    adjustment pseudo-line is appended whenever they differ from the invoice amount used by the
    statement. This keeps the detailed running balance equal to the statement final balance.
    """
    from decimal import Decimal
    lines = t.get('lines') or []
    t_dr = Decimal(str(t.get('debit') or 0))
    t_cr = Decimal(str(t.get('credit') or 0))
    is_debit = t.get('badge_type') in ['sale', 'return_purchase'] or t_dr > 0
    lines_total = Decimal('0')
    for l in lines:
        amt = Decimal(str(l.get('total_amount') or 0))
        lines_total += amt
        yield (l, amt, Decimal('0')) if is_debit else (l, Decimal('0'), amt)

    target = t_dr if is_debit else t_cr
    diff = target - lines_total
    if abs(diff) >= Decimal('0.005'):
        signed = diff if is_debit else -diff  # expressed as debit
        adj = {
            'product_name': 'تسوية إجمالي الفاتورة (خصم إجمالي / خصم وإضافة / تقريب)',
            'quantity': None,
            'uom_name': '—',
            'unit_price': None,
            'discount_amount': Decimal('0'),
            'tax_amount': Decimal('0'),
            'total_amount': diff,
            'is_adjustment': True,
        }
        yield (adj, signed, Decimal('0')) if signed > 0 else (adj, Decimal('0'), -signed)


@login_required
@custom_permission_required('partners.view_partner', redirect_url='core:main_screen')
def partner_ledger(request, pk):
    partner = get_object_or_404(Partner, pk=pk)
    from apps.tenant.partners.services import get_partner_full_statement
    from django.core.paginator import Paginator
    from decimal import Decimal

    start_date = request.GET.get('start_date', '').strip()
    end_date = request.GET.get('end_date', '').strip()
    show_items = request.GET.get('show_items', '').strip().lower() in ['1', 'true', 'on', 'yes']

    stmt = get_partner_full_statement(
        partner,
        start_date=start_date if start_date else None,
        end_date=end_date if end_date else None
    )

    page_number = request.GET.get('page', 1)
    print_all = request.GET.get('print_all', '').strip() == '1'
    page_size = 100000 if print_all else 50

    if show_items:
        detailed_rows = []
        row_counter = 1
        running_bal = Decimal(str(stmt['opening_balance']))

        for t in stmt['transactions']:
            lines = t.get('lines', [])
            date_val = t['date']
            ref_val = t.get('reference') or ''
            doc_type_val = t.get('doc_type') or ''
            badge_type_val = t.get('badge_type') or ''
            desc_val = t.get('description') or ''
            url_val = t.get('url')

            if lines:
                for l, line_dr, line_cr in _detail_lines_with_adjustment(t):
                    tot_amount = Decimal(str(l.get('total_amount') or 0))
                    running_bal += line_dr - line_cr

                    detailed_rows.append({
                        'counter': row_counter,
                        'date': date_val,
                        'reference': ref_val,
                        'url': url_val,
                        'badge_type': badge_type_val,
                        'doc_type': doc_type_val,
                        'description': desc_val,
                        'product_name': l.get('product_name') or '',
                        'quantity': l.get('quantity') or 0,
                        'uom_name': l.get('uom_name') or 'قطعة',
                        'unit_price': l.get('unit_price') or 0,
                        'discount_amount': l.get('discount_amount') or Decimal('0'),
                        'tax_amount': l.get('tax_amount') or Decimal('0'),
                        'total_amount': tot_amount,
                        'debit': line_dr,
                        'credit': line_cr,
                        'running_balance': running_bal,
                        'is_line': True,
                    })
                    row_counter += 1
            else:
                dr = Decimal(str(t.get('debit') or 0))
                cr = Decimal(str(t.get('credit') or 0))
                running_bal += (dr - cr)

                detailed_rows.append({
                    'counter': row_counter,
                    'date': date_val,
                    'reference': ref_val,
                    'url': url_val,
                    'badge_type': badge_type_val,
                    'doc_type': doc_type_val,
                    'description': desc_val,
                    'product_name': '—',
                    'quantity': '—',
                    'uom_name': '—',
                    'unit_price': '—',
                    'discount_amount': '—',
                    'tax_amount': '—',
                    'total_amount': '—',
                    'debit': dr,
                    'credit': cr,
                    'running_balance': running_bal,
                    'is_line': False,
                })
                row_counter += 1

        paginator = Paginator(detailed_rows, page_size)
    else:
        for idx, t in enumerate(stmt['transactions'], start=1):
            t['counter'] = idx
        paginator = Paginator(stmt['transactions'], page_size)

    page_obj = paginator.get_page(1 if print_all else page_number)

    # Organisation name from Settings (store_name), else the company (tenant) name
    from apps.tenant.core.company import company_profile
    company_name = company_profile(request)['name']

    context = {
        'partner': partner,
        'items': page_obj,
        'page_obj': page_obj,
        'is_paginated': page_obj.has_other_pages() and not print_all,
        'start_date': start_date,
        'end_date': end_date,
        'opening_balance': stmt['opening_balance'],
        'period_debit': stmt['period_debit'],
        'period_credit': stmt['period_credit'],
        'final_balance': stmt['final_balance'],
        'all_partners': Partner.objects.filter(is_active=True).order_by('name'),
        'show_items': show_items,
        'title': f'كشف حساب: {partner.name}',
        'company_name': company_name,
        'print_all': print_all,
        'legacy_invoices_count': partner.legacy_invoices.filter(data_import__reverted_at__isnull=True).count(),
    }
    return render(request, 'partners/ledger.html', context)

@login_required
@custom_permission_required('partners.view_partner', redirect_url='core:main_screen')
def partner_ledger_index(request):
    return redirect('core:report_partners')



@login_required
@custom_permission_required('partners.view_partner', redirect_url='core:main_screen')
def partner_ledger_export_excel(request, pk):
    """
    تصدير كشف حساب الشريك بصيغة إكسيل احترافية:
    - يراعي بدقة تامة المدة الزمنية المحددة (start_date و end_date) ويحسب رصيد ما قبل الفترة بدقة.
    - يراعي الفلتر المختار (show_items):
        * إذا كان مفعلاً: يصدر كشفاً تحليلياً تفصيلياً شاملاً بالأصناف والكميات والأسعار (15 عموداً).
        * إذا كان غير مفعل (إجمالي الفواتير): يصدر كشفاً مالياً مدمجاً للحركات والفواتير (سطر لكل فاتورة/سند - 8 أعمدة).
    - يدعم تثبيت وتكرار صف رأس الجدول عند التمرير والطباعة (Freeze Panes & Print Title Rows).
    """
    from django.utils import timezone
    from apps.tenant.core.excel import Row, build_workbook, excel_response
    from apps.tenant.partners.services import get_partner_full_statement

    partner = get_object_or_404(Partner, pk=pk)

    start_date = request.GET.get('start_date', '').strip()
    end_date = request.GET.get('end_date', '').strip()
    show_items = request.GET.get('show_items', '').strip().lower() in ['1', 'true', 'on', 'yes']

    stmt = get_partner_full_statement(
        partner,
        start_date=start_date if start_date else None,
        end_date=end_date if end_date else None
    )

    mode_text = "تفصيلي بالأصناف والكميات" if show_items else "إجمالي الفواتير والعمليات المالية"
    partner_type_str = "عميل ومورد" if partner.partner_type == 'BOTH' else ("مورد" if partner.partner_type == 'SUPPLIER' else "عميل")
    period_str = f"من {start_date} إلى {end_date}" if (start_date and end_date) else (f"من {start_date} حتى الآن" if start_date else (f"حتى تاريخ {end_date}" if end_date else "كافة الحركات المسجلة"))
    opening = _dec(stmt['opening_balance'])
    notes = [f"اسم الشريك: {partner.name} — نوع الشريك: {partner_type_str} — رقم الهاتف: {partner.phone or partner.mobile or '—'}",
             f"رصيد ما قبل الفترة (المنقول): {opening:,.2f} ج.م — تاريخ وتوقيت الاستخراج: "
             f"{timezone.localtime().strftime('%Y-%m-%d %H:%M')}"]

    head = [("#", 'n', 'int'), ("التاريخ", 'date', 'date'),
            ("رقم الفاتورة / المستند" if show_items else "رقم المستند / المرجع", 'ref'), ("نوع الحركة", 'type'),
            ("البيان / الشرح", 'desc')]
    if show_items:
        head += [("اسم الصنف", 'product'), ("الكمية", 'qty', 'qty'), ("الوحدة", 'uom'), ("سعر الوحدة", 'price', 'money'),
                 ("الخصم", 'discount', 'money'), ("الضريبة", 'tax', 'money'), ("إجمالي الصنف", 'line_total', 'money')]
    head += [("مدين (لنا)", 'dr', 'money'), ("دائن (له)", 'cr', 'money'), ("الرصيد التراكمي", 'balance', 'money')]

    rows = []

    def add(t, dr, cr, balance, **item):
        rows.append({'n': len(rows) + 1, 'date': t.get('date'), 'ref': t.get('reference') or '',
                     'type': t.get('doc_type') or '', 'desc': t.get('description') or '',
                     'dr': dr if dr > 0 else ZERO, 'cr': cr if cr > 0 else ZERO, 'balance': balance, **item})

    if opening != Decimal('0'):
        rows.append(Row({'n': 1, 'date': start_date or "رصيد سابق", 'ref': f"OPN-{partner.id}",
                         'type': "رصيد مرحل (سابق)", 'desc': "رصيد ما قبل الفترة المنقول للشريك",
                         'dr': opening if opening > 0 else ZERO, 'cr': abs(opening) if opening < 0 else ZERO,
                         'balance': opening}, bold=True, fill='FFF3CD'))

    running_bal = opening
    for t in stmt['transactions']:
        lines = t.get('lines', []) if show_items else []
        if lines:
            for l, d_dr, d_cr in _detail_lines_with_adjustment(t):
                line_dr, line_cr = _dec(d_dr), _dec(d_cr)
                running_bal += line_dr - line_cr
                add(t, line_dr, line_cr, running_bal, product=l.get('product_name') or '',
                    qty=_dec(l.get('quantity') or 0), uom=l.get('uom_name') or 'قطعة',
                    price=_dec(l.get('unit_price') or 0), discount=_dec(l.get('discount_amount') or 0),
                    tax=_dec(l.get('tax_amount') or 0), line_total=_dec(l.get('total_amount') or 0))
        else:
            dr_num, cr_num = _dec(t.get('debit') or 0), _dec(t.get('credit') or 0)
            running_bal += dr_num - cr_num
            add(t, dr_num, cr_num, running_bal)
    for i, row in enumerate(rows, start=1):               # the opening line counts as #1
        (row.values if isinstance(row, Row) else row)['n'] = i

    tot_bal = _dec(stmt['final_balance'] or 0)
    totals = {'n': None, 'date': "إجماليات الفترة والرصيد الختامي:", 'dr': _dec(stmt['period_debit'] or 0),
              'cr': _dec(stmt['period_credit'] or 0), 'balance': tot_bal}
    if tot_bal > 0:
        status = f"حالة الرصيد النهائي: رصيد مدين مستحق لنا طرف الشريك بقيمة {tot_bal:,.2f} ج.م"
    elif tot_bal < 0:
        status = f"حالة الرصيد النهائي: رصيد دائن مستحق للشريك علينا بقيمة {abs(tot_bal):,.2f} ج.م"
    else:
        status = "حالة الرصيد النهائي: الحساب مسدد ومتوازن بالكامل (0.00 ج.م)"

    wb = build_workbook(f"كشف حساب مالي ({mode_text}) - {partner.name}", head, rows, period=period_str, notes=notes,
                        totals=totals, footer=[status],
                        sheet_name="كشف حساب تفصيلي" if show_items else "كشف حساب إجمالي", request=request)
    filename_prefix = "كشف_حساب_تفصيلي" if show_items else "كشف_حساب_إجمالي"
    return excel_response(wb, f"{filename_prefix}_{partner.name}_{timezone.localdate().strftime('%Y%m%d')}.xlsx")


@login_required
@custom_permission_required('partners.view_partner', redirect_url='core:main_screen')
def aging_report(request):
    """أعمار الديون بالفاتورة: what each customer owes us (or we owe each supplier), invoice
    by invoice, by days past the due date (accounting.allocation_services)."""
    from apps.tenant.accounting.allocation_services import AGE_BUCKETS, aging
    side = 'suppliers' if request.GET.get('side') == 'suppliers' else 'customers'
    types = [Partner.SUPPLIER, Partner.BOTH] if side == 'suppliers' else [Partner.CUSTOMER, Partner.BOTH]
    partners = Partner.objects.filter(is_active=True, partner_type__in=types)
    rows = aging(partners, 'PURCHASE' if side == 'suppliers' else 'SALE')
    totals = [sum((r['buckets'][i] for r in rows), Decimal('0')) for i in range(len(AGE_BUCKETS))]
    selected = request.GET.get('partner') or ''
    detail = next((r for r in rows if str(r['partner'].pk) == selected), None)
    return render(request, 'partners/aging_report.html', {
        'title': 'أعمار الديون بالفاتورة', 'side': side, 'rows': rows, 'buckets': [b[2] for b in AGE_BUCKETS],
        'totals': totals, 'grand_total': sum(totals, Decimal('0')),
        'not_on_invoices': sum((r['not_on_invoices'] for r in rows), Decimal('0')),
        'on_account': sum((r['on_account'] for r in rows), Decimal('0')),
        'net_total': sum(totals, Decimal('0')) - sum((r['on_account'] for r in rows), Decimal('0')),
        'detail': detail,
    })


def _tax_fields(request):
    """The customer's taxes from the form (None when the deducted tax chosen is not an active «تُخصم» one)."""
    from apps.tenant.accounting.taxes import deduct_tax_choice
    from django.core.exceptions import ValidationError as _VE
    try:
        deduct = deduct_tax_choice(request.POST.get('default_deduct_tax'))
    except _VE:
        return None
    return {'is_taxable': bool(request.POST.get('is_taxable')), 'default_deduct_tax': deduct}


@login_required
@custom_permission_required('partners.view_partner', redirect_url='core:main_screen')
def partner_invoices_statement(request, pk):
    """«كشف فواتير العميل / المورد»: every credit invoice of the period — date, due date, total, returned, paid,
    remaining, status, its settlements — then «تحت الحساب» and the net = the statement balance. All from
    accounting.allocation_services.open_invoices (the same figures as every other screen). Excel and print."""
    import datetime
    from django.utils import timezone
    from apps.tenant.accounting.allocation_services import STATUS_LABELS, open_invoices, unallocated_sources
    partner = get_object_or_404(Partner, pk=pk)
    default_kind = 'PURCHASE' if partner.partner_type == Partner.SUPPLIER else 'SALE'
    kind = request.GET.get('kind') if request.GET.get('kind') in ('SALE', 'PURCHASE') else default_kind

    def _d(name):
        try:
            return datetime.date.fromisoformat((request.GET.get(name) or '').strip())
        except ValueError:
            return None
    start, end = _d('start_date'), _d('end_date')
    status = request.GET.get('status') if request.GET.get('status') in STATUS_LABELS else ''
    data = open_invoices([partner], kind, as_of=end, include_closed=True)[partner.pk]
    rows = [r for r in data['rows'] if (start is None or r['invoice'].date >= start)
            and (not status or r['status'] == status)]
    sources = unallocated_sources(kind, partner_ids=[partner.pk], as_of=end)
    totals = {k: sum((r[k] for r in rows), Decimal('0')) for k in ('credit', 'returned', 'paid', 'outstanding')}
    side_label = 'المورد' if kind == 'PURCHASE' else 'العميل'
    if request.GET.get('export') == 'excel':
        from apps.tenant.core.excel import Row, build_workbook, excel_response
        head = [('الفاتورة', 'number'), ('التاريخ', 'date', 'date'), ('الاستحقاق', 'due', 'date'),
                ('الإجمالي', 'credit', 'money'), ('مرتجع', 'returned', 'money'), ('مسدّد', 'paid', 'money'),
                ('المتبقي', 'outstanding', 'money'), ('الحالة', 'status')]
        xrows = [{'number': r['invoice'].invoice_number, 'date': r['invoice'].date, 'due': r['due'],
                  'credit': r['credit'], 'returned': r['returned'], 'paid': r['paid'],
                  'outstanding': r['outstanding'], 'status': r['status_label']} for r in rows]
        xrows.append(Row({'number': 'المفتوح على كل الفواتير', 'outstanding': data['open_total']}, bold=True))
        xrows.append(Row({'number': 'تحت الحساب', 'outstanding': -data['on_account']}, bold=True))
        if data['not_on_invoices']:
            xrows.append(Row({'number': 'رصيد مش على فواتير', 'outstanding': data['not_on_invoices']}, bold=True))
        xrows.append(Row({'number': 'الصافي = رصيد كشف الحساب', 'outstanding': data['balance']}, bold=True,
                         fill='FFF3CD'))
        period = f"من {start or 'البداية'} إلى {end or timezone.localdate()}"
        wb = build_workbook(f'كشف فواتير {side_label} — {partner.name}', head, xrows, period=period,
                            totals={'number': 'إجمالي الفترة', **totals}, request=request)
        return excel_response(wb, f'كشف_فواتير_{partner.name}_{timezone.localdate():%Y%m%d}.xlsx')
    return render(request, 'partners/invoices_statement.html', {
        'title': f'كشف فواتير {side_label}', 'partner': partner, 'kind': kind, 'side_label': side_label,
        'rows': rows, 'totals': totals, 'data': data, 'sources': sources, 'status': status,
        'status_choices': list(STATUS_LABELS.items()), 'start_date': start, 'end_date': end,
        'query': request.GET.urlencode(),
    })


@login_required
@custom_permission_required('partners.suspend_partner', redirect_url='core:main_screen')
def partner_suspension(request, pk):
    """«إيقاف» / «إلغاء الإيقاف» from the customer / supplier card (POST; a reason to suspend) — partners.suspension."""
    from django.core.exceptions import PermissionDenied, ValidationError
    from .suspension import suspend, unsuspend
    partner = get_object_or_404(Partner, pk=pk)
    if request.method == 'POST':
        try:
            if request.POST.get('action') == 'unsuspend':
                unsuspend(partner, request.user)
                messages.success(request, f'اتلغى إيقاف «{partner.name}».')
            else:
                suspend(partner, request.user, request.POST.get('reason'))
                messages.success(request, f'«{partner.name}» اتوقف.')
        except (ValidationError, PermissionDenied) as e:
            messages.error(request, ' '.join(getattr(e, 'messages', None) or [str(e)]))
    return redirect('partners:partner_edit', pk=partner.pk)
