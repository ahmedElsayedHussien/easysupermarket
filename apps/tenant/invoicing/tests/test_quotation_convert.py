"""مراجعة المبيعات 4: «تحويل» عرض السعر بيمشي من مسار فاتورة المكتب (حد الائتمان، العميل النقدي، عرض ساري ومؤكد)،
وفورم عرض السعر من غير مخازن العربيات."""
import datetime
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.core.tests.factories import assertInventoryMatchesLedger, build_world, login, make_user
from apps.tenant.invoicing.models import Invoice, Quotation, QuotationLine


class QuotationFormVanTests(TestCase):

    def test_a_van_is_not_offered_nor_accepted(self):
        from apps.tenant.inventory.models import Warehouse
        from apps.tenant.invoicing.forms import QuotationForm
        from apps.tenant.invoicing.models import SalesRep
        w = build_world()
        van = Warehouse.objects.create(name='عربية', branch=w.branch)
        SalesRep.objects.create(employee=make_user(role='SALES_REP', branch=w.branch).employee_profile,
                                van_warehouse=van)
        form = QuotationForm(data={'partner': w.customer.pk, 'branch': w.branch.pk, 'warehouse': van.pk,
                                   'date': timezone.localdate().isoformat()})
        self.assertNotIn(van, list(form.fields['warehouse'].queryset))
        self.assertFalse(form.is_valid())
        self.assertIn('warehouse', form.errors)
