"""«فروق قيمة مخزون محتاجة مراجعة»: the operations whose 1140 lines and stock movements differed beyond what their
reason allows (inventory.stock_value) — the accountant looks into each and marks it reviewed."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.tenant.core.decorators import custom_permission_required

from .models import StockValueAlert


@login_required
@custom_permission_required('accounting.view_stockvaluealert', redirect_url='core:main_screen')
def stock_value_alerts(request):
    show = request.GET.get('show', 'open')
    alerts = StockValueAlert.objects.select_related('product', 'warehouse', 'adjustment', 'reviewed_by')
    if show != 'all':
        alerts = alerts.filter(reviewed=False)
    return render(request, 'accounting/stock_value_alerts.html', {
        'title': 'فروق قيمة مخزون محتاجة مراجعة', 'alerts': alerts[:500], 'show': show,
        'open_count': StockValueAlert.objects.filter(reviewed=False).count(),
        'can_review': request.user.has_perm('accounting.change_stockvaluealert'),
    })


@login_required
@require_POST
@custom_permission_required('accounting.change_stockvaluealert', redirect_url='core:main_screen')
def stock_value_alert_review(request, pk):
    alert = get_object_or_404(StockValueAlert, pk=pk)
    if not alert.reviewed:
        alert.reviewed, alert.reviewed_by, alert.reviewed_at = True, request.user, timezone.now()
        alert.save(update_fields=['reviewed', 'reviewed_by', 'reviewed_at'])
        messages.success(request, f'اتعلّم «اتراجع»: {alert.reference or alert.pk}.')
    return redirect('accounting:stock_value_alerts')
