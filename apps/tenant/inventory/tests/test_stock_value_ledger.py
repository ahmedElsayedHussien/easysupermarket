"""Guard: the stock movements are the subsidiary ledger of 1140.

For any date, the signed values of the movements up to it = the balance of 1140 (and its sub-accounts) up to it;
today it is also the batches' value. And every movement type has a direction (in / out / cost adjustment), so a
new type can not slip past the reports' sums."""
import datetime
from decimal import Decimal as D

from django.db.models import F, Q, Sum
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_warehouse, system_settings)
from apps.tenant.inventory.stock_value import (COST_ADJ_TYPES, IN_TYPES, OUT_TYPES, VALUE_IN_TYPES, VALUE_OUT_TYPES,
                                               inventory_account_ids)

ZERO = D('0')


def movements_value(day):
    from apps.tenant.inventory.models import StockMovement
    agg = StockMovement.objects.filter(document_date__lte=day).aggregate(
        i=Sum('value', filter=Q(movement_type__in=VALUE_IN_TYPES)),
        o=Sum('value', filter=Q(movement_type__in=VALUE_OUT_TYPES)))
    return (agg['i'] or ZERO) - (agg['o'] or ZERO)


def ledger_value(day):
    from apps.tenant.accounting.models import JournalItem
    agg = JournalItem.objects.filter(entry__status='POSTED', entry__date__lte=day,
                                     account_id__in=inventory_account_ids()).aggregate(d=Sum('debit'), c=Sum('credit'))
    return (agg['d'] or ZERO) - (agg['c'] or ZERO)


def batches_value():
    from apps.tenant.inventory.models import InventoryBatch
    return InventoryBatch.objects.aggregate(v=Sum(F('quantity_remaining') * F('unit_cost')))['v'] or ZERO


class MovementTypesAreClassifiedTests(TestCase):
    def test_every_movement_type_has_exactly_one_direction(self):
        from apps.tenant.inventory.models import StockMovement
        groups = (IN_TYPES, OUT_TYPES, COST_ADJ_TYPES)
        for code, label in StockMovement.MOVEMENT_TYPES:
            self.assertEqual(sum(code in g for g in groups), 1,
                             f'نوع الحركة {code} ({label}) لازم يتصنّف وارد أو صادر أو تسوية تكلفة — مرة واحدة')
        codes = {c for c, _ in StockMovement.MOVEMENT_TYPES}
        self.assertEqual(set(VALUE_IN_TYPES) | set(VALUE_OUT_TYPES), codes)


class MovementsAreTheLedgerOf1140Tests(TestCase):
    def setUp(self):
        self.w = build_world()
        login(self.client, self.w.admin)

    def day(self, n):
        return timezone.localdate() - datetime.timedelta(days=n)

    def stocktake(self, kind, qty, cost):
        from apps.tenant.inventory.models import StockAdjustment, StockAdjustmentLine
        adj = StockAdjustment.objects.create(adjustment_type=kind, warehouse=self.w.warehouse, reason='جرد',
                                             created_by=self.w.admin)
        StockAdjustmentLine.objects.create(adjustment=adj, product=self.w.product, quantity=qty, unit_cost=cost)
        self.client.post(reverse('inventory:adjustment_confirm', args=[adj.pk]))
        adj.refresh_from_db()
        self.assertEqual(adj.status, 'POSTED')

    def test_the_movements_value_up_to_any_date_is_the_balance_of_1140(self):
        from apps.tenant.inventory.models import StockMovement
        from apps.tenant.services.fifo_engine import transfer_stock
        from apps.tenant.services.invoice_service import cancel_invoice
        system_settings(allow_negative_stock=True)
        p = self.w.product
        bought = make_invoice(self.w, 'PURCHASE', lines=[(p, 10, D('4.333'))], payment_type='CREDIT',
                              date=self.day(30))
        sold = make_invoice(self.w, lines=[(p, 15, 10)], payment_type='CREDIT', date=self.day(25))   # 5 below zero
        make_invoice(self.w, 'PURCHASE', lines=[(p, 20, 6)], payment_type='CREDIT', date=self.day(20))  # covers it
        make_invoice(self.w, 'RETURN_SALE', lines=[(p, 2, 10)], payment_type='CREDIT', parent_invoice=sold,
                     date=self.day(15))
        make_invoice(self.w, 'RETURN_PURCHASE', lines=[(p, 3, D('4.333'))], payment_type='CREDIT',
                     parent_invoice=bought, date=self.day(12))
        to_cancel = make_invoice(self.w, lines=[(p, 4, 10)], payment_type='CREDIT', date=self.day(8))
        cancel_invoice(to_cancel.id, user=self.w.admin)
        other = make_warehouse(self.w.branch, 'فرع تاني')
        transfer_stock(p, self.w.warehouse, other, D('3'), reference='TR-1')
        self.stocktake('IN', D('2'), D('5'))
        self.stocktake('OUT', D('1'), D('5'))

        self.assert_every_day_matches()
        self.assertTrue(StockMovement.objects.filter(movement_type__in=COST_ADJ_TYPES, quantity=0).exists())
        assertInventoryMatchesLedger(self)

    def test_an_old_opening_draft_posted_today_moves_its_movements_to_today(self):
        from django.contrib.contenttypes.models import ContentType
        from apps.tenant.accounting.models import JournalEntry
        from apps.tenant.inventory.models import Product, StockMovement
        from apps.tenant.inventory.movement_date import stock_document_date
        from apps.tenant.services.fifo_engine import add_inventory_batch
        from apps.tenant.services.opening_stock_service import update_or_create_product_opening_stock as upd
        p, wh, old = self.w.product, self.w.warehouse, self.day(20)
        with stock_document_date(old):                     # an opening entered long ago, its entry left a draft
            add_inventory_batch(product=p, warehouse=wh, quantity=D('10'), unit_cost=D('5'),
                                batch_number='رصيد-قديم', reference=f'رصيد افتتاحي - {p.id}',
                                movement_type='OPENING_BALANCE', update_last_purchase_price=False)
        draft = JournalEntry.objects.create(
            date=old, reference=f'OPN-PRD-{p.id}-{wh.id}', description='رصيد أول المدة (مسودة)',
            status=JournalEntry.DRAFT, content_type=ContentType.objects.get_for_model(Product), object_id=p.id)
        upd(p, wh, D('10'), D('5'), user=self.w.admin)       # posted now
        draft.refresh_from_db()
        opening = StockMovement.objects.get(product=p, movement_type='OPENING_BALANCE')
        today = timezone.localdate()
        self.assertEqual((draft.status, draft.date, opening.document_date), (JournalEntry.POSTED, today, today))
        self.assertFalse(StockMovement.objects.filter(movement_type__in=COST_ADJ_TYPES).exists())
        self.assert_every_day_matches()
        assertInventoryMatchesLedger(self)

    def assert_every_day_matches(self):
        from apps.tenant.inventory.models import StockMovement
        first = StockMovement.objects.order_by('document_date').first().document_date
        day = first - datetime.timedelta(days=1)
        while day <= timezone.localdate():
            self.assertEqual(movements_value(day), ledger_value(day), day)
            day += datetime.timedelta(days=1)
        today = timezone.localdate()
        self.assertEqual(movements_value(today), ledger_value(today))
        # the batches carry unrounded quantity × cost: within the ledger check's own tolerance
        self.assertLessEqual(abs(movements_value(today) - batches_value()), D('0.01'))
        assertInventoryMatchesLedger(self)
