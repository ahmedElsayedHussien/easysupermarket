import logging

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required, permission_required
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import models
from .models import Invoice, InvoiceLine, POSSession
from apps.tenant.inventory.models import Product, Warehouse, InventoryBatch
from apps.tenant.core import reasons
from apps.tenant.core.models import Branch, SystemSetting
from apps.tenant.partners.models import Partner
import json
import re
from decimal import Decimal, InvalidOperation
from apps.tenant.core.decorators import any_permission_required, custom_permission_required, is_admin_user
from apps.tenant.core.access import (
    BRANCH_UNASSIGNED_MESSAGE, allowed_branches, get_allowed_branch_ids, get_branch_scope,
    get_working_branch, is_branch_restricted, is_branch_unassigned, set_header_branch,
    shift_branch_lock_error, filter_by_branch,
)

from django.views.decorators.cache import never_cache
from django.utils.dateparse import parse_date
from apps.tenant.core.settings_helpers import get_pos_defaults, round_cash, setting as setting_value

from apps.tenant.core.money import money  # noqa: E402
from apps.tenant.inventory.cost import cost_of, costs_of  # noqa: E402
from .sale_rules import (DISCOUNT_CAP_TOLERANCE, discount_cap_error, is_generic_cash_customer,  # noqa: E402
                         return_unit_price,
                         max_discount_pct_for, unit_price_for)

logger = logging.getLogger(__name__)


def _scope_by_allowed_branches(qs, request, field='branch_id'):
    """
    Admins: unchanged (all branches). Non-admins: only rows of their own branch;
    a non-admin without a branch gets nothing (get_allowed_branch_ids -> []).
    """
    if is_branch_restricted(request):
        return qs.filter(**{f'{field}__in': get_allowed_branch_ids(request)})
    return qs


@never_cache
@login_required
@custom_permission_required('invoicing.view_invoice', redirect_url='core:main_screen')
def pos_view(request):
    """Hybrid Sales Point View"""
    if is_branch_unassigned(request):
        messages.error(request, BRANCH_UNASSIGNED_MESSAGE)
        return redirect('core:main_screen')
    
    # Check if cashier has an open shift
    open_session = POSSession.objects.filter(user=request.user, status=POSSession.OPEN).first()
    if not open_session:
        messages.warning(request, 'يجب فتح وردية أولاً قبل الدخول لنقطة البيع.')
        return redirect('invoicing:pos_open_shift')

    products = Product.objects.filter(is_active=True).select_related('category').prefetch_related('uoms__uom')
    from apps.tenant.inventory.models import van_warehouse_ids
    warehouses = (Warehouse.objects.filter(is_active=True, is_damaged=False)    # never sell from damaged goods
                  .exclude(pk__in=van_warehouse_ids()))                         # nor from a rep's van
    
    customers = Partner.objects.filter(partner_type__in=['CUSTOMER', 'BOTH'], is_active=True)
    
    # Determine if user is admin
    is_admin = is_admin_user(request.user)
    
    # Get user's branch from Employee profile
    user_branch = getattr(getattr(request.user, 'employee_profile', None), 'branch', None)
    
    # The POS always sells from the OPEN SHIFT's branch (its cash goes to that
    # branch's treasury). The shift was opened on the working branch
    # (core.access.get_working_branch). If an admin's header is on another
    # branch, the header follows the shift so header and POS always match.
    current_branch = open_session.branch if open_session.branch_id else get_working_branch(request)
    if is_admin and current_branch and getattr(request, 'branch', None) != current_branch:
        if getattr(request, 'branch', None) is not None:
            messages.info(request, f'تم ضبط الفرع على "{current_branch.name}" — فرع الوردية المفتوحة. '
                                   'لتغيير فرع البيع أغلق الوردية ثم افتح وردية في الفرع المطلوب.')
        set_header_branch(request, current_branch)
        
    current_warehouse = None
    warehouse_id = request.GET.get('warehouse_id')
    if warehouse_id and str(warehouse_id).isdigit():
        current_warehouse = warehouses.filter(id=int(warehouse_id), branch=current_branch).first()
    if not current_warehouse:
        current_warehouse = warehouses.filter(branch=current_branch).first() if current_branch else None
    
    # Fetch latest sale prices for products
    latest_sale_lines = InvoiceLine.objects.filter(is_bonus=False, 
        invoice__invoice_type='SALE',
        invoice__status='POSTED'
    ).order_by('-id').values('product_id', 'unit_price')[:1000]
    latest_sale_dict = {}
    for item in latest_sale_lines:
        pid = item['product_id']
        if pid not in latest_sale_dict:
            latest_sale_dict[pid] = item['unit_price']

    products_list = list(products[:50])
    p_ids = [p.id for p in products_list]
    from django.db.models import Sum, F
    if current_warehouse and p_ids:
        stock_qs = InventoryBatch.objects.filter(
            product_id__in=p_ids,
            warehouse=current_warehouse,
            quantity_remaining__gt=0
        )
        stock_map = dict(
            stock_qs.values('product_id').annotate(total=Sum('quantity_remaining')).values_list('product_id', 'total')
        )
    else:
        stock_map = {}

    branch_prices = Product.branch_price_map([p.id for p in products_list], current_branch)
    costs = costs_of(products_list, current_warehouse) if current_warehouse else {}   # THE rule, in bulk
    for p in products_list:
        p.sale_price = branch_prices.get(p.id, p.sale_price)
        p.pos_stock = stock_map.get(p.id, Decimal('0'))
        p.pos_avg_cost = costs.get(p.id, Decimal('0'))
        p.pos_last_purchase = p.last_purchase_price if p.last_purchase_price else p.pos_avg_cost
        p.pos_last_sale = latest_sale_dict.get(p.id, p.sale_price or Decimal('0'))
    
    from apps.tenant.accounting.models import Treasury, BankAccount, EWallet
    
    if is_admin:
        # Admin sees everything
        treasuries = Treasury.objects.business()
        bank_accounts = BankAccount.objects.all()
        ewallets = EWallet.objects.all()
        branches = Branch.objects.filter(is_active=True)
    else:
        # Non-admin sees only their branch's data (and the company's banks / wallets)
        from apps.tenant.accounting.money_access import scoped_banks, scoped_wallets
        treasuries = Treasury.objects.business().filter(branch=current_branch) if current_branch else Treasury.objects.none()
        bank_accounts = scoped_banks(request.user)
        ewallets = scoped_wallets(request.user)
        branches = Branch.objects.filter(id=current_branch.id) if current_branch else Branch.objects.none()

    last_sale_qs = Invoice.objects.filter(
        invoice_type='SALE',
        status='POSTED'
    )
    if open_session:
        last_sale_qs = last_sale_qs.filter(pos_session=open_session)
    elif current_branch:
        last_sale_qs = last_sale_qs.filter(branch=current_branch)
        
    last_sale = last_sale_qs.order_by('-id').select_related('partner').first()
    last_sale_info = None
    if last_sale and last_sale.partner and 'نقدي' not in last_sale.partner.name:
        last_sale_info = {
            'customer_id': str(last_sale.partner_id),
            'customer_name': last_sale.partner.name,
            'invoice_number': last_sale.invoice_number,
        }

    fallback_warehouse_branch = None
    if not current_warehouse and is_admin:
        first_wh = warehouses.select_related('branch').filter(branch__is_active=True).first()
        if first_wh and first_wh.branch_id != (current_branch.id if current_branch else None):
            fallback_warehouse_branch = first_wh.branch

    context = {
        'products': products_list,
        'warehouses': warehouses.filter(branch=current_branch),
        'customers': customers,
        'current_warehouse': current_warehouse,
        'current_branch': current_branch,
        'fallback_warehouse_branch': fallback_warehouse_branch,
        'treasuries': treasuries,
        'bank_accounts': bank_accounts,
        'ewallets': ewallets,
        'branches': branches,
        'is_admin': is_admin,
        'pos_session': open_session,
        'shift_stats': get_shift_stats_data(open_session),
        'settings': SystemSetting.get_settings(),
        'last_sale_info': last_sale_info,
        'discount_reason_above': reasons.discount_threshold(),
        'discount_reasons': [{'id': r.pk, 'name': r.name} for r in reasons.choices(reasons.DISCOUNT)],
        **_pos_default_ids(current_branch, open_session),
    }
    return render(request, 'pos/index.html', context)


def _pos_default_ids(branch, open_session=None):
    """Pre-selected payment accounts in the POS header: the branch's defaults
    (get_pos_defaults), the cash treasury falling back to the open shift's treasury."""
    d = get_pos_defaults(branch)
    treasury = d['treasury']
    # The open shift's drawer wins: its cash must be posted on the treasury being counted.
    treasury_id = open_session.treasury_id if (open_session and open_session.treasury_id) else (treasury.id if treasury else None)
    return {
        'pos_default_treasury_id': treasury_id,
        'pos_default_bank_account_id': d['bank_account'].id if d['bank_account'] else None,
        'pos_default_instapay_account_id': d['instapay_account'].id if d['instapay_account'] else None,
        'pos_default_ewallet_id': d['ewallet'].id if d['ewallet'] else None,
    }

def other_open_shifts(request):
    """The open shifts of the OTHER cashiers the user may close: an admin, those of the branch chosen in the header
    (all when none is); anybody else, none."""
    if not is_admin_user(request.user):
        return POSSession.objects.none()
    return filter_by_branch(POSSession.objects.filter(status=POSSession.OPEN), request).exclude(user=request.user)


@never_cache
@login_required
@custom_permission_required('invoicing.view_invoice', redirect_url='core:main_screen')
def pos_open_shift(request):
    """View to open a new cashier shift"""
    open_session = POSSession.objects.filter(user=request.user, status=POSSession.OPEN).first()
    if open_session:
        messages.info(request, 'لديك وردية مفتوحة بالفعل.')
        return redirect('invoicing:pos')

    from apps.tenant.accounting.models import Treasury

    if is_branch_unassigned(request):
        messages.error(request, BRANCH_UNASSIGNED_MESSAGE)
        return redirect('core:main_screen')
    
    # The shift is opened on the working branch: the header branch for admins,
    # the employee's own branch for everyone else (core.access.get_working_branch).
    user_branch = get_working_branch(request)
    if user_branch is None:
        messages.error(request, 'لا يوجد فرع نشط لفتح الوردية عليه.')
        return redirect('core:main_screen')
    from django.db.models import Q as _Q
    from apps.tenant.core.settings_helpers import get_pos_defaults, setting
    treasuries = Treasury.objects.business().filter(_Q(branch=user_branch) | _Q(branch__isnull=True))

    # Default drawer = the branch's POS default treasury (branch settings, then the
    # global default if it belongs to this branch); a branch with a single treasury
    # needs no choice either. With "lock POS payment accounts" it can't be changed.
    default_treasury = get_pos_defaults(user_branch)['treasury']
    if default_treasury is not None and not treasuries.filter(pk=default_treasury.pk).exists():
        default_treasury = None
    if default_treasury is None and treasuries.count() == 1:
        default_treasury = treasuries.first()
    treasury_locked = bool(default_treasury) and bool(setting('lock_pos_payment_accounts', False))

    from apps.tenant.invoicing.shift_services import open_session_on_treasury, treasury_book_balance

    if request.method == 'POST':
        treasury_id = request.POST.get('treasury_id') or (str(default_treasury.pk) if default_treasury else '')
        if treasury_locked:
            treasury_id = str(default_treasury.pk)
        if not treasury_id:
            messages.error(request, 'برجاء اختيار خزينة.')
        else:
            try:
                from django.db import transaction as _tx
                with _tx.atomic():
                    # Lock the drawer row: two cashiers can't open it at the same moment.
                    treasury = treasuries.select_for_update(of=('self',)).get(id=treasury_id)
                    busy = open_session_on_treasury(treasury)
                    if busy:
                        from apps.tenant.core.templatetags.user_tags import display_name as _dn
                        raise ValueError(
                            f'الدرج "{treasury.name}" عليه وردية مفتوحة للكاشير {_dn(busy.user)} '
                            f'(#{busy.pk}). يجب إغلاقها أولاً — درج واحد لكاشير واحد.')
                    # Opening balance = the drawer's book balance (what the last shift left in it).
                    POSSession.objects.create(
                        branch=user_branch,
                        treasury=treasury,
                        user=request.user,
                        opening_balance=treasury_book_balance(treasury),
                        status=POSSession.OPEN
                    )
                messages.success(request, 'تم فتح الوردية بنجاح.')
                return redirect('/invoicing/pos/?new_shift=1')
            except Treasury.DoesNotExist:
                messages.error(request, 'الخزينة المختارة لا تتبع هذا الفرع.')
            except ValueError as e:
                messages.error(request, str(e))
            except Exception as e:
                messages.error(request, f'حدث خطأ: {str(e)}')

    treasury_rows = []
    for t in treasuries.order_by('name'):
        busy = open_session_on_treasury(t)
        treasury_rows.append({'obj': t, 'balance': treasury_book_balance(t), 'busy': busy})
    if default_treasury is not None and any(r['busy'] for r in treasury_rows if r['obj'].pk == default_treasury.pk):
        default_busy = True
    else:
        default_busy = False
    default_balance = next((r['balance'] for r in treasury_rows
                            if default_treasury is not None and r['obj'].pk == default_treasury.pk), None)

    context = {
        'title': 'فتح وردية كاشير',
        'treasuries': treasuries,
        'treasury_rows': treasury_rows,
        'current_branch': user_branch,
        'default_treasury': default_treasury,
        'default_balance': default_balance,
        'default_busy': default_busy,
        'treasury_locked': treasury_locked,
        'other_shifts': other_open_shifts(request).select_related('user', 'branch', 'treasury').order_by('start_time'),
    }
    return render(request, 'pos/open_shift.html', context)


@never_cache
@login_required
@custom_permission_required('invoicing.view_invoice', redirect_url='core:main_screen')
@login_required
@custom_permission_required('invoicing.add_invoice', redirect_url='core:main_screen')
def pos_close_shift(request):
    """View to close an active cashier shift"""
    requested_session_id = (request.POST.get('session_id') or request.GET.get('session_id') or '').strip()
    open_session = None
    if requested_session_id:
        if not requested_session_id.isdigit():
            messages.error(request, 'رقم الوردية غير صالح.')
            return redirect('invoicing:pos_open_shift')
        open_session = POSSession.objects.filter(id=int(requested_session_id), status=POSSession.OPEN).first()
        # another cashier's shift: an admin, for a shift of the branch he is on (every branch when none is chosen)
        if open_session and open_session.user_id != request.user.id:
            if not is_admin_user(request.user):
                open_session = None
            elif not other_open_shifts(request).filter(pk=open_session.pk).exists():
                messages.error(request, f'الوردية #{open_session.pk} على فرع «{open_session.branch}» — '
                                        'اختار الفرع ده من فوق الأول وبعدين اقفلها.')
                return redirect('core:report_shifts')
    else:
        open_session = POSSession.objects.filter(user=request.user, status=POSSession.OPEN).first()
        if not open_session and is_admin_user(request.user):
            if other_open_shifts(request).exists():
                messages.warning(request, 'مفيش وردية مفتوحة باسمك. اختار الوردية اللي عايز تقفلها من القايمة.')
                return redirect('invoicing:pos_open_shift')

    if not open_session:
        messages.warning(request, 'ليس لديك وردية مفتوحة لإغلاقها.')
        return redirect('invoicing:pos_open_shift')

    # One calculation for the close screen, the shift report and the live POS stats
    from apps.tenant.invoicing.shift_services import shift_cash_summary
    summary = shift_cash_summary(open_session)
    expected_balance = summary['expected_balance']

    if request.method == 'POST':
        actual_balance_str = request.POST.get('actual_balance', '').strip()
        if actual_balance_str == '':
            messages.error(request, 'يرجى إدخال مبلغ النقدية الفعلية بالدرج أولاً قبل إغلاق الوردية.')
            from django.urls import reverse
            return redirect(f"{reverse('invoicing:pos_close_shift')}?session_id={open_session.id}")
        from django.core.exceptions import ValidationError as _VE
        from django.db import transaction as _tx
        from apps.tenant.invoicing import shift_services as _ss
        try:
            actual_balance = Decimal(actual_balance_str)
            if actual_balance < 0:
                raise _VE('النقدية الفعلية لا يمكن أن تكون بالسالب.')
            difference = money(actual_balance - expected_balance)
            notes = request.POST.get('notes', '').strip()
            # Who bears a shortage is the manager's call; a cashier closing alone books it
            # as a shop expense (an admin can charge it to the cashier later from the report).
            charge_to = _ss.CHARGE_EXPENSE
            if is_admin_user(request.user) and request.POST.get('shortage_charge_to') == _ss.CHARGE_CASHIER:
                charge_to = _ss.CHARGE_CASHIER
            deposit_amount = Decimal(request.POST.get('deposit_amount') or '0')
            if deposit_amount < 0:
                raise _VE('مبلغ التوريد لا يمكن أن يكون بالسالب.')
            if deposit_amount > actual_balance:
                raise _VE('مبلغ التوريد أكبر من النقدية الفعلية في الدرج.')

            with _tx.atomic():
                open_session = POSSession.objects.select_for_update(of=('self',)).get(pk=open_session.pk)
                if open_session.status != POSSession.OPEN:
                    raise _VE('الوردية مغلقة بالفعل.')
                # draft invoices left on the shift: posted or cancelled first (on request: cancelled here)
                drafts = list(Invoice.objects.filter(pos_session=open_session, status=Invoice.DRAFT)
                              .order_by('id').values_list('pk', 'invoice_number'))
                if drafts and request.POST.get('cancel_drafts') == '1':
                    from apps.tenant.services.invoice_service import cancel_invoice
                    for pk, _num in drafts:
                        cancel_invoice(pk, user=request.user, reason=reasons.system('SYS_CANCEL'))
                elif drafts:
                    raise _VE('على الوردية فواتير مسودة: ' + '، '.join(n for _pk, n in drafts)
                              + ' — رحّلها أو الغيها قبل الإقفال، أو اضغط «الغي المسودات وأقفل».')
                # the figures AT the close (under the lock: no sale / return / voucher lands in between)
                open_session.end_time = timezone.now()
                expected_balance = _ss.shift_cash_summary(open_session)['expected_balance']
                shown = (request.POST.get('expected_shown') or '').strip()
                if shown and money(Decimal(shown)) != money(expected_balance):
                    raise _VE('حصلت حركة على الدرج وأنت بتقفل — راجع الأرقام وأقفل تاني.')
                difference = money(actual_balance - expected_balance)
                open_session.closing_balance_expected = expected_balance
                open_session.closing_balance_actual = actual_balance
                open_session.difference = difference
                open_session.status = POSSession.CLOSED
                if notes:
                    open_session.notes = notes
                open_session.save()
                # Book the difference so the treasury's balance = the cash really in the drawer
                _ss.post_shift_variance(open_session, charge_to, request.user)
                transfer = None
                if deposit_amount > 0:
                    transfer = _ss.deposit_drawer_cash(
                        open_session, request.POST.get('deposit_type', ''),
                        request.POST.get('deposit_target', ''), deposit_amount, request.user)

            msg = f'تم إغلاق الوردية رقم #{open_session.id} بنجاح.'
            if abs(difference) >= Decimal('0.01'):
                kind = 'عجز' if difference < 0 else 'زيادة'
                msg += f' تم تسجيل {kind} بقيمة {abs(difference):,.2f} ج.م في الحسابات.'
            if transfer is not None:
                msg += f' تم توريد {deposit_amount:,.2f} ج.م إلى {transfer.destination_name} ({transfer.transfer_number}).'
                if transfer.status == transfer.IN_TRANSIT:
                    msg += ' (بالطريق — بانتظار استلام الفرع الآخر)'
            messages.success(request, msg)
            # the shift's report needs the sales reports permission; a cashier without it sees «تقرير ورديتي»
            # (his own shift, no permission needed) — never a «no permission» page right after closing
            if is_admin_user(request.user) or request.user.has_perm('core.view_sales_reports'):
                return redirect('core:report_shift_detail', pk=open_session.id)
            return redirect('invoicing:shift_report')
        except _VE as e:
            messages.error(request, ' '.join(e.messages))
        except Exception as e:
            messages.error(request, f'حدث خطأ أثناء إغلاق الوردية: {str(e)}')

    context = {
        'title': 'إغلاق الوردية وجرد الدرج',
        'session': open_session,
        **summary,
        'draft_invoices': Invoice.objects.filter(pos_session=open_session, status=Invoice.DRAFT).order_by('id'),
        'can_charge_cashier': is_admin_user(request.user),
        **_deposit_targets(open_session, request.user),
    }
    return render(request, 'pos/close_shift.html', context)


@login_required
@require_POST
def pos_shift_charge_cashier(request, pk):
    """Admin: move a closed shift's shortage from the shop's expense onto the cashier (1135)."""
    from django.core.exceptions import ValidationError as _VE
    from apps.tenant.invoicing.shift_services import charge_shortage_to_cashier
    if not is_admin_user(request.user):
        messages.error(request, 'تحميل العجز على الكاشير متاح للمدير فقط.')
        return redirect('core:report_shift_detail', pk=pk)
    session = get_object_or_404(filter_by_branch(POSSession.objects.all(), request), pk=pk)
    try:
        charge_shortage_to_cashier(session, request.user)
        messages.success(request, f'تم تحميل عجز الوردية #{pk} على الكاشير (ذمم الموظفين والعهد 1135).')
    except _VE as e:
        messages.error(request, ' '.join(e.messages))
    return redirect('core:report_shift_detail', pk=pk)


def _return_damaged_stores(invoice):
    """A purchase invoice's return may take the goods out of a damaged-goods warehouse of its branch."""
    from apps.tenant.core.modules import module_enabled
    if invoice.invoice_type != Invoice.PURCHASE or not module_enabled('damaged'):
        return []
    from apps.tenant.inventory.models import damaged_warehouses_of
    return list(damaged_warehouses_of(invoice.branch_id).exclude(pk=invoice.warehouse_id))


def _deposit_targets(session, user):
    """Where the drawer cash can be dropped at close: other treasuries (any branch —
    another branch makes it a two-step transfer), bank accounts and e-wallets."""
    from apps.tenant.accounting.models import Treasury
    from apps.tenant.accounting.money_access import scoped_banks, scoped_wallets
    treasuries = Treasury.objects.business().exclude(pk=session.treasury_id).select_related('branch').order_by('branch__name', 'name')
    return {
        'deposit_treasuries': treasuries,
        'deposit_banks': scoped_banks(user).order_by('pk'),
        'deposit_ewallets': scoped_wallets(user).order_by('pk'),
    }

@login_required
@custom_permission_required('invoicing.add_purchase_invoice', redirect_url='core:main_screen')
def purchase_invoice_view(request):
    """Purchase Invoice Form"""
    import json
    suppliers = Partner.objects.filter(partner_type__in=['SUPPLIER', 'BOTH'], is_active=True)
    from apps.tenant.inventory.models import van_warehouse_ids
    warehouses = filter_by_branch((Warehouse.objects.filter(is_active=True, is_damaged=False)   # not into damaged
                                   .exclude(pk__in=van_warehouse_ids())), request)              # nor a rep's van
    products = Product.objects.filter(is_active=True).prefetch_related('uoms__uom', 'extra_barcodes')
    
    def normalize_name(name):
        if not name: return ""
        return str(name).strip().replace('ة', 'ه').replace('أ', 'ا').replace('إ', 'ا').replace('آ', 'ا').lower()

    product_uoms_map = {}
    product_last_prices = {}
    for p in products:
        product_last_prices[p.id] = float(p.last_purchase_price) if p.last_purchase_price else 0.0
        base_name = getattr(p, 'pos_unit_name', None) or p.get_unit_display() or 'وحدة'
        uoms = [{'id': '', 'name': base_name, 'factor': 1.0}]
        seen_normalized = {normalize_name(base_name)}
        for puom in p.uoms.all():
            norm_name = normalize_name(puom.uom.name)
            if norm_name not in seen_normalized:
                factor = float(puom.conversion_factor) if getattr(puom, 'conversion_factor', None) else 1.0
                uoms.append({'id': puom.id, 'name': puom.uom.name, 'factor': factor})
                seen_normalized.add(norm_name)
        product_uoms_map[p.id] = uoms

    from django.db.models import Sum, Count
    from apps.tenant.inventory.models import InventoryBatch, SerialItem
    stock_by_product = dict(
        InventoryBatch.objects.filter(quantity_remaining__gt=0)
        .values('product_id')
        .annotate(total=Sum('quantity_remaining'))
        .values_list('product_id', 'total')
    )
    serial_stock = dict(
        SerialItem.objects.filter(is_sold=False)
        .values('product_id')
        .annotate(total=Count('id'))
        .values_list('product_id', 'total')
    )

    product_stock_info = {}
    for p in products:
        cur_stock = float(serial_stock.get(p.id, 0)) if p.product_type == 'SERIALIZED' else float(stock_by_product.get(p.id, 0))
        product_stock_info[p.id] = {
            'current_stock': cur_stock,
            'max_stock': float(p.max_stock_level) if p.max_stock_level else 0.0,
            'min_stock': float(p.min_stock_level) if p.min_stock_level else 0.0,
        }

    is_admin = is_admin_user(request.user)
    # Working branch (header branch for admins, own branch for users); admins may
    # still pick another branch in the form, pre-selected to the header branch.
    user_branch = get_working_branch(request)

    branches = Branch.objects.filter(is_active=True) if is_admin else []
    if is_admin and getattr(request, 'branch_locked_by_shift', False):
        branches = Branch.objects.filter(id=request.branch.id)  # open shift: branch locked

    
    from apps.tenant.accounting.models import Treasury, BankAccount, EWallet
    from apps.tenant.accounting.money_access import assert_can_pay_from, payable_banks, payable_wallets
    treasuries = filter_by_branch(Treasury.objects.business(), request)
    bank_accounts = payable_banks(request.user)
    ewallets = payable_wallets(request.user)
    # the expiry column shows when tracking is on, or as soon as one product needs its expiry date
    from apps.tenant.accounting.taxes import active_types
    deduct_taxes = active_types('DEDUCT')                 # «الخصم والإضافة»: the active «تُخصم» types
    expiry_tracking_enabled = bool(setting_value('enable_expiry_tracking', False)) or \
        Product.objects.filter(has_expiry=True, is_active=True).exists()

    if request.method == 'POST':
        from django.db import transaction
        from django.contrib import messages
        try:
            invoice_type = request.POST.get('invoice_type')
            # This form only creates purchase documents; sales must go through
            # POS (complete_sale) where discount/price limits are enforced.
            if invoice_type not in (Invoice.PURCHASE, Invoice.RETURN_PURCHASE):
                raise ValueError('نوع الفاتورة غير صالح لهذه الشاشة.')
            supplier_id = request.POST.get('supplier_id')
            warehouse_id = request.POST.get('warehouse_id')
            payment_type = request.POST.get('payment_type')
            treasury_id = request.POST.get('treasury_id') or None
            bank_account_id = request.POST.get('bank_account_id') or None
            ewallet_id = request.POST.get('ewallet_id') or None

            # Reset irrelevant payment source based on payment_type. Missing defaults are
            # filled once the invoice branch is known (get_pos_defaults(branch)).
            if payment_type == 'CASH':
                bank_account_id = None
                ewallet_id = None
            elif payment_type in ['BANK_TRANSFER', 'CARD']:
                treasury_id = None
                ewallet_id = None
            elif payment_type == 'EWALLET':
                treasury_id = None
                bank_account_id = None
            elif payment_type == 'CREDIT':
                treasury_id = None
                bank_account_id = None
                ewallet_id = None
            
            product_ids = request.POST.getlist('product_id[]')
            quantities = request.POST.getlist('quantity[]')
            prices = request.POST.getlist('price[]')
            uom_ids = request.POST.getlist('uom_id[]')
            expiry_dates = request.POST.getlist('expiry_date[]') if expiry_tracking_enabled else []
            if len(expiry_dates) != len(product_ids):
                expiry_dates = [''] * len(product_ids)

            # Ensure uom_ids list matches length of product_ids (fill with None if empty)
            if not uom_ids or len(uom_ids) != len(product_ids):
                uom_ids = [None] * len(product_ids)

            valid_lines_count = sum(
                1 for pid, qty, prc in zip(product_ids, quantities, prices)
                if pid and qty and prc and Decimal(str(qty or '0')) > 0
            )
            if valid_lines_count == 0:
                raise ValueError("يجب إضافة بند واحد على الأقل في الفاتورة بكمية وسعر صحيحين.")

            discount_percentage = Decimal(request.POST.get('discount_percentage') or 0)
            
            # «الخصم والإضافة»: ONE deducted tax for the invoice (the supplier's default, changeable) — on its
            # taxable lines; it must be an active «تُخصم» type
            deduct_mode = 'deduct_tax_id' in request.POST
            deduct_tax = None
            if deduct_mode:
                from django.core.exceptions import ValidationError as _DVE
                from apps.tenant.accounting.taxes import deduct_tax_choice
                try:
                    deduct_tax = deduct_tax_choice(request.POST.get('deduct_tax_id'))
                except _DVE as e:
                    raise ValueError(' '.join(e.messages))
            e_invoice_number = request.POST.get('e_invoice_number', '')
            # «تاريخ الاستحقاق» of a credit purchase: typed -> kept; empty -> the supplier's terms (fill_due_date)
            due_date = None
            raw_due = (request.POST.get('due_date') or '').strip()
            if raw_due and payment_type == 'CREDIT':
                try:
                    due_date = parse_date(raw_due)
                except ValueError:
                    due_date = None
                if due_date is None:
                    raise ValueError('تاريخ الاستحقاق غير صالح.')
                if due_date < timezone.localdate():
                    raise ValueError('تاريخ الاستحقاق قبل تاريخ الفاتورة.')
            
            with transaction.atomic():
                supplier = Partner.objects.get(id=supplier_id)
                warehouse = Warehouse.objects.get(id=warehouse_id)
                if warehouse.pk in van_warehouse_ids():
                    raise ValueError('ده مخزن عربية مندوب — مينفعش الشراء عليه أو منه.')
                
                if payment_type == 'CREDIT':
                    if is_generic_cash_customer(supplier):
                        raise ValueError('لا يمكن إنشاء فاتورة مشتريات (آجلة) لمورد نقدي. يرجى اختيار مورد آخر مخصص للآجل.')

                if is_admin:
                    branch_id = request.POST.get('branch_id')
                    branch = Branch.objects.filter(id=branch_id, is_active=True).first() if branch_id else user_branch
                else:
                    branch = user_branch
                lock_error = shift_branch_lock_error(request, branch)
                if lock_error:
                    raise ValueError(lock_error)
                if branch and warehouse and warehouse.branch_id and warehouse.branch_id != branch.id:
                    raise ValueError('المستودع المختار لا يتبع الفرع المحدد.')
                    
                if not branch:
                    raise ValueError("لا يوجد فرع مرتبط بهذا المستخدم. يرجى مراجعة مدير النظام.")

                # the money box: the one chosen, else the default of the invoice's branch — checked (exists,
                # active, a treasury of that branch, not a rep's cash box, no other cashier's open shift on it)
                from django.core.exceptions import ValidationError as _VE
                from apps.tenant.accounting.models import is_rep_cash_box
                from apps.tenant.invoicing.shift_services import guard_other_shift_drawer
                branch_defaults = get_pos_defaults(branch)

                def _box(model, chosen, default_key, label):
                    default = branch_defaults.get(default_key)
                    pk = _resolve_money_account(model, chosen or (default.pk if default else None), branch, label)
                    if pk is None:
                        raise _VE(f'حدد {label} (أو اضبط الافتراضي للفرع «{branch}»).')
                    return pk

                try:
                    if payment_type == 'CASH':
                        treasury_id = _box(Treasury, treasury_id, 'treasury', 'الخزنة')
                        if is_rep_cash_box(treasury_id):
                            raise _VE('دي خزنة مندوب — بتتحرك من مبيعاته وتحصيلاته وتوريده بس.')
                        guard_other_shift_drawer(treasury=Treasury.objects.get(pk=treasury_id), user=request.user)
                    elif payment_type in ['BANK_TRANSFER', 'CARD']:
                        bank_account_id = _box(BankAccount, bank_account_id, 'bank_account', 'حساب البنك')
                    elif payment_type == 'EWALLET':
                        ewallet_id = _box(EWallet, ewallet_id, 'ewallet', 'المحفظة')
                    if invoice_type == Invoice.PURCHASE:         # (a return brings money in)
                        for model, chosen in ((Treasury, treasury_id), (BankAccount, bank_account_id), (EWallet, ewallet_id)):
                            assert_can_pay_from(request.user, model.objects.filter(pk=chosen).first() if chosen else None)
                except _VE as e:
                    raise ValueError(' '.join(e.messages))

                # 5) the purchase order linked: same supplier, same branch, still open
                po_id = request.POST.get('po_id') or ''
                linked_order = None
                if po_id.isdigit() and invoice_type == Invoice.PURCHASE:
                    from apps.tenant.core.modules import module_enabled
                    if not module_enabled('purchase_orders'):
                        raise ValueError('وحدة «أوامر الشراء» مش مفعّلة.')
                    from .models import PurchaseOrder
                    from .purchase_orders import check_order_link
                    linked_order = PurchaseOrder.objects.filter(pk=int(po_id)).first()
                    try:
                        check_order_link(linked_order, supplier, branch)
                    except _VE as e:
                        raise ValueError(' '.join(e.messages))

                invoice = Invoice.objects.create(
                    source=Invoice.SOURCE_OFFICE,             # purchases are made at the office
                    invoice_type=invoice_type,
                    partner=supplier,
                    warehouse=warehouse,
                    branch=branch,
                    date=timezone.localdate(),
                    payment_type=payment_type,
                    treasury_id=treasury_id,
                    bank_account_id=bank_account_id,
                    ewallet_id=ewallet_id,
                    status=Invoice.DRAFT,
                    cashier=request.user,
                    discount_percentage=discount_percentage,
                    e_invoice_number=e_invoice_number if e_invoice_number else None,
                    due_date=due_date if invoice_type == Invoice.PURCHASE else None,
                )
                
                # every product of the form in ONE query (was one query per line)
                form_products = Product.objects.in_bulk([int(p) for p in product_ids if str(p).isdigit()])
                for i, (pid, qty, price, uom_id) in enumerate(zip(product_ids, quantities, prices, uom_ids)):
                    if pid and qty and price:
                        product = form_products.get(int(pid)) if str(pid).isdigit() else None
                        if product is None:
                            raise Product.DoesNotExist(f'الصنف رقم {pid} غير موجود')
                        line_expiry = None
                        raw_expiry = (expiry_dates[i] or '').strip()
                        if raw_expiry and invoice_type == Invoice.PURCHASE:
                            try:
                                line_expiry = parse_date(raw_expiry)
                            except ValueError:
                                line_expiry = None
                            if line_expiry is None:
                                raise ValueError(f'تاريخ الصلاحية غير صالح للصنف {product.name}.')
                        
                        uom_id_val = uom_id if uom_id and uom_id != '' else None
                        
                        # Handle Serial/IMEI creation
                        if product.product_type == 'SERIALIZED':
                            from apps.tenant.inventory.models import SerialItem
                            # Find all serials posted for this specific line
                            imei_1_list = request.POST.getlist(f'imei_1_line_{i}[]')
                            imei_2_list = request.POST.getlist(f'imei_2_line_{i}[]')
                            serial_list = request.POST.getlist(f'serial_line_{i}[]')
                            
                            num_items = int(Decimal(qty))
                            if not imei_1_list: imei_1_list = [''] * num_items
                            if not imei_2_list: imei_2_list = [''] * num_items
                            if not serial_list: serial_list = [''] * num_items
                            
                            for j in range(num_items):
                                i1 = imei_1_list[j] if j < len(imei_1_list) else ''
                                i2 = imei_2_list[j] if j < len(imei_2_list) else ''
                                sn = serial_list[j] if j < len(serial_list) else ''
                                
                                if product.has_imei and not i1:
                                    raise ValueError(f"يرجى إدخال IMEI 1 للمنتج {product.name}")
                                if product.has_serial and not sn:
                                    raise ValueError(f"يرجى إدخال السيريال للمنتج {product.name}")
                                    
                                serial_item = SerialItem.objects.create(
                                    product=product,
                                    serial_number=sn if sn else None,
                                    imei_1=i1 if i1 else None,
                                    imei_2=i2 if i2 else None,
                                    condition=SerialItem.CONDITION_NEW,
                                    warehouse=warehouse,
                                    is_sold=False,
                                    actual_cost=Decimal(price),
                                )
                                
                                InvoiceLine.objects.create(
                                    invoice=invoice,
                                    product=product,
                                    serial_item=serial_item,
                                    quantity=Decimal('1'),
                                    unit_price=Decimal(price),
                                    discount_pct=invoice.discount_percentage,
                                    uom_id=uom_id_val,
                                )
                        else:
                            InvoiceLine.objects.create(
                                invoice=invoice,
                                product=product,
                                quantity=Decimal(qty),
                                unit_price=Decimal(price),
                                discount_pct=invoice.discount_percentage,
                                uom_id=uom_id_val,
                                expiry_date=line_expiry,
                            )

                # the taxes are the engine's (the supplier's «الخصم والإضافة» unless one was chosen), then the totals
                from apps.tenant.accounting.taxes import DEFAULT
                from .line_taxes import apply_invoice_taxes
                apply_invoice_taxes(invoice, deduct_tax=deduct_tax if deduct_mode else DEFAULT)
                
                # Sync paid breakdown fields
                if invoice.payment_type == Invoice.CASH:
                    invoice.paid_cash = invoice.total_amount
                elif invoice.payment_type == Invoice.CARD:
                    invoice.paid_card = invoice.total_amount
                elif invoice.payment_type == Invoice.BANK_TRANSFER:
                    invoice.paid_bank = invoice.total_amount
                elif invoice.payment_type == Invoice.EWALLET:
                    invoice.paid_ewallet = invoice.total_amount
                elif invoice.payment_type == Invoice.CREDIT:
                    invoice.paid_credit = invoice.total_amount
                invoice.save(update_fields=['paid_cash', 'paid_card', 'paid_bank', 'paid_ewallet', 'paid_credit'])
                
                from apps.tenant.services.invoice_service import confirm_invoice
                confirm_invoice(invoice.id)
                if linked_order is not None:
                    from .purchase_orders import receive_from_invoice
                    for warning in receive_from_invoice(linked_order, Invoice.objects.get(pk=invoice.id),
                                                        user=request.user):
                        messages.warning(request, warning)
                
            messages.success(request, 'تم حفظ وترحيل الفاتورة بنجاح!')
            return redirect('invoicing:purchase_invoice_list')
        except Exception as e:
            import traceback
            traceback.print_exc()
            messages.error(request, 'حدث خطأ: ' + ' '.join(getattr(e, 'messages', None) or [str(e)]))
            
            import json
            posted_lines = []
            posted_uoms = request.POST.getlist('uom_id[]')
            posted_expiry = request.POST.getlist('expiry_date[]')
            for i, (pid, qty, prc) in enumerate(zip(request.POST.getlist('product_id[]'), request.POST.getlist('quantity[]'), request.POST.getlist('price[]'))):
                u_id = posted_uoms[i] if i < len(posted_uoms) else ''
                exp = posted_expiry[i] if i < len(posted_expiry) else ''
                if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', exp or ''):
                    exp = ''  # only echo back well-formed dates into the re-rendered form
                posted_lines.append({'product_id': pid, 'quantity': qty, 'price': prc, 'uom_id': u_id, 'expiry_date': exp})
            
            # Re-pass the posted data back to context to prevent form clearing
            context = {
                'suppliers': suppliers,
                'warehouses': warehouses,
                'products': products,
                'product_uoms': product_uoms_map,
                'product_last_prices': product_last_prices,
                'product_stock_info': product_stock_info,
                'branches': branches,
                'treasuries': treasuries,
                'deduct_taxes': deduct_taxes,
                'bank_accounts': bank_accounts,
                'ewallets': ewallets,
                'title': 'إنشاء فاتورة مشتريات',
                'expiry_tracking_enabled': expiry_tracking_enabled,
                'posted_data': request.POST,
                'posted_lines': posted_lines,
            }
            return render(request, 'invoicing/purchase_invoice.html', context)
            
    context = {
        'suppliers': suppliers,
        'warehouses': warehouses,
        'products': products,
        'product_uoms': product_uoms_map,
        'product_last_prices': product_last_prices,
        'product_stock_info': product_stock_info,
        'branches': branches,
        'treasuries': treasuries,
        'deduct_taxes': deduct_taxes,
        'bank_accounts': bank_accounts,
        'ewallets': ewallets,
        'is_admin': is_admin,
        'expiry_tracking_enabled': expiry_tracking_enabled,
        'title': 'فاتورة مشتريات'
    }
    if request.GET.get('type') == Invoice.RETURN_PURCHASE:
        # purchase return without an original invoice (e.g. opening-balance goods)
        context.update(posted_data={'invoice_type': Invoice.RETURN_PURCHASE}, title='مرتجع مشتريات')
    from apps.tenant.core.modules import module_enabled
    po_id = request.GET.get('po') or ''
    if po_id.isdigit() and module_enabled('purchase_orders'):
        # receiving a purchase order: its remaining lines pre-filled
        from .models import PurchaseOrder
        from .purchase_orders import invoice_prefill
        order = PurchaseOrder.objects.filter(pk=int(po_id), status__in=PurchaseOrder.OPEN_STATUSES).first()
        if order is not None:
            data, lines = invoice_prefill(order)
            context.update(posted_data={**data, 'po_id': str(order.pk)}, posted_lines=lines,
                           title=f'استلام أمر الشراء {order.number}', purchase_order=order)
    return render(request, 'invoicing/purchase_invoice.html', context)

@login_required
@custom_permission_required('invoicing.view_invoice', redirect_url='core:main_screen')
def _filter_invoices(request, base_types):
    from django.db.models import Q
    from django.core.paginator import Paginator
    
    invoices = _scope_by_allowed_branches(Invoice.objects.filter(
        invoice_type__in=base_types
    ), request).select_related(
        'partner', 'branch', 'treasury', 'bank_account', 'ewallet'
    ).prefetch_related('lines').order_by('-date', '-created_at')
    
    # 1. Search Query (invoice number, partner name, notes)
    q = request.GET.get('q', '').strip()
    if q:
        invoices = invoices.filter(
            Q(invoice_number__icontains=q) |
            Q(partner__name__icontains=q) |
            Q(notes__icontains=q)
        )
        
    # 2. Payment Type
    payment_type = request.GET.get('payment_type', '').strip()
    if payment_type and payment_type != 'ALL':
        invoices = invoices.filter(payment_type=payment_type)
        
    # 3. Invoice Subtype (Sale vs Return)
    type_filter = request.GET.get('type_filter', '').strip()
    if type_filter and type_filter in base_types:
        invoices = invoices.filter(invoice_type=type_filter)
        
    # 4. Status Filter
    status_filter = request.GET.get('status_filter', '').strip()
    if status_filter and status_filter != 'ALL':
        if status_filter == 'RETURNED':
            invoices = invoices.filter(status=Invoice.POSTED, lines__returned_quantity__gt=0).distinct()
        elif status_filter in [Invoice.POSTED, Invoice.DRAFT, Invoice.CANCELLED]:
            invoices = invoices.filter(status=status_filter)
            
    # 4b. Settlement status of the credit invoices («مفتوحة / متسوّاة جزئيًا / متسوّاة بالكامل») —
    # accounting.allocation_services, the same figures as the invoice page and the statements
    from apps.tenant.accounting.allocation_services import STATUS_LABELS, annotate_settlement
    invoices = annotate_settlement(invoices)
    settle_filter = request.GET.get('settle_status', '').strip()
    if settle_filter in STATUS_LABELS:
        invoices = invoices.filter(s_status=settle_filter)
    else:
        settle_filter = ''

    # 5. Date Range
    start_date = request.GET.get('start_date', '').strip()
    if start_date:
        invoices = invoices.filter(date__gte=start_date)
        
    end_date = request.GET.get('end_date', '').strip()
    if end_date:
        invoices = invoices.filter(date__lte=end_date)
        
    # 5b. Source (POS / office / rep app / rep shortage)
    source_filter = request.GET.get('source', '').strip()
    if source_filter in dict(Invoice.SOURCE_CHOICES):
        invoices = invoices.filter(source=source_filter)
    else:
        source_filter = ''

    # 6. Branch
    branch_id = request.GET.get('branch_id', '').strip()
    if branch_id and branch_id != 'ALL':
        invoices = invoices.filter(branch_id=branch_id)
        
    # 7. Pagination
    per_page_str = request.GET.get('per_page', '20')
    try:
        per_page = int(per_page_str)
        if per_page not in [10, 20, 50, 100]:
            per_page = 20
    except ValueError:
        per_page = 20
        
    paginator = Paginator(invoices, per_page)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    params = request.GET.copy()
    params.pop('page', None)
    query_string = params.urlencode()
    
    return {
        'invoices': page_obj,
        'page_obj': page_obj,
        'total_count': paginator.count,
        'search_query': q,
        'selected_payment_type': payment_type,
        'selected_type_filter': type_filter,
        'selected_status_filter': status_filter,
        'selected_settle_status': settle_filter,
        'settle_choices': list(STATUS_LABELS.items()),
        'selected_start_date': start_date,
        'selected_end_date': end_date,
        'selected_branch_id': branch_id,
        'selected_source': source_filter,
        'source_choices': [c for c in Invoice.SOURCE_CHOICES if c[0] != Invoice.SOURCE_UNKNOWN],
        'per_page': per_page,
        'query_string': query_string,
        'branches': allowed_branches(request),
    }

@login_required
@custom_permission_required('invoicing.view_invoice', redirect_url='core:main_screen')
def sales_invoice_list(request):
    ctx = _filter_invoices(request, [Invoice.SALE, Invoice.RETURN_SALE])
    ctx['title'] = 'فواتير المبيعات'
    ctx['list_type'] = 'sales'
    return render(request, 'invoicing/invoice_list.html', ctx)

@login_required
@custom_permission_required('invoicing.view_invoice', redirect_url='core:main_screen')
def purchase_invoice_list(request):
    ctx = _filter_invoices(request, [Invoice.PURCHASE, Invoice.RETURN_PURCHASE])
    ctx['title'] = 'فواتير المشتريات'
    ctx['list_type'] = 'purchases'
    return render(request, 'invoicing/invoice_list.html', ctx)

@login_required
@custom_permission_required('invoicing.view_invoice', redirect_url='core:main_screen')
def invoice_detail(request, invoice_id):
    from django.shortcuts import get_object_or_404
    from apps.tenant.accounting.models import Treasury, BankAccount, EWallet
    from apps.tenant.partners.models import Partner

    invoice = get_object_or_404(_scope_by_allowed_branches(Invoice.objects.all(), request), id=invoice_id)
    lines = invoice.lines.select_related('product', 'serial_item', 'uom__uom', 'discount_reason', 'promotion').all()
    
    is_fully_returned = False
    has_returns = False
    if lines.exists():
        is_fully_returned = all(line.quantity <= line.returned_quantity for line in lines)
        has_returns = any(line.returned_quantity > 0 for line in lines)

    has_returns = has_returns or invoice.return_invoices.exclude(status=Invoice.CANCELLED).exists()
        
    for line in lines:
        line.available_return_qty = line.quantity - line.returned_quantity

    # Return refunds: treasuries of the current branch only; with an open shift the
    # cash comes out of the shift's drawer (enforced again by process_invoice_return).
    from apps.tenant.accounting.forms import scoped_treasuries
    from apps.tenant.accounting.money_access import payable_banks, payable_wallets, scoped_banks, scoped_wallets
    # a purchase return brings money in; a sales return pays it out
    money_in = invoice.invoice_type == Invoice.PURCHASE
    refund_banks, refund_wallets = (scoped_banks, scoped_wallets) if money_in else (payable_banks, payable_wallets)
    return_treasuries = scoped_treasuries(request.user)
    open_session = POSSession.objects.filter(user=request.user, status=POSSession.OPEN).select_related('treasury').first()
    money_allowance = None
    return_refusal = return_branch_refusal(request, invoice) if not is_admin_user(request.user) else None
    from .rep_shortage import is_shortage
    if invoice.status == Invoice.POSTED and invoice.invoice_type in (Invoice.SALE, Invoice.PURCHASE):
        from apps.tenant.invoicing.return_rules import money_refund_allowance
        money_allowance = money_refund_allowance(invoice)

    if invoice.invoice_type in [Invoice.SALE, Invoice.RETURN_SALE]:
        partners = Partner.objects.filter(partner_type__in=[Partner.CUSTOMER, Partner.BOTH])
    else:
        partners = Partner.objects.filter(partner_type__in=[Partner.SUPPLIER, Partner.BOTH])
    
    context = {
        'invoice': invoice,
        'lines': lines,
        'return_refusal': return_refusal, 'rep_shortage': is_shortage(invoice),
        'invoice_has_bonus': invoice.lines.filter(is_bonus=True).exists(),
        'is_fully_returned': is_fully_returned,
        'has_returns': has_returns,
        'treasuries': return_treasuries,
        'return_shift_treasury': open_session.treasury if open_session else None,
        'money_refund_allowance': money_allowance,
        'bank_accounts': refund_banks(request.user),
        'ewallets': refund_wallets(request.user),
        'partners': partners,
        'title': f'تفاصيل فاتورة رقم {invoice.invoice_number}',
        'credit_status': _invoice_credit_status(invoice),
        'return_reasons': reasons.choices(reasons.RETURN),
        'cancel_reasons': reasons.choices(reasons.CANCEL),
        'return_damaged_stores': _return_damaged_stores(invoice),
    }
    # «التسويات»: why «إلغاء» is disabled; a return's amount on account settles like a voucher (the link component)
    from apps.tenant.accounting.allocation_services import (KIND_OF_RETURN, excess_of, live_allocation_lines,
                                                            live_allocation_message)
    if invoice.status != Invoice.CANCELLED:
        context['cancel_block'] = live_allocation_message(invoice)
        context['cancel_block_lines'] = live_allocation_lines(invoice)
    if (invoice.status == Invoice.POSTED and invoice.invoice_type in KIND_OF_RETURN
            and (not invoice.parent_invoice_id or excess_of(invoice) > 0)):
        from apps.tenant.accounting.allocation_views import settle_context
        context['settle'] = settle_context(invoice)
        context['can_settle'] = request.user.has_perm('accounting.change_voucher')
    return render(request, 'invoicing/invoice_detail.html', context)


def _invoice_credit_status(invoice):
    """A posted credit sale / purchase: its status, what is paid and still open, and «التسويات على الفاتورة» — every
    movement (settle / undo with its reason), from accounting.allocation_services."""
    from apps.tenant.accounting.allocation_services import invoice_state, settled_on, source_type
    from apps.tenant.accounting.allocation_views import source_url
    state = invoice_state(invoice)
    if state is None:
        return None
    live = settled_on(invoice)
    moves = list(invoice.settlements.select_related('voucher', 'source_invoice', 'cheque', 'created_by')
                 .order_by('created_at', 'id'))
    last = {}
    for m in moves:
        key = m.source_key = (source_type(m.source), m.source.pk)
        m.live = live.get(key, Decimal('0'))
        m.show_undo = False
        m.source_url = source_url(m.source)
        last[key] = m
    for key, m in last.items():                    # «فك» once per document still linked: on its latest movement
        m.show_undo = m.live > 0
    from apps.tenant.core.settings_helpers import is_date_locked
    return {**state, 'moves': moves, 'locked': bool(is_date_locked(invoice.date)),
            'live_links': [{'key': k, 'amount': v} for k, v in live.items()]}

@login_required
@custom_permission_required('invoicing.change_invoice', redirect_url='core:main_screen')
def confirm_invoice_view(request, invoice_id):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
        
    if not _scope_by_allowed_branches(Invoice.objects.filter(id=invoice_id), request).exists():
        return JsonResponse({'success': False, 'error': 'الفاتورة غير موجودة أو خارج نطاق فرعك.'}, status=404)
    if Invoice.objects.filter(id=invoice_id, status=Invoice.DRAFT, invoice_type=Invoice.SALE,
                              source=Invoice.SOURCE_OFFICE).exists():
        # an office draft is posted from its screen only (the customer's credit limit, its permission)
        return JsonResponse({'success': False, 'error': 'مسودة فاتورة المكتب بتترحّل من شاشتها («حفظ وترحيل»).'})

    from apps.tenant.services.invoice_service import confirm_invoice
    try:
        invoice = confirm_invoice(invoice_id, user=request.user)
        return JsonResponse({'success': True, 'invoice_number': invoice.invoice_number})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})

@login_required
@custom_permission_required('invoicing.change_invoice', redirect_url='core:main_screen')
def update_invoice_payment_method_view(request, invoice_id):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    if not _scope_by_allowed_branches(Invoice.objects.filter(id=invoice_id), request).exists():
        return JsonResponse({'success': False, 'error': 'الفاتورة غير موجودة أو خارج نطاق فرعك.'}, status=404)

    from apps.tenant.services.invoice_service import update_invoice_payment_method
    try:
        payment_type = request.POST.get('payment_type', 'CASH')
        partner_id = request.POST.get('partner') or None
        treasury_id = request.POST.get('treasury') or None
        bank_account_id = request.POST.get('bank_account') or None
        ewallet_id = request.POST.get('ewallet') or None
        
        paid_cash = Decimal(request.POST.get('paid_cash', '0') or '0')
        paid_card = Decimal(request.POST.get('paid_card', '0') or '0')
        paid_ewallet = Decimal(request.POST.get('paid_ewallet', '0') or '0')
        paid_bank = Decimal(request.POST.get('paid_bank', '0') or '0')
        raw_credit = (request.POST.get('paid_credit') or '').strip()
        _check_payment_boxes(request, invoice_id, treasury_id, bank_account_id, ewallet_id)

        invoice = update_invoice_payment_method(
            invoice_id=invoice_id,
            payment_type=payment_type,
            partner_id=int(partner_id) if partner_id else None,
            treasury_id=int(treasury_id) if treasury_id else None,
            bank_account_id=int(bank_account_id) if bank_account_id else None,
            ewallet_id=int(ewallet_id) if ewallet_id else None,
            paid_cash=paid_cash,
            paid_card=paid_card,
            paid_ewallet=paid_ewallet,
            paid_bank=paid_bank,
            user=request.user,
            paid_credit=Decimal(raw_credit) if raw_credit else None,
        )
        return JsonResponse({
            'success': True,
            'message': 'تم تحديث طريقة السداد والقيود المحاسبية المربوطة بنجاح.'
        })
    except ClosedShiftInvoiceError as e:
        return JsonResponse({'success': False, 'error': e.messages[0], 'return_url': e.return_url})
    except ValidationError as e:
        return JsonResponse({'success': False, 'error': ' '.join(e.messages)})
    except Exception as e:
        logger.exception("Error updating invoice payment method")
        return JsonResponse({'success': False, 'error': str(e)})


from apps.tenant.services.invoice_service import ClosedShiftInvoiceError  # noqa: E402


def _check_payment_boxes(request, invoice_id, treasury_id, bank_account_id, ewallet_id):
    """The boxes a changed payment method names: each must exist and be one the user may take money into (a sale) or
    pay from (a purchase, a return) — his branch's; never another branch's."""
    from apps.tenant.accounting.models import BankAccount, EWallet, Treasury
    from apps.tenant.accounting.money_access import assert_can_pay_from, assert_can_use_box
    invoice = Invoice.objects.only('invoice_type', 'branch_id').get(pk=invoice_id)
    pays = invoice.invoice_type in (Invoice.PURCHASE, Invoice.RETURN_SALE, Invoice.RETURN_SERVICE)
    for model, pk in ((Treasury, treasury_id), (BankAccount, bank_account_id), (EWallet, ewallet_id)):
        if not pk:
            continue
        box = model.objects.filter(pk=pk).first() if str(pk).isdigit() else None
        if box is None:
            raise ValidationError('الخزنة / الحساب المختار مش موجود.')
        if model is Treasury and invoice.branch_id and box.branch_id not in (None, invoice.branch_id):
            raise ValidationError(f'«{box.name}» تبع فرع تاني غير فرع الفاتورة.')
        (assert_can_pay_from if pays else assert_can_use_box)(request.user, box)


@login_required
@custom_permission_required('invoicing.cancel_invoice', redirect_url='core:main_screen')
def cancel_invoice_view(request, invoice_id):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    if not _scope_by_allowed_branches(Invoice.objects.filter(id=invoice_id), request).exists():
        return JsonResponse({'success': False, 'error': 'الفاتورة غير موجودة أو خارج نطاق فرعك.'}, status=404)

    from apps.tenant.services.invoice_service import cancel_invoice
    try:
        body = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        body = {}
    try:
        reason = reasons.required(reasons.CANCEL, (body if isinstance(body, dict) else {}).get('reason_id')
                                  or request.POST.get('reason_id'))
    except ValidationError as e:
        return JsonResponse({'success': False, 'error': e.messages[0]})
    try:
        invoice = cancel_invoice(invoice_id, user=request.user, reason=reason)
        return JsonResponse({
            'success': True,
            'message': f'تم إلغاء الفاتورة رقم {invoice.invoice_number} وعكس كافة الآثار المخزنية والمحاسبية بنجاح.'
        })
    except ClosedShiftInvoiceError as e:
        return JsonResponse({'success': False, 'error': e.messages[0], 'return_url': e.return_url})
    except Exception as e:
        logger.exception("Error cancelling invoice")
        return JsonResponse({'success': False, 'error': str(e)})



@login_required
@custom_permission_required('invoicing.correct_closed_shift_payment', redirect_url='core:main_screen')
def closed_shift_payment_correction(request, invoice_id):
    """«تصحيح طريقة سداد لوردية مقفولة»: a sale of a closed shift recorded cash but paid by card / wallet /
    transfer — or the other way round."""
    from django.core.exceptions import ValidationError as _VE
    from django.shortcuts import get_object_or_404, redirect, render
    from apps.tenant.accounting.money_access import scoped_banks, scoped_wallets
    from apps.tenant.invoicing.closed_shift_correction import correct_payment, recorded_legs
    from apps.tenant.invoicing.models import ClosedShiftPaymentCorrection
    invoice = get_object_or_404(_scope_by_allowed_branches(Invoice.objects.select_related('pos_session'), request),
                                id=invoice_id)
    if request.method == 'POST':
        bank = scoped_banks(request.user).filter(pk=request.POST.get('bank_account') or 0).first()
        wallet = scoped_wallets(request.user).filter(pk=request.POST.get('ewallet') or 0).first()
        try:
            c = correct_payment(invoice, request.POST.get('method', ''), request.user, request.POST.get('reason', ''),
                                bank_account=bank, ewallet=wallet, amount=request.POST.get('amount') or None,
                                wrong_method=request.POST.get('wrong_method') or None)
            messages.success(request, f'اتصححت طريقة سداد الفاتورة {invoice.invoice_number} '
                                      f'({c.get_method_display()}) بقيد {c.journal_entry.reference} — '
                                      'الوردية القديمة وتقريرها زي ما هم.')
            return redirect('invoicing:invoice_detail', invoice_id=invoice.id)
        except _VE as e:
            messages.error(request, ' '.join(e.messages))
    C = ClosedShiftPaymentCorrection
    names = dict(C.METHOD_CHOICES)
    legs = recorded_legs(invoice)
    # a recorded cash part can become card / wallet / transfer; a recorded card / wallet / transfer part -> cash
    non_cash_legs = [(m, names[m], a) for m, a in legs.items() if m != C.CASH]
    methods = [m for m in C.METHOD_CHOICES if m[0] != C.CASH] if legs.get(C.CASH) else []
    if non_cash_legs:
        methods.append((C.CASH, names[C.CASH]))
    return render(request, 'invoicing/closed_shift_correction.html', {
        'title': 'تصحيح طريقة سداد لوردية مقفولة', 'invoice': invoice, 'methods': methods,
        'cash_leg': legs.get(C.CASH), 'non_cash_legs': non_cash_legs,
        'is_split': invoice.payment_type == 'SPLIT',
        'banks': scoped_banks(request.user).order_by('name'), 'ewallets': scoped_wallets(request.user).order_by('name'),
        'existing': ClosedShiftPaymentCorrection.objects.filter(invoice=invoice).first(),
    })


@login_required
@any_permission_required('invoicing.view_invoice')
def get_product_by_barcode(request):
    try:
        barcode = request.GET.get('barcode', '').strip()
        warehouse_id = request.GET.get('warehouse_id')
        if not barcode:
            return JsonResponse({'found': False})
            
        product = None
        selected_uom_id = 'base'
        
        # 1-3. product barcode -> unit barcode -> extra barcode (inventory.barcodes)
        from apps.tenant.inventory.barcodes import find_by_barcode
        product, puom = find_by_barcode(barcode)
        if puom is not None:
            selected_uom_id = puom.id

        # 3. If barcode is numeric, fallback to matching by product ID
        if not product and barcode.isdigit():
            try:
                product = Product.objects.prefetch_related('uoms__uom').filter(id=int(barcode), is_active=True).first()
            except (ValueError, TypeError):
                pass

        if not product:
            return JsonResponse({'found': False})

        uoms = [{'id': 'base', 'name': product.get_unit_display(), 'factor': 1.0}]
        for puom in product.uoms.all():
            uoms.append({
                'id': puom.id,
                'unit_id': puom.uom_id,
                'name': puom.uom.name,
                'factor': float(puom.conversion_factor or 1.0)
            })
            
        from apps.tenant.inventory.availability import available_qty, negative_allowed
        current_branch = get_branch_scope(request)
        current_warehouse = None
        if warehouse_id and str(warehouse_id).isdigit():
            current_warehouse = _scope_by_allowed_branches(
                Warehouse.objects.filter(id=int(warehouse_id), is_active=True, is_damaged=False), request
            ).first()

        # Multi-Tier Pricing (Customer -> Sector -> General Price List -> Branch / Product Price), for the branch
        # that sells: the warehouse's (an admin who sees every branch has no branch of his own here)
        price_branch = (current_warehouse.branch if current_warehouse and current_warehouse.branch_id
                        else current_branch)
        partner_id = request.GET.get('partner_id')
        qty_str = request.GET.get('quantity', request.GET.get('qty', '1'))
        partner = None
        if partner_id:
            try:
                partner = Partner.objects.select_related('sector').get(id=partner_id)
            except (Partner.DoesNotExist, ValueError):
                partner = None

        try:
            req_qty = Decimal(str(qty_str or 1))
        except (InvalidOperation, ValueError):
            req_qty = Decimal('1')

        from apps.tenant.pricing.services import PricingEngineService
        selected_puom = None
        if selected_uom_id != 'base':
            selected_puom = next((u for u in product.uoms.all() if u.id == selected_uom_id), None)
        pricing_info = PricingEngineService.get_effective_price(
            product=product,
            partner=partner,
            branch=price_branch,
            uom=selected_puom,
            quantity=req_qty,
            price_per_uom=True,
        )
        unit_price = Decimal(str(pricing_info.get('unit_price', pricing_info['price']) or 0))
        uom_factor = Decimal(str(pricing_info.get('uom_factor', 1) or 1))
        # `sale_price` stays per BASE unit (POS JS multiplies by the uom factor);
        # `unit_price` is the price of one selected uom.
        base_unit_price = Decimal(str(pricing_info.get('base_unit_price', unit_price / uom_factor)))
            
        return JsonResponse({
            'found': True,
            'product': {
                'id': product.id,
                'name': product.name,
                'barcode': product.barcode or '',
                'product_type': product.product_type,
                'sale_price': str(base_unit_price),
                'unit_price': str(unit_price),
                'uom_factor': str(uom_factor),
                'original_sale_price': str(pricing_info['original_price'] / uom_factor if pricing_info.get('price_is_per_uom') else pricing_info['original_price']),
                'pricing_tier': pricing_info['tier'],
                'pricing_tier_display': pricing_info['tier_display'],
                'pricing_badge_text': pricing_info['badge_text'],
                'pricing_badge_color': pricing_info['badge_color'],
                'tax_rate': str(product.add_rate),                 # display; the invoice's are the engine's
                # the one stock rule (inventory.availability): expired batches can't be sold
                'available_stock': str(available_qty(product, current_warehouse) if current_warehouse else Decimal('0')),
                'allow_negative_stock': negative_allowed(product),
                'uoms': uoms,
                'selected_uom_id': selected_uom_id
            }
        })
    except Exception as e:
        return JsonResponse({'found': False, 'error': str(e)})

@login_required
@any_permission_required('invoicing.view_invoice', 'maintenance.view_maintenanceticket',
                         'maintenance.add_maintenanceticket', 'maintenance.change_maintenanceticket')
def get_available_serials(request):
    """API: Returns all unsold SerialItems for a given product & warehouse."""
    from apps.tenant.inventory.models import SerialItem
    product_id = request.GET.get('product_id')
    warehouse_id = request.GET.get('warehouse_id')
    if not product_id:
        return JsonResponse({'serials': []})
    qs = SerialItem.objects.filter(product_id=product_id, is_sold=False)
    if warehouse_id:
        qs = qs.filter(warehouse_id=warehouse_id)
    serials = [
        {
            'id': s.id,
            'serial_number': s.serial_number,
            'imei_1': s.imei_1,
            'imei_2': s.imei_2,
            'display_label': s.imei_1 or s.serial_number or f"رقم {s.id}",
            'condition': s.get_condition_display(),
            'storage': s.storage or '',
            'ram': s.ram or '',
            'actual_cost': str(s.actual_cost),
        }
        for s in qs
    ]
    return JsonResponse({'serials': serials})

class _SaleAbort(Exception):
    """Raised inside complete_sale's atomic block so every partial write is rolled back."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _resolve_money_account(model, obj_id, branch, label):
    """A treasury / bank account / e-wallet id from a request: it must exist, be linked to an active ledger account
    and — for a treasury (the only branch-bound box; banks and wallets are company-wide) — belong to ``branch``. (Who may
    pay out of the company's: accounting.money_access.)
    Returns its pk (None for no id); else ValidationError with a clear message."""
    from django.core.exceptions import ValidationError
    if obj_id in (None, '', 0, '0'):
        return None
    try:
        pk = int(obj_id)
    except (TypeError, ValueError):
        raise ValidationError(f'{label} غير صالح.')
    obj = model.objects.select_related('account').filter(pk=pk).first()
    if obj is None:
        raise ValidationError(f'{label} المحدد مش موجود.')
    if obj.account_id is None or not obj.account.is_active:
        raise ValidationError(f'{label} «{obj}» مش نشط أو مش مربوط بحساب.')
    if getattr(obj, 'branch_id', None) and branch is not None and obj.branch_id != branch.id:
        raise ValidationError(f'{label} «{obj}» تبع فرع تاني.')
    return obj.pk


def _to_decimal(value, field_label, default='0'):
    from decimal import InvalidOperation as _InvalidOperation
    try:
        if value is None or value == '':
            value = default
        d = Decimal(str(value))
    except (_InvalidOperation, ValueError, TypeError):
        raise _SaleAbort(f'قيمة غير صالحة في الحقل ({field_label}).')
    if not d.is_finite():
        raise _SaleAbort(f'قيمة غير صالحة في الحقل ({field_label}).')
    return d


def _sale_json_response(confirmed_invoice, deduplicated=False):
    return JsonResponse({
        'success': True,
        'deduplicated': deduplicated,
        'invoice_number': confirmed_invoice.invoice_number,
        'invoice_id': confirmed_invoice.id,
        'total_amount': str(money(Decimal(str(confirmed_invoice.total_amount)))),
        'rounding_amount': str(confirmed_invoice.rounding_amount or Decimal('0')),
        'paid_cash': str(confirmed_invoice.paid_cash or Decimal('0')),
        'partner_id': confirmed_invoice.partner_id if confirmed_invoice.partner else None,
        'partner_name': confirmed_invoice.partner.name if confirmed_invoice.partner else 'عميل نقدي',
    })


@login_required
@custom_permission_required('invoicing.add_invoice', redirect_url='core:main_screen')
def complete_sale(request):
    """
    POS checkout. Creates and posts a SALE invoice.

    Security: prices, taxes and totals are computed server-side; the client may only
    override the unit price for open-price / editable products and never below the
    minimum sale price. Payment breakdown is reconciled against the server total.
    """
    if request.method != 'POST':
        return JsonResponse({'success': False})

    from django.db import transaction
    from apps.tenant.core.idempotency import run_idempotent
    from apps.tenant.services.invoice_service import confirm_invoice
    from apps.tenant.inventory.models import ProductUoM, SerialItem

    try:
        try:
            data = json.loads(request.body)
        except (ValueError, TypeError):
            raise _SaleAbort('بيانات الطلب غير صالحة.')
        if not isinstance(data, dict):
            raise _SaleAbort('بيانات الطلب غير صالحة.')

        raw_idem_key = data.get('idempotency_key') or request.headers.get('X-Idempotency-Key')
        cart = data.get('cart', []) or []
        payment_type = data.get('payment_type', 'CASH')
        warehouse_id = data.get('warehouse_id')
        branch_id = data.get('branch_id')
        treasury_id = data.get('treasury_id')
        ewallet_id = data.get('ewallet_id')
        bank_account_id = data.get('bank_account_id')
        partner_id = data.get('partner_id')
        # «تاريخ الاستحقاق» of a credit sale: typed by the cashier -> kept; empty -> the customer's terms
        pos_due_date = None
        if data.get('due_date') and payment_type in (Invoice.CREDIT, Invoice.SPLIT):
            try:
                pos_due_date = parse_date(str(data.get('due_date')).strip())
            except ValueError:
                pos_due_date = None
            if pos_due_date is None:
                raise _SaleAbort('تاريخ الاستحقاق غير صالح — اكتبه كده: 2026-12-31.')
            if pos_due_date < timezone.localdate():
                raise _SaleAbort('تاريخ الاستحقاق قبل تاريخ الفاتورة.')

        # This endpoint ONLY creates SALE invoices. Returns must go through the
        # return from the original invoice (process_invoice_return).
        invoice_type = data.get('invoice_type', 'SALE') or 'SALE'
        if invoice_type != Invoice.SALE:
            raise _SaleAbort(
                'لا يمكن تسجيل مرتجع من شاشة البيع مباشرة. يرجى استخدام شاشة مرتجع المبيعات '
                '(من الفاتورة الأصلية أو مرتجع بدون فاتورة).'
            )

        valid_payment_types = {c[0] for c in Invoice.PAYMENT_TYPE_CHOICES}
        if payment_type not in valid_payment_types:
            raise _SaleAbort('طريقة دفع غير معروفة.')

        if not cart or not isinstance(cart, list):
            raise _SaleAbort('السلة فارغة. يرجى إضافة منتجات أولاً.')

        if not warehouse_id:
            raise _SaleAbort('يجب اختيار مستودع لإتمام عملية البيع', status=200)

        is_admin = is_admin_user(request.user)
        can_override_discount = is_admin or request.user.has_perm('invoicing.change_invoice')
        setting = SystemSetting.get_settings()
        allow_price_edit_setting = bool(getattr(setting, 'allow_pos_price_modification', False))
        # Allowed deviation (±%) from the server price when a non-admin edits a price
        # (0 = no limit). Open-price / service products are exempt.
        try:
            price_margin_pct = Decimal(str(getattr(setting, 'pos_price_margin_percent', 0) or 0))
        except (InvalidOperation, ValueError, TypeError):
            price_margin_pct = Decimal('0')
        try:
            large_amount_threshold = Decimal(str(getattr(setting, 'large_amount_requires_customer', 0) or 0))
        except (InvalidOperation, ValueError, TypeError):
            large_amount_threshold = Decimal('0')
        # Discount cap for non-admins (admins are exempt). Applies to the
        # header discount and to each line's total effective discount (the POS
        # sends line discount combined with the invoice discount).
        max_discount_pct = max_discount_pct_for(request.user, setting)
        # Float rounding from the browser (values sent with 4 decimals).
        discount_tolerance = DISCOUNT_CAP_TOLERANCE

        def _execute_sale(idem_key):
            with transaction.atomic():
                branch = Branch.objects.filter(id=branch_id).first() if branch_id else None
                if not branch:
                    raise _SaleAbort('الفرع المحدد غير موجود.')
                user_branch = get_working_branch(request)
                if not is_admin and is_branch_unassigned(request):
                    raise _SaleAbort(BRANCH_UNASSIGNED_MESSAGE, status=403)
                if not is_admin and user_branch and branch.id != user_branch.id:
                    raise _SaleAbort('لا يمكنك البيع على فرع غير الفرع المرتبط بحسابك.', status=403)

                warehouse = Warehouse.objects.filter(id=warehouse_id, is_active=True).first()
                if not warehouse:
                    raise _SaleAbort('المستودع المحدد غير صالح أو غير نشط', status=200)
                if warehouse.is_damaged:
                    raise _SaleAbort('مينفعش البيع من مخزن التوالف.', status=200)
                from apps.tenant.inventory.models import van_warehouse_ids
                if warehouse.pk in van_warehouse_ids():
                    raise _SaleAbort('ده مخزن عربية مندوب — البيع منه من تطبيق المندوب بس.', status=200)
                if warehouse.branch_id and warehouse.branch_id != branch.id:
                    raise _SaleAbort('المستودع المختار لا يتبع الفرع الحالي', status=200)

                if partner_id:
                    partner = Partner.objects.filter(id=partner_id).first()
                    if not partner:
                        raise _SaleAbort('العميل المحدد غير موجود.')
                else:
                    partner = Partner.cash_customer()

                # locked: a close happening now waits for this sale (or this sale sees the shift closed)
                open_session = (POSSession.objects.select_for_update(of=('self',))
                                .filter(user=request.user, status=POSSession.OPEN).first())
                if not open_session:
                    raise _SaleAbort('يجب فتح وردية أولاً قبل الدخول لنقطة البيع أو إجراء أي عملية بيع.')
                # A sale always belongs to the open shift's branch (cash → that branch's treasury).
                if open_session.branch_id and branch.id != open_session.branch_id:
                    raise _SaleAbort('الفرع المرسل لا يطابق فرع الوردية المفتوحة. أعد تحميل نقطة البيع.', status=409)

                # Cash of a shift sale always lands in the shift's drawer (one drawer = one
                # cashier; the closing count reconciles exactly that treasury).
                nonlocal treasury_id, bank_account_id, ewallet_id
                if open_session.treasury_id:
                    treasury_id = open_session.treasury_id
                # Payment defaults of the sale's branch (= the open shift's branch).
                branch_defaults = get_pos_defaults(branch)
                if not treasury_id and branch_defaults['treasury'] is not None:
                    treasury_id = branch_defaults['treasury'].id

                payments = data.get('payments', {}) or {}
                if not isinstance(payments, dict):
                    payments = {}

                # Client-declared split amounts (validated against the server total later)
                if payment_type == 'SPLIT':
                    cl_cash = money(_to_decimal(payments.get('cash', 0), 'نقدي'))
                    cl_card = money(_to_decimal(payments.get('card', 0), 'بطاقة'))
                    cl_ewallet = money(_to_decimal(payments.get('ewallet', 0), 'محفظة'))
                    cl_bank = money(_to_decimal(payments.get('bank', 0), 'تحويل بنكي'))
                    cl_credit = money(_to_decimal(payments.get('credit', 0), 'آجل'))
                    if min(cl_cash, cl_card, cl_ewallet, cl_bank, cl_credit) < 0:
                        raise _SaleAbort('مبالغ الدفع لا يمكن أن تكون سالبة.')
                else:
                    cl_cash = cl_card = cl_ewallet = cl_bank = cl_credit = Decimal('0')

                has_credit = payment_type == 'CREDIT' or cl_credit > 0
                if has_credit:
                    if not partner_id:
                        raise _SaleAbort('يجب اختيار عميل لتسجيل بيع آجل.')
                    if is_generic_cash_customer(partner):
                        raise _SaleAbort('لا يمكن تسجيل بيع آجل لـ (عميل نقدي). يرجى اختيار أو إضافة حساب العميل أولاً.')

                visa_bank_account_id = payments.get('visa_bank_id') if payment_type == 'SPLIT' else None
                insta_bank_account_id = payments.get('insta_bank_id') if payment_type == 'SPLIT' else None

                if payment_type == 'CARD' or cl_card > 0:
                    if visa_bank_account_id:
                        bank_account_id = visa_bank_account_id
                    elif not bank_account_id:
                        default_visa = branch_defaults['bank_account']
                        if default_visa:
                            bank_account_id = default_visa.id
                    if not bank_account_id:
                        raise _SaleAbort('يجب اختيار ماكينة الفيزا من القائمة العلوية أو تحديدها في الإعدادات.')

                if payment_type == 'BANK_TRANSFER' or cl_bank > 0:
                    if not insta_bank_account_id:
                        default_insta = branch_defaults['instapay_account'] or branch_defaults['bank_account']
                        if default_insta:
                            insta_bank_account_id = default_insta.id
                    if not insta_bank_account_id and payment_type == 'BANK_TRANSFER':
                        insta_bank_account_id = bank_account_id
                    if not insta_bank_account_id and cl_bank > 0:
                        raise _SaleAbort('يجب اختيار حساب إنستاباي / التحويل البنكي من القائمة العلوية أو تحديده في الإعدادات.')

                from django.core.exceptions import ValidationError as _VE
                from apps.tenant.accounting.models import BankAccount, EWallet, Treasury
                try:
                    treasury_id = (open_session.treasury_id if open_session.treasury_id else
                                   _resolve_money_account(Treasury, treasury_id, branch, 'الخزنة'))
                    bank_account_id = _resolve_money_account(BankAccount, bank_account_id, branch, 'حساب الفيزا / البنك')
                    insta_bank_account_id = _resolve_money_account(BankAccount, insta_bank_account_id, branch,
                                                                   'حساب إنستاباي / التحويل البنكي')
                    ewallet_id = _resolve_money_account(EWallet, ewallet_id, branch, 'المحفظة')
                except _VE as e:
                    raise _SaleAbort(' '.join(e.messages))

                notes = str(data.get('notes', '') or '')

                discount_percentage = _to_decimal(data.get('discount_percentage', 0), 'نسبة الخصم')
                reason_above = reasons.discount_threshold()
                if discount_percentage < 0 or discount_percentage > 100:
                    raise _SaleAbort('نسبة الخصم يجب أن تكون بين 0 و 100.')
                if max_discount_pct is not None and discount_percentage > max_discount_pct + discount_tolerance:
                    raise _SaleAbort(
                        f'نسبة خصم الفاتورة ({discount_percentage:.2f}%) تتجاوز الحد الأقصى المسموح ({max_discount_pct:.2f}%). '
                        'يتطلب ذلك صلاحية مدير.', status=403
                    )

                # Totals are recomputed from lines by recalculate_totals(); start from zero.
                invoice = Invoice.objects.create(
                    source=Invoice.SOURCE_POS,                # the POS (= the shop's sale): never a bonus
                    invoice_type=Invoice.SALE,
                    branch=branch,
                    warehouse=warehouse,
                    partner=partner,
                    date=timezone.localdate(),
                    payment_type=payment_type,
                    treasury_id=treasury_id if treasury_id else None,
                    ewallet_id=ewallet_id if ewallet_id else None,
                    bank_account_id=bank_account_id if bank_account_id else None,
                    insta_bank_account_id=insta_bank_account_id if insta_bank_account_id else None,
                    status=Invoice.DRAFT,
                    cashier=request.user,
                    pos_session=open_session,
                    discount_percentage=discount_percentage,
                    notes=notes,
                    sales_rep=_rep_for_user(request.user),   # a sales rep's sales count for his commission
                    idempotency_key=idem_key,
                    due_date=pos_due_date,
                )

                used_serial_ids = set()
                line_count = 0
                vat_switch = {}                          # line pk → the cashier's «ضريبة» switch
                # every product of the cart in ONE query (was one query per cart line)
                cart_products = Product.objects.in_bulk(
                    [int(i.get('product_id')) for i in cart
                     if isinstance(i, dict) and str(i.get('product_id') or '').isdigit()])
                for item in cart:
                    if not isinstance(item, dict):
                        continue
                    pid = item.get('product_id')
                    if not pid:
                        continue
                    try:
                        product = cart_products[int(pid)]
                    except (KeyError, ValueError, TypeError):
                        raise _SaleAbort(
                            f'الصنف برقم ({pid}) غير موجود في قاعدة البيانات أو تم حذفه. يرجى مراجعة الأصناف بالسلة.',
                            status=200,
                        )
                    if not product.is_active:
                        raise _SaleAbort(f'الصنف "{product.name}" غير نشط.')

                    quantity = _to_decimal(item.get('quantity'), f'الكمية - {product.name}')
                    if quantity <= 0:
                        raise _SaleAbort(f'الكمية للصنف "{product.name}" يجب أن تكون أكبر من صفر.')

                    uom_id = item.get('uom_id')
                    puom = None
                    if uom_id not in (None, '', 'base'):
                        try:
                            puom = ProductUoM.objects.select_related('uom').get(id=int(uom_id), product=product)
                        except (ProductUoM.DoesNotExist, ValueError, TypeError):
                            raise _SaleAbort(f'وحدة القياس المحددة غير صالحة للصنف "{product.name}".')
                        if puom.is_base:
                            puom = None

                    # --- Server-side pricing ---
                    server_price, min_price = unit_price_for(product, puom, partner, branch, quantity)
                    unit_price = server_price
                    client_price_raw = item.get('unit_price')
                    can_edit_price = (
                        product.is_open_price
                        or product.product_type == 'SERVICE'
                        or allow_price_edit_setting
                        or is_admin
                    )
                    if client_price_raw not in (None, ''):
                        client_price = _to_decimal(client_price_raw, f'السعر - {product.name}')
                        if client_price < 0:
                            raise _SaleAbort(f'سعر الصنف "{product.name}" لا يمكن أن يكون سالباً.')
                        if can_edit_price:
                            price_is_free = product.is_open_price or product.product_type == 'SERVICE'
                            if (not is_admin and not price_is_free and price_margin_pct > 0
                                    and server_price > 0 and client_price != server_price):
                                deviation_pct = (abs(client_price - server_price) / server_price) * Decimal('100')
                                if deviation_pct > price_margin_pct + Decimal('0.01'):
                                    low = server_price * (Decimal('1') - price_margin_pct / Decimal('100'))
                                    high = server_price * (Decimal('1') + price_margin_pct / Decimal('100'))
                                    raise _SaleAbort(
                                        f'سعر الصنف "{product.name}" ({client_price:.2f}) خارج هامش التعديل المسموح '
                                        f'(±{price_margin_pct:.2f}% من {server_price:.2f}: بين {low:.2f} و {high:.2f}). '
                                        'يتطلب ذلك صلاحية مدير.', status=403
                                    )
                            unit_price = client_price
                    below_min_ok = request.user.has_perm('inventory.sell_below_min_price')
                    if min_price > 0 and unit_price < min_price and not below_min_ok:
                        raise _SaleAbort(
                            f'سعر الصنف "{product.name}" ({unit_price:.2f}) أقل من أدنى سعر بيع مسموح ({min_price:.2f}).'
                        )

                    discount_pct = _to_decimal(item.get('discount_percent', 0), f'الخصم - {product.name}')
                    if discount_pct < 0 or discount_pct > 100:
                        raise _SaleAbort(f'نسبة الخصم للصنف "{product.name}" يجب أن تكون بين 0 و 100.')
                    if max_discount_pct is not None and discount_pct > max_discount_pct + discount_tolerance:
                        raise _SaleAbort(
                            f'الخصم على الصنف "{product.name}" ({discount_pct:.2f}%) يتجاوز الحد الأقصى المسموح ({max_discount_pct:.2f}%). '
                            'يتطلب ذلك صلاحية مدير.', status=403
                        )
                    discount_reason = None
                    if reasons.discount_needs_reason(discount_pct, reason_above):    # أسباب الحركات
                        try:
                            discount_reason = reasons.required(
                                reasons.DISCOUNT, item.get('discount_reason_id'),
                                f'سبب خصم "{product.name}" ({discount_pct:.2f}%)')
                        except ValidationError as e:
                            raise _SaleAbort(e.messages[0])
                    if discount_pct > 0 and not can_override_discount and min_price > 0 and not below_min_ok:
                        net_unit = unit_price * (Decimal('1') - discount_pct / Decimal('100'))
                        if net_unit < min_price:
                            raise _SaleAbort(
                                f'الخصم على الصنف "{product.name}" ينزل بالسعر ({net_unit:.2f}) عن أدنى سعر بيع ({min_price:.2f}). '
                                'يتطلب ذلك صلاحية مدير.'
                            )

                    # Taxes: the engine's (line_taxes below); the cashier's «ضريبة» switch may only take them off
                    # the cashier's «ضريبة» switch for this line (read by apply_invoice_taxes); no «تُخصم» at the POS
                    vat_on = _to_decimal(item.get('tax_rate', 0), 'الضريبة') > 0

                    # --- Serial validation ---
                    serial_item = None
                    if product.product_type == 'SERIALIZED':
                        serial_item_id = item.get('serial_item_id')
                        if not serial_item_id:
                            raise _SaleAbort(f'يجب تحديد السيريال/IMEI للصنف "{product.name}".')
                        if quantity != 1:
                            raise _SaleAbort(f'الصنف "{product.name}" مسلسل؛ الكمية لكل سطر يجب أن تكون 1.')
                        try:
                            serial_item = SerialItem.objects.select_for_update(of=('self',)).get(
                                id=int(serial_item_id), product=product, is_sold=False, warehouse=warehouse,
                            )
                        except (SerialItem.DoesNotExist, ValueError, TypeError):
                            raise _SaleAbort(
                                f'السيريال المحدد للصنف "{product.name}" غير متاح أو تم بيعه مسبقاً.', status=200
                            )
                        if serial_item.id in used_serial_ids:
                            raise _SaleAbort(f'السيريال نفسه مكرر في السلة للصنف "{product.name}".')
                        used_serial_ids.add(serial_item.id)

                    created = InvoiceLine.objects.create(
                        invoice=invoice,
                        product=product,
                        serial_item=serial_item,
                        quantity=quantity,
                        unit_price=unit_price,
                        list_price=server_price,
                        discount_pct=discount_pct,
                        discount_reason=discount_reason,
                        uom=puom,
                    )
                    vat_switch[created.pk] = vat_on
                    line_count += 1

                if line_count == 0:
                    raise _SaleAbort('السلة فارغة. يرجى إضافة منتجات أولاً.')

                # --- Server-side taxes (the engine) and totals ---
                from .line_taxes import apply_invoice_taxes
                apply_invoice_taxes(invoice, pos_choice=lambda line: vat_switch.get(line.pk, False))
                total = invoice.total_amount             # money: the sum of 2-place lines, nothing to round

                if large_amount_threshold > 0 and total >= large_amount_threshold and is_generic_cash_customer(partner):
                    raise _SaleAbort(
                        f'إجمالي الفاتورة ({total:.2f}) يساوي أو يتجاوز {large_amount_threshold:.2f}: '
                        'يجب اختيار عميل مسجل (غير العميل النقدي) لإتمام هذه العملية.'
                    )

                # Cash rounding (SystemSetting.pos_cash_rounding): only the cash part is rounded.
                # The invoice total stays exact; the difference is posted to 5115.
                rounding_amount = Decimal('0')
                paid = {'paid_cash': Decimal('0'), 'paid_card': Decimal('0'), 'paid_ewallet': Decimal('0'),
                        'paid_bank': Decimal('0'), 'paid_credit': Decimal('0')}
                if payment_type == 'SPLIT':
                    non_cash = cl_card + cl_ewallet + cl_bank + cl_credit
                    if non_cash > total:
                        raise _SaleAbort(
                            f'مجموع المبالغ غير النقدية ({non_cash:.2f}) يتجاوز إجمالي الفاتورة ({total:.2f}).'
                        )
                    exact_cash_due = max(Decimal('0'), total - non_cash)
                    cash_due = round_cash(exact_cash_due) if exact_cash_due > 0 else exact_cash_due
                    rounding_amount = cash_due - exact_cash_due
                    if cl_cash < cash_due:
                        raise _SaleAbort(
                            f'المبالغ المدفوعة ({(cl_cash + non_cash):.2f}) أقل من إجمالي الفاتورة ({total:.2f}).'
                        )
                    # Cash overpayment is change returned to the customer: only the due part is recorded.
                    paid.update(paid_cash=cash_due, paid_card=cl_card, paid_ewallet=cl_ewallet,
                                paid_bank=cl_bank, paid_credit=cl_credit)
                else:
                    field = {
                        'CASH': 'paid_cash', 'CARD': 'paid_card', 'EWALLET': 'paid_ewallet',
                        'BANK_TRANSFER': 'paid_bank', 'CREDIT': 'paid_credit',
                    }[payment_type]
                    amount_due = total
                    if payment_type == 'CASH':
                        amount_due = round_cash(total)
                        rounding_amount = amount_due - total
                    if payment_type == 'CASH' and data.get('cash_received') not in (None, ''):
                        cash_received = money(_to_decimal(data.get('cash_received'), 'المبلغ المستلم'))
                        if cash_received < amount_due:
                            raise _SaleAbort(
                                f'المبلغ المستلم ({cash_received:.2f}) أقل من المبلغ المطلوب ({amount_due:.2f}).'
                            )
                    paid[field] = amount_due
                for k, v in paid.items():
                    setattr(invoice, k, v)
                invoice.rounding_amount = money(rounding_amount)
                invoice.save(update_fields=list(paid.keys()) + ['rounding_amount', 'updated_at'])

                return confirm_invoice(invoice.id, user=request.user)

        confirmed_invoice, deduplicated = run_idempotent(
            Invoice, raw_idem_key, _execute_sale, select_related=('partner',)
        )
        return _sale_json_response(confirmed_invoice, deduplicated=deduplicated)
    except _SaleAbort as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=e.status)
    except ValidationError as e:
        return JsonResponse({'success': False, 'error': ' '.join(e.messages)})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})

def tafqeet_arabic(number):
    try:
        from decimal import Decimal
        num = Decimal(str(number))
        integer_part = int(num)
        fraction_part = int(round((num - integer_part) * 100))

        ones = ["", "واحد", "اثنان", "ثلاثة", "أربعة", "خمسة", "ستة", "سبعة", "ثمانية", "تسعة"]
        tens = ["", "عشرة", "عشرون", "ثلاثون", "أربعون", "خمسون", "ستون", "سبعون", "ثمانون", "تسعون"]
        teens = ["عشرة", "أحد عشر", "اثنا عشر", "ثلاثة عشر", "أربعة عشر", "خمسة عشر", "ستة عشر", "سبعة عشر", "ثمانية عشر", "تسعة عشر"]
        hundreds = ["", "مائة", "مائتان", "ثلاثمائة", "أربعمائة", "خمسمائة", "ستمائة", "سبعمائة", "ثمانمائة", "تسعمائة"]

        def convert_chunk(n):
            c_res = []
            h = n // 100
            rem = n % 100
            if h > 0:
                c_res.append(hundreds[h])
            if 10 <= rem <= 19:
                c_res.append(teens[rem - 10])
            else:
                t = rem // 10
                o = rem % 10
                if o > 0 and t > 0:
                    c_res.append(f"{ones[o]} و{tens[t]}")
                elif o > 0:
                    c_res.append(ones[o])
                elif t > 0:
                    c_res.append(tens[t])
            return " و".join(c_res)

        if integer_part == 0:
            words = "صفر"
        else:
            chunks = []
            millions = (integer_part // 1000000) % 1000
            thousands = (integer_part // 1000) % 1000
            rem_units = integer_part % 1000

            if millions > 0:
                if millions == 1:
                    chunks.append("مليون")
                elif millions == 2:
                    chunks.append("مليونان")
                elif 3 <= millions <= 10:
                    chunks.append(f"{convert_chunk(millions)} ملايين")
                else:
                    chunks.append(f"{convert_chunk(millions)} مليون")

            if thousands > 0:
                if thousands == 1:
                    chunks.append("ألف")
                elif thousands == 2:
                    chunks.append("ألفان")
                elif 3 <= thousands <= 10:
                    chunks.append(f"{convert_chunk(thousands)} آلاف")
                else:
                    chunks.append(f"{convert_chunk(thousands)} ألف")

            if rem_units > 0:
                chunks.append(convert_chunk(rem_units))

            words = " و".join(chunks)

        res = f"فقط {words} جنيهاً مصرياً"
        if fraction_part > 0:
            res += f" و{convert_chunk(fraction_part)} قرشاً"
        res += " لا غير"
        return res
    except Exception:
        return ""


@login_required
@any_permission_required('invoicing.view_invoice', 'invoicing.use_rep_app', json=False)
def receipt_view(request, invoice_id):
    qs = _scope_by_allowed_branches(Invoice.objects.all(), request)
    if not (is_admin_user(request.user) or request.user.has_perm('invoicing.view_invoice')):
        # the rep app only: his own invoices (checked before the invoice is looked up)
        from apps.tenant.invoicing.rep_services import rep_for_user
        rep = rep_for_user(request.user)
        qs = qs.filter(sales_rep=rep) if rep is not None else qs.none()
    invoice = get_object_or_404(
        qs
        .select_related('partner', 'branch', 'cashier').prefetch_related('lines__product', 'lines__uom__uom',
                                                                         'lines__promotion'),
        id=invoice_id
    )
    from apps.tenant.core.models import SystemSetting
    system_settings = None
    try:
        system_settings = SystemSetting.get_settings()
    except Exception:
        logger.exception('receipt: the system settings could not be read — printing with the defaults')

    # Default paper width: SystemSetting.receipt_paper_width (58 / 80 mm).
    default_size = f"{getattr(system_settings, 'receipt_paper_width', '80') or '80'}mm"
    if default_size not in ('58mm', '80mm'):
        default_size = '80mm'
    paper_size = (request.GET.get('size') or default_size).strip().lower()
    if paper_size not in ['80mm', '58mm', 'a4', 'a5']:
        paper_size = default_size

    store_name = ""
    tax_id = ""
    cr_number = ""
    receipt_footer = ""
    store_phone = ""
    store_address = ""
    company_logo_url = ""
    show_branch_info = True

    if system_settings:
        show_branch_info = bool(getattr(system_settings, 'show_branch_info_on_receipt', True))
        logo = getattr(system_settings, 'company_logo', None)
        if logo:
            try:
                company_logo_url = logo.url
            except Exception:
                company_logo_url = ""
        store_name = system_settings.store_name or getattr(system_settings, "company_name", "") or ""
        tax_id = system_settings.tax_number or ""
        cr_number = getattr(system_settings, 'commercial_register', '') or ""
        receipt_footer = system_settings.receipt_footer or ""
        # The store's own phone / address (Settings) win over the branch's
        store_phone = (getattr(system_settings, 'store_phone', '') or '').strip()
        store_address = (getattr(system_settings, 'store_address', '') or '').strip()

    if not store_name and hasattr(request, 'tenant'):
        store_name = request.tenant.name

    if invoice.branch and show_branch_info:
        if not store_phone and invoice.branch.phone:
            store_phone = invoice.branch.phone
        if not store_address and invoice.branch.address:
            store_address = invoice.branch.address

    amount_in_words = tafqeet_arabic(invoice.total_amount)
    rounding_amount = Decimal(str(invoice.rounding_amount or 0))
    cash_after_rounding = None
    if rounding_amount != 0:
        if invoice.payment_type == Invoice.CASH:
            cash_after_rounding = money(Decimal(str(invoice.total_amount)) + rounding_amount)
        else:
            cash_after_rounding = invoice.paid_cash

    # Document wording by type (a return must not print as a sales invoice)
    doc = RECEIPT_TITLES.get(invoice.invoice_type, RECEIPT_TITLES[Invoice.SALE])
    is_return = invoice.invoice_type in (Invoice.RETURN_SALE, Invoice.RETURN_PURCHASE)

    return render(request, 'pos/receipt.html', {
        'doc': doc,
        'is_return': is_return,
        'company_logo_url': company_logo_url,
        'rounding_amount': rounding_amount,
        'cash_after_rounding': cash_after_rounding,
        'invoice': invoice,
        'paper_size': paper_size,
        'store_name': store_name,
        'tax_id': tax_id,
        'cr_number': cr_number,
        'receipt_footer': receipt_footer,
        'store_phone': store_phone,
        'store_address': store_address,
        'amount_in_words': amount_in_words,
        'system_settings': system_settings,
    })

RECEIPT_TITLES = {
    # short (tab / thermal), tax subtitle, badge, document type, party label
    'SALE': {'short': 'فاتورة مبيعات', 'tax': 'فاتورة مبيعات', 'badge': 'فاتورة مبيعات',
             'kind': 'فاتورة مبيعات نهائية معتمدة', 'party': 'بيانات العميل / المشتري'},
    'RETURN_SALE': {'short': 'مرتجع مبيعات', 'tax': 'إشعار دائن - مرتجع مبيعات', 'badge': 'مرتجع مبيعات',
                    'kind': 'مرتجع مبيعات (إشعار دائن) معتمد', 'party': 'بيانات العميل'},
    'PURCHASE': {'short': 'فاتورة مشتريات', 'tax': 'فاتورة مشتريات', 'badge': 'فاتورة مشتريات',
                 'kind': 'فاتورة مشتريات معتمدة', 'party': 'بيانات المورد'},
    'RETURN_PURCHASE': {'short': 'مرتجع مشتريات', 'tax': 'إشعار مدين - مرتجع مشتريات', 'badge': 'مرتجع مشتريات',
                        'kind': 'مرتجع مشتريات (إشعار مدين) معتمد', 'party': 'بيانات المورد'},
}


def return_branch_refusal(request, invoice):
    """Why ``invoice`` may not be returned here, or None: a return is made in the invoice's own branch — the
    branch of the user's open shift, else his working branch. (An admin may still do it, logged.)"""
    session = POSSession.objects.filter(user=request.user, status=POSSession.OPEN).select_related('branch').first()
    here = session.branch if session is not None and session.branch_id else get_working_branch(request)
    if here is None or invoice.branch_id == here.id:
        return None
    return f'الفاتورة دي من فرع «{invoice.branch}» — المرتجع من نفس الفرع بس.'


@login_required
@require_POST
def process_invoice_return(request, invoice_id):
    """Return items of a posted invoice — THE way to make a return: a sales return needs
    invoicing.add_sales_return, a purchase return invoicing.add_purchase_invoice."""
    kind = Invoice.objects.filter(id=invoice_id).values_list('invoice_type', flat=True).first()
    needed = 'invoicing.add_purchase_invoice' if kind == Invoice.PURCHASE else 'invoicing.add_sales_return'
    if not request.user.has_perm(needed):   # admins hold every permission
        return JsonResponse({'status': 'error', 'message': 'غير مصرح لك بإجراء هذه العملية.'}, status=403)

    try:
        data = json.loads(request.body)
        items = data.get('items', [])
        if not items:
            return JsonResponse({'status': 'error', 'message': 'لم يتم تحديد أصناف للإرجاع.'})
            
        original_invoice = get_object_or_404(Invoice, id=invoice_id, status=Invoice.POSTED)
        
        other_branch = return_branch_refusal(request, original_invoice)
        if other_branch and not is_admin_user(request.user):
            return JsonResponse({'status': 'error', 'message': other_branch}, status=403)
        if original_invoice.invoice_type not in [Invoice.SALE, Invoice.PURCHASE]:
            return JsonResponse({'status': 'error', 'message': 'لا يمكن إرجاع هذه الفاتورة.'})
        from .rep_shortage import is_shortage
        if is_shortage(original_invoice):
            return JsonResponse({'status': 'error', 'message': 'دي فاتورة عجز مندوب — بتترجع من «تصحيح فاتورة عجز».'})
            
        return_type = Invoice.RETURN_SALE if original_invoice.invoice_type == Invoice.SALE else Invoice.RETURN_PURCHASE
        return_reason = None
        if return_type == Invoice.RETURN_SALE:                       # a sale return says why (core.reasons)
            from django.core.exceptions import ValidationError as _NoReason   # a local import below shadows the name
            try:
                return_reason = reasons.required(reasons.RETURN, data.get('reason_id'))
            except _NoReason as e:
                return JsonResponse({'status': 'error', 'message': ' '.join(e.messages)})
        
        from django.db import transaction
        import datetime
        from apps.tenant.core.models import SystemSetting
        from apps.tenant.accounting.models import Treasury, BankAccount, EWallet
        from apps.tenant.invoicing.models import POSSession

        payment_type = data.get('payment_type') or original_invoice.payment_type
        treasury_id = data.get('treasury_id') or (original_invoice.treasury_id if original_invoice.treasury else None)
        bank_account_id = data.get('bank_account_id') or (original_invoice.bank_account_id if original_invoice.bank_account else None)
        insta_bank_account_id = data.get('insta_bank_account_id') or (original_invoice.insta_bank_account_id if getattr(original_invoice, 'insta_bank_account', None) else None)
        ewallet_id = data.get('ewallet_id') or (original_invoice.ewallet_id if original_invoice.ewallet else None)

        split_data = data.get('split_payments', {})
        req_cash = Decimal(str(split_data.get('cash', 0) or 0)) if payment_type == Invoice.SPLIT else (Decimal('1') if payment_type == Invoice.CASH else Decimal('0'))
        req_card = Decimal(str(split_data.get('card', 0) or 0)) if payment_type == Invoice.SPLIT else (Decimal('1') if payment_type == Invoice.CARD else Decimal('0'))
        req_ewallet = Decimal(str(split_data.get('ewallet', 0) or 0)) if payment_type == Invoice.SPLIT else (Decimal('1') if payment_type == Invoice.EWALLET else Decimal('0'))
        req_bank = Decimal(str(split_data.get('bank', 0) or 0)) if payment_type == Invoice.SPLIT else (Decimal('1') if payment_type == Invoice.BANK_TRANSFER else Decimal('0'))

        # The refund's boxes: the open shift's drawer (cash), else the one chosen, the original invoice's, or the
        # default of the invoice's branch — checked (exists, active, a treasury of that branch); never «any first».
        from django.core.exceptions import ValidationError as _VE
        refund_branch = original_invoice.branch if original_invoice.branch_id else None
        branch_defaults = get_pos_defaults(refund_branch)
        open_session = POSSession.objects.filter(user=request.user, status=POSSession.OPEN).first()
        # A return belongs to the shift open NOW (never re-opens the figures of the
        # original sale's shift, which may already be closed and counted).
        session_to_use = open_session

        def _box(model, chosen, default_key, label, needed):
            if not needed:
                return None
            default = branch_defaults.get(default_key)
            pk = _resolve_money_account(model, chosen or (default.pk if default else None), refund_branch, label)
            if pk is None:
                raise _VE(f'حدد {label} اللي هيترد منها المبلغ (أو اضبط الافتراضي للفرع «{refund_branch}»).')
            return pk

        try:
            if req_cash > 0 and open_session and open_session.treasury_id:
                treasury_id = open_session.treasury_id          # cash refunded during a shift: its drawer
            else:
                treasury_id = _box(Treasury, treasury_id, 'treasury', 'الخزنة', req_cash > 0)
                if treasury_id:
                    from apps.tenant.accounting.forms import scoped_treasuries
                    if not scoped_treasuries(request.user).filter(pk=treasury_id).exists():
                        raise _VE('الخزينة المختارة لا تتبع الفرع الحالي. اختر خزينة من خزائن الفرع لصرف النقدية.')
            bank_account_id = _box(BankAccount, bank_account_id, 'bank_account', 'حساب البنك',
                                   req_card > 0 or req_bank > 0)
            insta_bank_account_id = _resolve_money_account(BankAccount, insta_bank_account_id, refund_branch,
                                                           'حساب إنستاباي') if req_bank > 0 else None
            ewallet_id = _box(EWallet, ewallet_id, 'ewallet', 'المحفظة', req_ewallet > 0)
            if return_type == Invoice.RETURN_SALE:            # money out of the box: never the company's
                from apps.tenant.accounting.money_access import assert_can_pay_from
                for model, chosen in ((BankAccount, bank_account_id), (BankAccount, insta_bank_account_id),
                                      (EWallet, ewallet_id)):
                    assert_can_pay_from(request.user, model.objects.filter(pk=chosen).first() if chosen else None)
        except _VE as e:
            return JsonResponse({'status': 'error', 'message': ' '.join(e.messages)})

        # a purchase return may take the goods out of a damaged-goods warehouse of the invoice's branch (damaged goods
        # back to the supplier: Cr 1141 at their cost — the gap to the return's price on 5110 as ever)
        return_store = original_invoice.warehouse
        if return_type == Invoice.RETURN_PURCHASE and str(data.get('from_warehouse_id') or '').isdigit() \
                and int(data['from_warehouse_id']) != original_invoice.warehouse_id:
            from apps.tenant.inventory.models import damaged_warehouses_of
            return_store = damaged_warehouses_of(original_invoice.branch_id).filter(
                pk=int(data['from_warehouse_id'])).first()
            if return_store is None:
                return JsonResponse({'status': 'error', 'message':
                                     'المرتجع يطلع من مخزن الفاتورة أو من مخزن تالف لنفس الفرع بس.'})

        damaged_items = [it for it in items if it.get('condition') == 'DAMAGED']
        if damaged_items:
            from apps.tenant.core.modules import module_enabled
            if not module_enabled('damaged'):
                return JsonResponse({'status': 'error', 'message': 'وحدة «التالف والإعدام» مش مفعّلة — المرتجع سليم بس.'})
            if return_type != Invoice.RETURN_SALE:
                return JsonResponse({'status': 'error', 'message': '«تالف» للمرتجع من فاتورة بيع بس.'})
            rep = original_invoice.sales_rep
            on_van = rep is not None and rep.van_warehouse_id == original_invoice.warehouse_id
            from django.core.exceptions import ValidationError
            from apps.tenant.inventory.models import branch_damaged_warehouse
            try:
                target = None if on_van else branch_damaged_warehouse(original_invoice.branch_id)
            except ValidationError as e:
                return JsonResponse({'status': 'error', 'message': ' '.join(e.messages)})
            if not on_van and target is None:
                return JsonResponse({'status': 'error', 'message':
                    f'الفرع "{original_invoice.branch}" مالوش مخزن توالف — المرتجع التالف مش هيدخل المخزن العادي. '
                    'اعمل مخزن للفرع وعلّمه «مخزن توالف» من شاشة المخازن، أو رجّعه «سليم».'})

        with transaction.atomic():
            if session_to_use is not None:          # the shift still open — a close waits for this return
                from apps.tenant.invoicing.shift_services import lock_open_session
                lock_open_session(session_to_use)
            # Lock the original invoice so concurrent returns against it are serialized
            original_invoice = Invoice.objects.select_for_update(of=('self',)).get(id=original_invoice.id)
            if original_invoice.status != Invoice.POSTED:
                raise Exception('الفاتورة الأصلية لم تعد مرحّلة.')

            # Create Return Invoice
            return_invoice = Invoice.objects.create(
                source=original_invoice.source,               # a return takes the source of its invoice
                invoice_type=return_type,
                partner=original_invoice.partner,
                treasury_id=treasury_id,
                ewallet_id=ewallet_id,
                bank_account_id=bank_account_id,
                insta_bank_account_id=insta_bank_account_id,
                pos_machine=original_invoice.pos_machine,
                branch=original_invoice.branch,
                warehouse=return_store,
                date=timezone.localdate(),
                payment_type=payment_type,
                status=Invoice.DRAFT,
                cashier=request.user,
                parent_invoice=original_invoice,
                sales_rep=original_invoice.sales_rep,
                discount_percentage=original_invoice.discount_percentage,
                pos_session=session_to_use,
                return_reason=return_reason,
            )
            
            from .return_rules import add_return_line
            for item in items:
                line_id = item.get('line_id')
                return_qty = Decimal(str(item.get('quantity', 0)))
                
                if return_qty <= 0:
                    continue

                add_return_line(return_invoice, line_id, return_qty, item.get('condition'))   # the rep's returns too

            # the bonus the customer must give back with this return (added by itself; refused if he has it no more)
            if return_type == Invoice.RETURN_SALE:
                from .bonus import add_required_bonus_returns
                add_required_bonus_returns(return_invoice, customer_has_bonus=not data.get('customer_lacks_bonus'))

            # Recalculate Totals
            from .line_taxes import apply_invoice_taxes     # each line copies its original line's taxes
            apply_invoice_taxes(return_invoice)
            total_amount = return_invoice.total_amount

            # Set Paid Breakdown
            is_cash_partner = is_generic_cash_customer(original_invoice.partner)
            if payment_type == Invoice.SPLIT:
                paid_cash = money(split_data.get('cash', 0) or 0)
                paid_card = money(split_data.get('card', 0) or 0)
                paid_ewallet = money(split_data.get('ewallet', 0) or 0)
                paid_bank = money(split_data.get('bank', 0) or 0)
                paid_credit = money(split_data.get('credit', 0) or 0)
                
                total_split = paid_cash + paid_card + paid_ewallet + paid_bank + paid_credit
                if total_split != total_amount:
                    raise Exception(f'إجمالي مبالغ رد المرتجع ({total_split}) لا يساوي قيمة المرتجع ({total_amount}).')
                    
                if paid_credit > 0 and is_cash_partner:
                    raise Exception('لا يمكن رد جزء من المبلغ كـ (رصيد دائن / آجل) لعميل أو مورد نقدي.')

                return_invoice.paid_cash = paid_cash
                return_invoice.paid_card = paid_card
                return_invoice.paid_ewallet = paid_ewallet
                return_invoice.paid_bank = paid_bank
                return_invoice.paid_credit = paid_credit
            else:
                if payment_type == Invoice.CREDIT and is_cash_partner:
                    raise Exception('لا يمكن رد المبلغ كـ (رصيد دائن / آجل) لعميل أو مورد نقدي.')

                return_invoice.paid_cash = total_amount if payment_type == Invoice.CASH else Decimal('0')
                return_invoice.paid_card = total_amount if payment_type == Invoice.CARD else Decimal('0')
                return_invoice.paid_ewallet = total_amount if payment_type == Invoice.EWALLET else Decimal('0')
                return_invoice.paid_bank = total_amount if payment_type == Invoice.BANK_TRANSFER else Decimal('0')
                return_invoice.paid_credit = total_amount if payment_type == Invoice.CREDIT else Decimal('0')

            return_invoice.save(update_fields=['paid_cash', 'paid_card', 'paid_ewallet', 'paid_bank', 'paid_credit'])

            # Money (cash/card/wallet/bank) can't exceed what was really paid on the original
            # invoice: an unpaid credit sale is returned as credit (reduces the balance).
            from apps.tenant.invoicing.return_rules import money_part, money_refund_allowance
            requested_money = money_part(return_invoice)
            allowed_money = money_refund_allowance(original_invoice)
            if requested_money > allowed_money + Decimal('0.01'):
                who = 'العميل' if return_type == Invoice.RETURN_SALE else 'المورد'
                raise Exception(
                    f'لا يمكن رد {requested_money:,.2f} ج.م نقداً/إلكترونياً: المدفوع فعلياً على هذه الفاتورة '
                    f'والمتاح للرد هو {allowed_money:,.2f} ج.م فقط. '
                    f'رد الباقي ({requested_money - allowed_money:,.2f} ج.م) كرصيد دائن لـ{who} (آجل) '
                    f'أو اختر "سداد مقسم".')

            # Confirm
            from apps.tenant.services.invoice_service import confirm_invoice
            confirmed_return = confirm_invoice(return_invoice.id)
            if other_branch:                    # an admin returning another branch's invoice: logged
                from apps.tenant.core.audit import _write
                _write('CREATE', confirmed_return, changes={'مرتجع من فرع تاني': [
                    f'الفاتورة {original_invoice.invoice_number} ({original_invoice.branch})',
                    f'المرتجع {confirmed_return.invoice_number}']}, user=request.user, request=request)

            return JsonResponse({'status': 'success', 'invoice_id': confirmed_return.id})
            
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': ' '.join(getattr(e, 'messages', None) or [str(e)])})

@login_required
def shift_report(request):
    """«تقرير ورديتي»: the user's own shift (the open one, else the last one) from shift_cash_summary — THE
    arithmetic of the close screen and the shift report (cash / card / wallet / bank / credit legs, returns
    subtracted, the drawer's expected cash from its ledger), so the cashier and the manager see one figure."""
    from apps.tenant.invoicing.shift_services import shift_cash_summary
    session = (POSSession.objects.filter(user=request.user, status=POSSession.OPEN).order_by('-start_time').first()
               or POSSession.objects.filter(user=request.user).order_by('-start_time').first())
    context = {'title': 'تقرير ورديتي', 'session_obj': session}
    if session is not None:
        summary = shift_cash_summary(session)
        context.update(summary=summary, invoices=summary['posted_invoices'].order_by('-created_at'),
                       cash_net=summary['total_cash_sales'] - summary['total_cash_refunds'])
    return render(request, 'invoicing/shift_report.html', context)


@login_required
@custom_permission_required('invoicing.add_sales_return_no_invoice', redirect_url='core:main_screen')
def sales_return_no_invoice(request):
    """Sales return of goods sold BEFORE the system (opening balance): no invoice exists
    to return from. Every other sales return is made from its invoice
    (process_invoice_return). Safeguards: own permission, the user's branch warehouses
    only, and a unit price never above the product's current sale price in that unit."""
    from django.db import transaction
    from apps.tenant.accounting.forms import scoped_treasuries
    from apps.tenant.accounting.models import BankAccount, EWallet
    from apps.tenant.accounting.money_access import assert_can_pay_from, payable_banks, payable_wallets
    from apps.tenant.core.access import filter_by_branch
    from apps.tenant.inventory.models import ProductUoM, SerialItem
    from apps.tenant.services.invoice_service import confirm_invoice

    from apps.tenant.inventory.models import van_warehouse_ids
    warehouses = filter_by_branch(Warehouse.objects.filter(is_active=True).exclude(pk__in=van_warehouse_ids())
                                  .select_related('branch'), request)        # never into a rep's van
    here = 'invoicing:sales_return_no_invoice'

    if request.method == 'POST':
        try:
            partner = Partner.objects.filter(id=request.POST.get('partner_id') or 0,
                                             partner_type__in=['CUSTOMER', 'BOTH']).first()
            warehouse = warehouses.filter(id=request.POST.get('warehouse_id') or 0).first()
            if partner is None:
                raise ValueError('يرجى تحديد العميل.')
            if warehouse is None:
                raise ValueError('يرجى تحديد المستودع المستلم (من مخازن فرعك).')
            try:
                return_reason = reasons.required(reasons.RETURN, request.POST.get('reason_id'))
            except ValidationError as e:
                raise ValueError(e.messages[0])
            branch = warehouse.branch or get_working_branch(request)
            payment_type = request.POST.get('payment_type') or Invoice.CREDIT
            if payment_type not in (Invoice.CASH, Invoice.CREDIT, Invoice.CARD, Invoice.EWALLET, Invoice.BANK_TRANSFER):
                raise ValueError('طريقة رد المبلغ غير صالحة.')
            from django.core.exceptions import ValidationError as _VE
            from apps.tenant.accounting.models import Treasury
            from apps.tenant.invoicing.shift_services import guard_other_shift_drawer
            try:
                bank_account = BankAccount.objects.filter(pk=_resolve_money_account(
                    BankAccount, request.POST.get('bank_account_id'), branch, 'حساب البنك')).first() \
                    if payment_type in (Invoice.CARD, Invoice.BANK_TRANSFER) else None
                ewallet = EWallet.objects.filter(pk=_resolve_money_account(
                    EWallet, request.POST.get('ewallet_id'), branch, 'المحفظة')).first() \
                    if payment_type == Invoice.EWALLET else None
                assert_can_pay_from(request.user, bank_account or ewallet)
                own_shift = POSSession.objects.filter(user=request.user, status=POSSession.OPEN).first()
                treasury = None
                if payment_type == Invoice.CASH:
                    if own_shift is not None and own_shift.treasury_id:
                        treasury = own_shift.treasury            # his own shift: the cash out of his drawer
                    else:
                        treasury = Treasury.objects.filter(pk=_resolve_money_account(
                            Treasury, request.POST.get('treasury_id'), branch, 'الخزنة')).first()
                        if treasury is not None and not scoped_treasuries(request.user).filter(pk=treasury.pk).exists():
                            raise _VE('الخزنة دي مش من خزن فرعك.')
                        if treasury is not None:
                            guard_other_shift_drawer(treasury=treasury, user=request.user)
            except _VE as e:
                raise ValueError(' '.join(e.messages))
            if payment_type == Invoice.CASH and treasury is None:
                raise ValueError('اختار الخزينة اللي هيترد منها المبلغ.')
            if payment_type in (Invoice.CARD, Invoice.BANK_TRANSFER) and bank_account is None:
                raise ValueError('اختار حساب البنك اللي هيترد منه المبلغ.')
            if payment_type == Invoice.EWALLET and ewallet is None:
                raise ValueError('اختار المحفظة اللي هيترد منها المبلغ.')
            session_for_return = own_shift if payment_type == Invoice.CASH and own_shift is not None \
                and own_shift.treasury_id else None

            product_ids = request.POST.getlist('product_ids[]')
            quantities = request.POST.getlist('quantities[]')
            prices = request.POST.getlist('prices[]')
            uom_ids = request.POST.getlist('uom_ids[]')
            if not product_ids:
                raise ValueError('يرجى إضافة صنف واحد على الأقل للمرتجع.')
            products = Product.objects.in_bulk([int(p) for p in product_ids if str(p).isdigit()])
            apply_vat = request.POST.get('apply_vat') in ['true', 'on', '1']
            apply_wht = request.POST.get('apply_wht') in ['true', 'on', '1']

            with transaction.atomic():
                if session_for_return is not None:         # his shift still open: a close waits for it
                    from apps.tenant.invoicing.shift_services import lock_open_session
                    lock_open_session(session_for_return)
                return_invoice = Invoice.objects.create(
                    source=Invoice.SOURCE_OFFICE,             # a return without invoice made at the office
                    invoice_type=Invoice.RETURN_SALE, partner=partner, branch=branch, warehouse=warehouse,
                    treasury=treasury if payment_type == Invoice.CASH else None,
                    bank_account=bank_account, ewallet=ewallet, payment_type=payment_type,
                    pos_session=session_for_return,
                    status=Invoice.DRAFT, cashier=request.user, date=timezone.localdate(),
                    notes=(request.POST.get('notes', '') + ' — مرتجع بدون فاتورة (رصيد أول المدة)').strip(' —'),
                    return_reason=return_reason,
                )
                lines = 0
                for idx, (pid, qty_str, price_str) in enumerate(zip(product_ids, quantities, prices)):
                    qty = Decimal(qty_str or '0')
                    price = Decimal(price_str or '0')
                    if qty < 0 or price < 0:
                        raise ValueError('الكمية والسعر لا يمكن أن يكونا بقيم سالبة.')
                    if qty == 0:
                        continue
                    prod = products.get(int(pid)) if str(pid).isdigit() else None
                    if prod is None:
                        raise ValueError(f'الصنف رقم {pid} غير موجود.')
                    uom_id = uom_ids[idx] if idx < len(uom_ids) and uom_ids[idx] else None
                    uom_obj = ProductUoM.objects.filter(id=uom_id, product=prod).first() if uom_id else None
                    if not uom_obj:
                        uom_obj = prod.uoms.filter(is_base=True).first()   # empty = base unit
                    # the shared rule: the last net price he bought it at, else the normal price — never above it
                    ceiling = return_unit_price(prod, uom_obj, partner, branch)[0]
                    if price > ceiling + Decimal('0.005'):
                        raise ValueError(f'سعر "{prod.name}" ({price}) أعلى من سعر المرتجع ({money(ceiling)}): آخر سعر '
                                         'اشترى بيه العميل، ومن غير شراء قبل كده سعر البيع الحالي.')

                    if prod.product_type == 'SERIALIZED':
                        imei_1_list = request.POST.getlist(f'imei_1_line_{idx}[]')
                        imei_2_list = request.POST.getlist(f'imei_2_line_{idx}[]')
                        serial_list = request.POST.getlist(f'serial_line_{idx}[]')
                        condition_list = request.POST.getlist(f'condition_line_{idx}[]')
                        # stock value of a returned device = its cost, not the refund price
                        unit_cost = cost_of(prod, warehouse)
                        for j in range(int(qty)):
                            sn = serial_list[j] if j < len(serial_list) else ''
                            i1 = imei_1_list[j] if j < len(imei_1_list) else ''
                            i2 = imei_2_list[j] if j < len(imei_2_list) else ''
                            cond = condition_list[j] if j < len(condition_list) else SerialItem.CONDITION_NEW
                            serial_item = None
                            if i1:
                                serial_item = SerialItem.objects.filter(product=prod, imei_1=i1).first()
                            elif sn:
                                serial_item = SerialItem.objects.filter(product=prod, serial_number=sn).first()
                            if serial_item:
                                serial_item = SerialItem.objects.select_for_update(of=('self',)).get(pk=serial_item.pk)
                                if not serial_item.is_sold and serial_item.warehouse_id:
                                    raise ValueError(f'السيريال/IMEI ({i1 or sn}) للصنف "{prod.name}" موجود بالفعل '
                                                     'في المخزون ولم يُبع.')
                                serial_item.warehouse = warehouse
                                serial_item.is_sold = False
                                serial_item.is_returned = False
                                serial_item.save()
                            else:
                                serial_item = SerialItem.objects.create(
                                    product=prod, serial_number=sn or None, imei_1=i1 or None, imei_2=i2 or None,
                                    condition=cond or SerialItem.CONDITION_NEW, warehouse=warehouse, is_sold=False,
                                    actual_cost=unit_cost,
                                )
                            InvoiceLine.objects.create(
                                invoice=return_invoice, product=prod, quantity=Decimal('1'), unit_price=price,
                                uom=uom_obj, serial_item=serial_item,
                            )
                            lines += 1
                    else:
                        InvoiceLine.objects.create(
                            invoice=return_invoice, product=prod, quantity=qty, unit_price=price, uom=uom_obj,
                        )
                        lines += 1
                if not lines:
                    raise ValueError('اكتب كمية لصنف واحد على الأقل.')
                # the engine: like the POS, the «ضريبة» switch may only take the added taxes off; «الخصم والإضافة»
                # (the customer's default) only when its switch is on
                from apps.tenant.accounting.taxes import DEFAULT
                from .line_taxes import apply_invoice_taxes
                apply_invoice_taxes(return_invoice, pos_choice=lambda line: bool(apply_vat),
                                    deduct_tax=partner.default_deduct_tax if apply_wht else None)
                confirmed = confirm_invoice(return_invoice.id)
            messages.success(request, f'تم تسجيل مرتجع المبيعات بدون فاتورة رقم ({confirmed.invoice_number}).')
            return redirect('invoicing:invoice_detail', confirmed.id)
        except Exception as e:
            messages.error(request, 'لم يتم حفظ المرتجع: ' + ' '.join(getattr(e, 'messages', None) or [str(e)]))
            return redirect(here)

    branch = get_working_branch(request)
    products = list(Product.objects.filter(is_active=True).prefetch_related('uoms__uom'))
    branch_prices = Product.branch_price_map([p.id for p in products], branch)
    for p in products:
        p.sale_price = branch_prices.get(p.id, p.sale_price)   # the ceiling the server enforces
    from apps.tenant.core.models import SystemSetting
    context = {
        'title': 'مرتجع مبيعات بدون فاتورة (رصيد أول المدة)',
        'customers': Partner.objects.filter(partner_type__in=['CUSTOMER', 'BOTH'], is_active=True)
                     .select_related('default_deduct_tax'),
        'warehouses': warehouses,
        'treasuries': scoped_treasuries(request.user),
        'bank_accounts': payable_banks(request.user),
        'ewallets': payable_wallets(request.user),
        'products': products,
        'settings': SystemSetting.get_settings(),
        'return_reasons': reasons.choices(reasons.RETURN),
    }
    return render(request, 'invoicing/sales_return_no_invoice.html', context)


# ---------------------------------------------------------------------------
# Quotation Views (عروض الأسعار)
# ---------------------------------------------------------------------------
from .models import Quotation, QuotationLine
from .forms import QuotationForm, QuotationLineFormSet

@login_required
@custom_permission_required('invoicing.view_quotation', redirect_url='core:main_screen')
def quotation_list(request):
    """List all quotations with status filtering and pagination."""
    from django.core.paginator import Paginator
    status_filter = request.GET.get('status')
    quotations = _scoped_quotations(request).select_related('partner', 'branch', 'warehouse', 'created_by').order_by('-date', '-created_at')
    if status_filter:
        quotations = quotations.filter(status=status_filter)
    
    paginator = Paginator(quotations, 25)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    context = {
        'quotations': page_obj,
        'page_obj': page_obj,
        'is_paginated': page_obj.has_other_pages(),
        'total_count': paginator.count,
        'selected_status': status_filter,
    }
    return render(request, 'invoicing/quotation_list.html', context)


def _quotation_deduct(request):
    """The quotation's «الخصم والإضافة»: '' = the customer's default, 'none' = none, else an active «تُخصم» type."""
    from django.core.exceptions import ValidationError
    from apps.tenant.accounting.taxes import DEFAULT, deduct_tax_choice
    value = request.POST.get('deduct_tax_choice', '')
    if value == '':
        return DEFAULT
    if value == 'none':
        return None
    try:
        return deduct_tax_choice(value)
    except ValidationError:
        return DEFAULT


def _taxable_customers():
    """{customer id: his default «الخصم والإضافة» % ('0' = none)} of the «خاضع» customers — the quotation form's
    preview of the engine (the saved quotation's taxes are the engine's)."""
    return {str(pk): f'{rate or 0}' for pk, rate in
            Partner.objects.filter(is_taxable=True).values_list('pk', 'default_deduct_tax__rate')}


def _get_quotation_products():
    """Products for the quotation form, rendered with |json_script (never |safe)."""
    products = Product.objects.filter(is_active=True).prefetch_related('uoms__uom')
    products_dict = {}
    for p in products:
        base_unit_name = p.get_unit_display()
        p_uoms = [{'id': '', 'name': f"{base_unit_name} (أساسية)", 'factor': 1.0}]
        for pu in p.uoms.all():
            p_uoms.append({
                'id': pu.id,
                'name': f"{pu.uom.name} (معامل: {float(pu.conversion_factor)})",
                'factor': float(pu.conversion_factor)
            })
        products_dict[str(p.id)] = {
            'name': p.name,
            'sale_price': float(p.sale_price or 0),
            'tax_rate': float(p.add_rate),                         # display; the quotation's are the engine's
            'base_unit': base_unit_name,
            'uoms': p_uoms
        }
    return products_dict


def _format_quotation_form_errors(form, formset):
    FIELD_LABELS = {
        'partner': 'العميل',
        'branch': 'الفرع',
        'warehouse': 'المستودع للصرف',
        'date': 'تاريخ العرض',
        'valid_until': 'تاريخ الانتهاء',
        'product': 'المنتج / الخدمة',
        'uom': 'الوحدة',
        'quantity': 'الكمية',
        'unit_price': 'سعر الوحدة',
        'discount_pct': 'نسبة الخصم %',
    }
    msgs = []
    for field, err_list in form.errors.items():
        fname = FIELD_LABELS.get(field, field)
        msgs.append(f"{fname}: {', '.join(err_list)}")
    for idx, f_errors in enumerate(formset.errors):
        for field, err_list in f_errors.items():
            fname = FIELD_LABELS.get(field, field)
            msgs.append(f"البند رقم {idx + 1} ({fname}): {', '.join(err_list)}")
    if formset.non_form_errors():
        msgs.extend(formset.non_form_errors())
    if not msgs:
        return 'يرجى مراجعة البيانات المدخلة وإضافة بند واحد على الأقل.'
    return 'تعذر الحفظ: ' + ' | '.join(msgs)


def _quotation_discount_cap_error(user, form, formset):
    """
    Enforce SystemSetting.max_pos_discount_percentage for non-admins on a
    quotation (header discount + each line discount), same rule/tolerance as
    POS complete_sale. Quotations become sales invoices via quotation_convert.
    Returns an Arabic error message, or None when within the limit.
    """
    lines = []
    for line_form in formset.forms:
        cd = getattr(line_form, 'cleaned_data', None) or {}
        if not cd or cd.get('DELETE') or not cd.get('product'):
            continue
        lines.append((cd['product'].name, cd.get('discount_pct')))
    return discount_cap_error(user, form.cleaned_data.get('discount_percentage'), lines)


def _scoped_quotations(request):
    """Quotations the user may see: admins all, non-admins their branch, no branch -> none."""
    return _scope_by_allowed_branches(Quotation.objects.all(), request)


def _quotation_branch_error(request, form):
    """Non-admins may only save a quotation on one of their own branches;
    nobody may pick another branch while their POS shift is open."""
    branch = form.cleaned_data.get('branch')
    lock_error = shift_branch_lock_error(request, branch)
    if lock_error:
        return lock_error
    warehouse = form.cleaned_data.get('warehouse')
    if warehouse is not None and branch is not None and warehouse.branch_id not in (None, branch.id):
        return 'المخزن لازم يكون من مخازن فرع عرض السعر.'
    if not is_branch_restricted(request):
        return None
    if branch is None or branch.id not in (get_allowed_branch_ids(request) or []):
        return 'لا يمكنك حفظ عرض سعر على فرع غير الفرع المرتبط بحسابك.'
    return None


def _scoped_quotation_form(form, request):
    """The quotation's warehouses: the user's branch's (the admin's: the header's) — another one is an invalid choice."""
    form.fields['warehouse'].queryset = filter_by_branch(form.fields['warehouse'].queryset, request)
    return form


@custom_permission_required('invoicing.add_quotation', redirect_url='core:main_screen')
def quotation_create(request):
    """Create a new Quotation."""
    if is_branch_unassigned(request):
        messages.error(request, BRANCH_UNASSIGNED_MESSAGE)
        return redirect('invoicing:quotation_list')
    if request.method == 'POST':
        form = _scoped_quotation_form(QuotationForm(request.POST), request)
        formset = QuotationLineFormSet(request.POST, form_kwargs={'user': request.user})
        cap_error = None
        if form.is_valid() and formset.is_valid():
            cap_error = (_quotation_branch_error(request, form)
                         or _quotation_discount_cap_error(request.user, form, formset))
        if cap_error:
            messages.error(request, cap_error)
        elif form.is_valid() and formset.is_valid():
            quotation = form.save(commit=False)
            quotation.created_by = request.user
            quotation.save()
            
            formset.instance = quotation
            formset.save()
            from .line_taxes import apply_quotation_taxes
            apply_quotation_taxes(quotation, deduct_tax=_quotation_deduct(request))   # the engine, then the totals
            
            messages.success(request, f'تم إنشاء عرض السعر رقم ({quotation.quotation_number}) بنجاح.')
            return redirect('invoicing:quotation_detail', quotation_id=quotation.id)
        else:
            messages.error(request, _format_quotation_form_errors(form, formset))
    else:
        # Defaults
        initial_branch = get_branch_scope(request)
        if initial_branch is None and not is_branch_restricted(request):
            initial_branch = Branch.objects.filter(is_active=True).first()
        from apps.tenant.inventory.models import van_warehouse_ids
        initial_warehouse = (Warehouse.objects.filter(is_active=True, is_damaged=False)
                             .exclude(pk__in=van_warehouse_ids()).first())
        form = _scoped_quotation_form(QuotationForm(initial={
            'branch': initial_branch,
            'warehouse': initial_warehouse,
            'date': timezone.localdate(),
        }), request)
        formset = QuotationLineFormSet(form_kwargs={'user': request.user})

    context = {
        'form': form,
        'formset': formset,
        'title': 'إنشاء عرض سعر جديد',
        'is_edit': False,
        'products_data': _get_quotation_products(),
        'taxable_customers': _taxable_customers(),
        'deduct_taxes': __import__('apps.tenant.accounting.taxes', fromlist=['active_types']).active_types('DEDUCT'),
    }
    return render(request, 'invoicing/quotation_form.html', context)


@login_required
@custom_permission_required('invoicing.change_quotation', redirect_url='core:main_screen')
def quotation_edit(request, quotation_id):
    """Edit an existing Quotation."""
    quotation = get_object_or_404(_scoped_quotations(request), id=quotation_id)
    if quotation.status in [Quotation.CONVERTED, Quotation.CANCELLED]:
        messages.warning(request, 'لا يمكن تعديل عرض سعر تم تحويله إلى فاتورة أو ملغى.')
        return redirect('invoicing:quotation_detail', quotation_id=quotation.id)

    if request.method == 'POST':
        form = _scoped_quotation_form(QuotationForm(request.POST, instance=quotation), request)
        formset = QuotationLineFormSet(request.POST, instance=quotation, form_kwargs={'user': request.user})
        cap_error = None
        if form.is_valid() and formset.is_valid():
            cap_error = (_quotation_branch_error(request, form)
                         or _quotation_discount_cap_error(request.user, form, formset))
        if cap_error:
            messages.error(request, cap_error)
        elif form.is_valid() and formset.is_valid():
            from django.db import transaction
            with transaction.atomic():
                form.save()
                formset.save()
                from .line_taxes import apply_quotation_taxes
                apply_quotation_taxes(quotation, deduct_tax=_quotation_deduct(request))
            messages.success(request, f'تم تعديل عرض السعر ({quotation.quotation_number}) بنجاح.')
            return redirect('invoicing:quotation_detail', quotation_id=quotation.id)
        else:
            messages.error(request, _format_quotation_form_errors(form, formset))
    else:
        form = QuotationForm(instance=quotation)
        formset = QuotationLineFormSet(instance=quotation, form_kwargs={'user': request.user})

    context = {
        'form': form,
        'formset': formset,
        'quotation': quotation,
        'title': f'تعديل عرض السعر {quotation.quotation_number}',
        'is_edit': True,
        'products_data': _get_quotation_products(),
        'taxable_customers': _taxable_customers(),
        'deduct_taxes': __import__('apps.tenant.accounting.taxes', fromlist=['active_types']).active_types('DEDUCT'),
    }
    return render(request, 'invoicing/quotation_form.html', context)


@login_required
@custom_permission_required('invoicing.view_quotation', redirect_url='core:main_screen')
def quotation_detail(request, quotation_id):
    """View Quotation details."""
    quotation = get_object_or_404(
        _scoped_quotations(request).select_related('partner', 'branch', 'warehouse', 'created_by', 'converted_invoice').prefetch_related('lines__product', 'lines__uom__uom'),
        id=quotation_id
    )
    context = {
        'quotation': quotation,
    }
    return render(request, 'invoicing/quotation_detail.html', context)


@login_required
@custom_permission_required('invoicing.delete_quotation', redirect_url='core:main_screen')
def quotation_delete(request, quotation_id):
    """Delete a Quotation."""
    quotation = get_object_or_404(_scoped_quotations(request), id=quotation_id)
    if quotation.status == Quotation.CONVERTED:
        messages.error(request, 'لا يمكن حذف عرض سعر تم تحويله إلى فاتورة.')
        return redirect('invoicing:quotation_detail', quotation_id=quotation.id)

    if request.method == 'POST':
        from django.db import transaction
        num = quotation.quotation_number
        try:
            with transaction.atomic():
                quotation.delete()
        except Exception as e:
            messages.error(request, f'تعذر حذف عرض السعر: {str(e)}')
            return redirect('invoicing:quotation_detail', quotation_id=quotation.id)
        messages.success(request, f'تم حذف عرض السعر {num} بنجاح.')
        return redirect('invoicing:quotation_list')

    return render(request, 'invoicing/quotation_confirm_delete.html', {'quotation': quotation})


@login_required
@custom_permission_required('invoicing.change_quotation', redirect_url='core:main_screen')
def quotation_confirm(request, quotation_id):
    """Confirm quotation: status change only (no stock / accounting effect)."""
    quotation = get_object_or_404(_scoped_quotations(request), id=quotation_id)
    if request.method == 'POST':
        try:
            quotation.confirm_quotation()
            messages.success(request, f'تم تأكيد عرض السعر ({quotation.quotation_number}). سيتم خصم المخزون عند تحويله إلى فاتورة بيع.')
        except Exception as e:
            messages.error(request, f'تعذر ترحيل عرض السعر: {str(e)}')
    return redirect('invoicing:quotation_detail', quotation_id=quotation.id)


@login_required
@custom_permission_required('invoicing.change_quotation', redirect_url='core:main_screen')
def quotation_convert(request, quotation_id):
    """Convert quotation directly into a confirmed Sales Invoice with stock deduction in one step."""
    quotation = get_object_or_404(_scoped_quotations(request), id=quotation_id)
    if quotation.status == Quotation.CONVERTED and quotation.converted_invoice:
        messages.info(request, f'عرض السعر محول مسبقاً إلى فاتورة رقم ({quotation.converted_invoice.invoice_number}).')
        return redirect('invoicing:invoice_detail', invoice_id=quotation.converted_invoice.id)

    if request.method == 'POST':
        # the office invoice's path (credit limit, overdue, walk-in, valid quotation, discount cap, van, bonus)
        from django.core.exceptions import ValidationError as _VE
        from .office_sale import convert_quotation
        try:
            discount_reason = None
            if _quotation_lines_above(quotation):
                discount_reason = reasons.required(reasons.DISCOUNT, request.POST.get('discount_reason_id'))
            invoice = convert_quotation(quotation, request.user, discount_reason=discount_reason)
            messages.success(
                request,
                f'تم تسليم البضاعة وعمل فاتورة بيع مؤكدة رقم ({invoice.invoice_number}) وخصم المخزون بنجاح.'
            )
            return redirect('invoicing:invoice_detail', invoice_id=invoice.id)
        except _VE as e:
            messages.error(request, 'تعذر التحويل: ' + ' '.join(e.messages))
            return redirect('invoicing:quotation_convert', quotation_id=quotation.id)

    return render(request, 'invoicing/quotation_convert.html', {
        'title': f'تحويل عرض السعر {quotation.quotation_number}', 'quotation': quotation,
        'above': _quotation_lines_above(quotation), 'threshold': reasons.discount_threshold(),
        'discount_reasons': reasons.choices(reasons.DISCOUNT)})


def _quotation_lines_above(quotation):
    """(line, its whole discount %) of the quotation's lines discounted above the setting — they need a reason."""
    head = Decimal(str(quotation.discount_percentage or 0))
    above = reasons.discount_threshold()
    out = []
    for line in quotation.lines.select_related('product').order_by('id'):
        own = Decimal(str(line.discount_pct or 0))
        whole = Decimal('100') - (Decimal('100') - own) * (Decimal('100') - head) / Decimal('100')
        if reasons.discount_needs_reason(whole, above):
            out.append((line, money(whole)))
    return out


@login_required
@custom_permission_required('invoicing.view_quotation', redirect_url='core:main_screen')
def quotation_print(request, quotation_id):
    """Printable Quotation View."""
    quotation = get_object_or_404(
        _scoped_quotations(request).select_related('partner', 'branch', 'warehouse').prefetch_related('lines__product', 'lines__uom__uom'),
        id=quotation_id
    )
    system_setting = SystemSetting.get_settings()
    context = {
        'quotation': quotation,
        'setting': system_setting,
    }
    return render(request, 'invoicing/quotation_print.html', context)


@login_required
@any_permission_required('invoicing.view_invoice', 'invoicing.add_purchase_invoice')
def get_product_last_prices(request):
    """
    Returns the last 5 selling prices/invoice lines for a specific product and customer in POS.
    Query parameters:
    - product_id (int)
    - partner_id (int, optional)
    """
    from django.http import JsonResponse
    from apps.tenant.inventory.models import Product
    from apps.tenant.partners.models import Partner
    from .models import InvoiceLine, Invoice

    product_id = request.GET.get('product_id')
    partner_id = request.GET.get('partner_id')

    if not product_id:
        return JsonResponse({'success': False, 'error': 'معرف الصنف مطلوب'}, status=400)

    try:
        product = Product.objects.get(id=int(product_id))
    except (Product.DoesNotExist, ValueError):
        return JsonResponse({'success': False, 'error': 'الصنف غير موجود'}, status=404)

    lines_qs = InvoiceLine.objects.filter(
        product_id=product.id,
        invoice__invoice_type='SALE',
        invoice__status='POSTED'
    ).select_related('invoice', 'invoice__partner', 'uom', 'uom__uom')

    partner = None
    if partner_id and partner_id not in ['null', 'undefined', '']:
        try:
            partner_id_int = int(partner_id)
            if partner_id_int > 0:
                partner = Partner.objects.get(id=partner_id_int)
                lines_qs = lines_qs.filter(invoice__partner_id=partner_id_int)
        except (Partner.DoesNotExist, ValueError):
            pass

    # Order by invoice created date descending and limit to 5
    recent_lines = lines_qs.order_by('-invoice__created_at', '-invoice__id')[:5]

    history = []
    for line in recent_lines:
        inv = line.invoice
        uom_name = ''
        try:
            if line.uom and hasattr(line.uom, 'uom') and line.uom.uom:
                uom_name = line.uom.uom.name
            else:
                uom_name = product.pos_unit_name
        except Exception:
            uom_name = product.get_unit_display() or ''

        history.append({
            'invoice_id': inv.id,
            'invoice_number': inv.invoice_number,
            'date': inv.date.strftime('%Y-%m-%d') if inv.date else inv.created_at.strftime('%Y-%m-%d'),
            'customer_name': inv.partner.name if inv.partner else 'عميل نقدي',
            'unit_price': float(line.unit_price),
            'quantity': float(line.quantity),
            'discount_pct': float(line.discount_pct),
            'subtotal': float(line.subtotal),
            'uom_name': uom_name or '',
            'payment_type_display': inv.get_payment_type_display(),
        })

    return JsonResponse({
        'success': True,
        'product_name': product.name,
        'product_barcode': product.barcode or '',
        'customer_name': partner.name if partner else 'عميل نقدي',
        'history': history,
        'count': len(history)
    })


@login_required
@any_permission_required(admin_only=True)
def recent_transactions_api(request):
    """API returning recent sales transactions for dashboard feed."""
    invoices = _scope_by_allowed_branches(Invoice.objects.filter(invoice_type='SALE'), request)

    invoices = invoices.select_related('branch').order_by('-created_at')[:10]
    data = []
    for inv in invoices:
        branch_name = inv.branch.name if inv.branch else 'المركز الرئيسي'
        created_str = inv.created_at.strftime('%Y-%m-%d %H:%M') if inv.created_at else ''
        data.append({
            'invoice_number': inv.invoice_number,
            'branch_name': branch_name,
            'created_at': created_str,
            'total_amount': float(inv.total_amount or 0),
        })

    return JsonResponse({'transactions': data})


def get_shift_stats_data(open_session):
    """Calculates real-time shift statistics and recent invoices for cashier dashboard."""
    if not open_session:
        return {
            'has_open_shift': False,
            'total_sales': 0.0,
            'invoices_count': 0,
            'cash_in_drawer': 0.0,
            'card_sales': 0.0,
            'opening_balance': 0.0,
            'recent_invoices': [],
        }

    # Same drawer arithmetic as the close screen and the shift report
    from apps.tenant.invoicing.shift_services import shift_cash_summary
    summary = shift_cash_summary(open_session)
    posted_invoices = summary['posted_invoices']
    total_sales = summary['total_gross_sales']
    invoices_count = posted_invoices.count()
    cash_in_drawer = summary['expected_balance']
    total_card_sales = summary['total_card_sales']
    total_ewallet_sales = summary['total_ewallet_sales']
    total_bank_sales = summary['total_bank_sales']
    total_eservice_cash = summary['total_eservice_cash']

    recent_invoices = []
    for inv in posted_invoices.select_related('partner').order_by('-id')[:8]:
        recent_invoices.append({
            'id': inv.id,
            'number': inv.invoice_number,
            'time': inv.created_at.strftime('%I:%M %p') if inv.created_at else '',
            'customer': inv.partner.name if inv.partner else 'عميل نقدي',
            'total': float(inv.total_amount or 0),
            'payment_type': inv.get_payment_type_display(),
            'is_return': inv.invoice_type == Invoice.RETURN_SALE,
        })

    return {
        'has_open_shift': True,
        'shift_id': open_session.id,
        'shift_start': open_session.start_time.strftime('%H:%M') if open_session.start_time else '',
        'treasury_name': open_session.treasury.name if open_session.treasury else '',
        'total_sales': float(total_sales),
        'invoices_count': invoices_count,
        'cash_in_drawer': float(cash_in_drawer),
        'card_sales': float(total_card_sales),
        'ewallet_sales': float(total_ewallet_sales),
        'bank_sales': float(total_bank_sales),
        'eservice_cash': float(total_eservice_cash),
        'opening_balance': float(open_session.opening_balance),
        'recent_invoices': recent_invoices,
    }


def pos_shift_stats_api(request):
    """API endpoint returning live cashier shift stats and recent invoices.
    Polled by pos.js: a logged-out session gets JSON 401 (with the login URL), never an HTML redirect."""
    if not request.user.is_authenticated:
        from django.conf import settings as _settings
        from django.shortcuts import resolve_url
        return JsonResponse({'error': 'انتهت الجلسة — سجّل الدخول تاني.',
                             'login_url': resolve_url(_settings.LOGIN_URL)}, status=401)
    if not (is_admin_user(request.user) or request.user.has_perm('invoicing.view_invoice')):
        return JsonResponse({'error': 'عفواً، لا تملك الصلاحية اللازمة للقيام بهذا الإجراء.'}, status=403)
    scoped_qs = filter_by_branch(POSSession.objects.filter(status=POSSession.OPEN), request)
    requested_session_id = (request.GET.get('session_id') or '').strip()
    open_session = None
    if requested_session_id:
        if requested_session_id.isdigit():
            candidate = scoped_qs.filter(id=int(requested_session_id)).first()
            if candidate and (candidate.user_id == request.user.id or is_admin_user(request.user)):
                open_session = candidate
    else:
        open_session = scoped_qs.filter(user=request.user).first()
    data = get_shift_stats_data(open_session)
    return JsonResponse(data)


def _rep_for_user(user):
    from .rep_services import rep_for_user
    return rep_for_user(user)
