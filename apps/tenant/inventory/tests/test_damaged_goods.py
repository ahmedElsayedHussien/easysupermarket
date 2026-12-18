"""التالف ومتوسط التكلفة: the damaged-goods warehouses' stock on its own account (1141 «بضاعة تالفة تحت التصرف»,
inventory.inventory_account), each account matched with its own warehouses; its ways in and out (transfer, customer
return, back to sound, supplier return, «محضر إعدام», «بيع تالف / خردة»); the one-time reclassification of the old
damaged stock; the one cost rule (inventory.cost.cost_of); and the guard: no written '1140' outside the rule."""
import json
import re
from decimal import Decimal as D
from pathlib import Path

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.tenant.accounting.models import JournalEntry, JournalItem
from apps.tenant.core.tests.factories import (account, assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_product, make_user, make_warehouse, stock_in, test_reason)
from apps.tenant.inventory.inventory_account import damaged_account, sound_account
from apps.tenant.inventory.stock_value import inventory_ledger_balance


def net(acc):
    rows = JournalItem.objects.filter(account=acc, entry__status=JournalEntry.POSTED)
    return sum((i.debit - i.credit for i in rows), D('0'))


def move(src, dst, product, qty, user=None):
    from apps.tenant.inventory.transfer_services import post_transfer
    return post_transfer(src, dst, [{'product': product, 'uom': None, 'factor': D('1'), 'qty': D(str(qty)),
                                     'base_qty': D(str(qty))}], user=user)


class _Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.dmg = make_warehouse(cls.w.branch, 'توالف الفرع', is_damaged=True)

    def setUp(self):
        self.purchase = make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 10, 5)], payment_type='CREDIT')

    def sound(self):
        return inventory_ledger_balance(False)

    def damaged(self):
        return inventory_ledger_balance(True)


class DamagedAccountTests(_Base):

    def test_into_damaged_then_back_to_sound(self):
        move(self.w.warehouse, self.dmg, self.w.product, 10, self.w.admin)
        self.assertEqual(self.damaged(), D('50'))
        self.assertEqual(self.sound(), D('0'))                                  # 1140 down by the 50
        entry = JournalEntry.objects.get(source_type='DAMAGED')
        self.assertEqual(net(damaged_account()), D('50'))
        self.assertEqual(sum(i.credit for i in entry.items.filter(account=sound_account())), D('50'))
        assertInventoryMatchesLedger(self)

        move(self.dmg, self.w.warehouse, self.w.product, 4, self.w.admin)       # «رجوع للسليم»
        self.assertEqual(self.damaged(), D('30'))
        self.assertEqual(self.sound(), D('20'))
        assertInventoryMatchesLedger(self)

    def test_damaged_to_damaged_posts_nothing(self):
        other = make_warehouse(self.w.branch, 'توالف تاني', is_damaged=True)
        move(self.w.warehouse, self.dmg, self.w.product, 6)
        before = JournalEntry.objects.count()
        move(self.dmg, other, self.w.product, 6)
        self.assertEqual(JournalEntry.objects.count(), before)
        self.assertEqual(self.damaged(), D('30'))
        assertInventoryMatchesLedger(self)

    def test_disposal_and_its_cancel(self):
        from apps.tenant.inventory.disposal import cancel_disposal, create_disposal
        move(self.w.warehouse, self.dmg, self.w.product, 10)
        doc = create_disposal(self.dmg, [(self.w.product, 3)], test_reason('STOCK_ADJ'), user=self.w.admin,
                              committee='أحمد\nمحمود')
        self.assertEqual(doc.total_cost, D('15'))
        self.assertEqual(net(account('5250')), D('15'))
        self.assertEqual(self.damaged(), D('35'))
        self.assertEqual(self.w.product.get_stock(self.dmg), D('7'))
        assertInventoryMatchesLedger(self)

        cancel_disposal(doc, test_reason('CANCEL'), user=self.w.admin)
        doc.refresh_from_db()
        self.assertEqual(doc.status, doc.CANCELLED)
        self.assertEqual(net(account('5250')), D('0'))
        self.assertEqual(self.damaged(), D('50'))
        self.assertEqual(self.w.product.get_stock(self.dmg), D('10'))
        with self.assertRaises(ValidationError):
            cancel_disposal(doc, test_reason('CANCEL'), user=self.w.admin)               # once
        assertInventoryMatchesLedger(self)

    def test_disposal_only_from_a_damaged_warehouse_with_a_reason(self):
        from apps.tenant.inventory.disposal import create_disposal
        with self.assertRaises(ValidationError):
            create_disposal(self.w.warehouse, [(self.w.product, 1)], test_reason('STOCK_ADJ'))
        move(self.w.warehouse, self.dmg, self.w.product, 2)
        with self.assertRaises(ValidationError):
            create_disposal(self.dmg, [(self.w.product, 1)], None)
        with self.assertRaises(ValidationError):
            create_disposal(self.dmg, [(self.w.product, 5)], test_reason('STOCK_ADJ'))      # more than there is
        self.assertEqual(self.w.product.get_stock(self.dmg), D('2'))
        assertInventoryMatchesLedger(self)

    def test_supplier_return_out_of_the_damaged_warehouse(self):
        move(self.w.warehouse, self.dmg, self.w.product, 3)
        self.assertEqual(self.damaged(), D('15'))
        login(self.client, self.w.admin)
        line = self.purchase.lines.get()
        r = self.client.post(reverse('invoicing:process_invoice_return', args=[self.purchase.id]),
                             data=json.dumps({'items': [{'line_id': line.id, 'quantity': 3}], 'payment_type': 'CREDIT',
                                              'from_warehouse_id': self.dmg.pk}),
                             content_type='application/json').json()
        self.assertEqual(r.get('status'), 'success', r)
        self.assertEqual(self.damaged(), D('0'))
        self.assertEqual(self.w.product.get_stock(self.dmg), D('0'))
        self.assertEqual(self.w.product.get_stock(self.w.warehouse), D('7'))
        assertInventoryMatchesLedger(self)

    def test_supplier_return_refuses_another_warehouse(self):
        login(self.client, self.w.admin)
        elsewhere = make_warehouse(self.w.branch, 'مخزن تاني')
        line = self.purchase.lines.get()
        r = self.client.post(reverse('invoicing:process_invoice_return', args=[self.purchase.id]),
                             data=json.dumps({'items': [{'line_id': line.id, 'quantity': 1}], 'payment_type': 'CREDIT',
                                              'from_warehouse_id': elsewhere.pk}),
                             content_type='application/json').json()
        self.assertEqual(r.get('status'), 'error')

    def test_customer_return_to_the_damaged_warehouse_debits_1141(self):
        sale = make_invoice(self.w, lines=[(self.w.product, 5, 10)], payment_type='CREDIT')
        login(self.client, self.w.admin)
        line = sale.lines.get()
        r = self.client.post(reverse('invoicing:process_invoice_return', args=[sale.id]),
                             data=json.dumps({'items': [{'line_id': line.id, 'quantity': 2, 'condition': 'DAMAGED'}],
                                              'payment_type': 'CREDIT', 'reason_id': test_reason('RETURN').pk}),
                             content_type='application/json').json()
        self.assertEqual(r.get('status'), 'success', r)
        self.assertEqual(self.damaged(), D('10'))                                # 2 × 5, debit 1141
        self.assertEqual(self.sound(), D('25'))                                  # 50 − 25 sold
        assertInventoryMatchesLedger(self)


class ScrapSaleTests(_Base):

    def sell(self, user=None, **over):
        from apps.tenant.invoicing.scrap_sale import create_scrap_sale
        data = {'warehouse_id': self.dmg.pk, 'partner_id': self.w.customer.pk, 'payment': 'CREDIT',
                'lines': [{'product_id': self.w.product.pk, 'qty': '1', 'price': '2'}]}
        data.update(over)
        return create_scrap_sale(data, user or self.w.admin)

    def test_scrap_sale(self):
        from apps.tenant.accounting.promotions_account import scrap_revenue_account
        move(self.w.warehouse, self.dmg, self.w.product, 10)
        inv = self.sell()
        self.assertEqual(inv.status, 'POSTED')
        self.assertTrue(inv.is_scrap_sale)
        self.assertEqual(-net(scrap_revenue_account()), D('2'))                  # the scrap revenue
        self.assertEqual(net(account('5250')), D('5'))                           # its cost: a loss
        self.assertEqual(net(account('5100')), D('0'))                           # never cost of sales
        self.assertEqual(self.damaged(), D('45'))                                # 1141 down by 5
        self.assertTrue(inv.lines.get().product.movements.filter(movement_type='SCRAP_OUT').exists())
        assertInventoryMatchesLedger(self)

    def test_cancelled_scrap_sale_brings_it_back(self):
        from apps.tenant.core.tests.factories import cancel_invoice
        move(self.w.warehouse, self.dmg, self.w.product, 10)
        inv = self.sell()
        cancel_invoice(inv.id, user=self.w.admin)
        self.assertEqual(self.damaged(), D('50'))
        self.assertEqual(self.w.product.get_stock(self.dmg), D('10'))
        assertInventoryMatchesLedger(self)

    def test_needs_the_permission_and_a_damaged_warehouse(self):
        move(self.w.warehouse, self.dmg, self.w.product, 10)
        clerk = make_user(role='CASHIER', branch=self.w.branch, perms=('invoicing.view_invoice',))
        with self.assertRaises(ValidationError):
            self.sell(user=clerk)
        with self.assertRaises(ValidationError):
            self.sell(warehouse_id=self.w.warehouse.pk)
        self.assertEqual(self.damaged(), D('50'))

    def test_an_ordinary_sale_from_the_damaged_warehouse_stays_refused(self):
        move(self.w.warehouse, self.dmg, self.w.product, 10)
        with self.assertRaises(ValidationError):
            make_invoice(self.w, lines=[(self.w.product, 1, 10)], payment_type='CREDIT', warehouse=self.dmg)


class ReclassificationTests(TestCase):
    """The damaged stock from before 1141: moved once, by one entry."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.dmg = make_warehouse(cls.w.branch, 'توالف قديم', is_damaged=True)

    def test_once_only(self):
        from apps.tenant.accounting.posting import post_entry
        from apps.tenant.inventory.inventory_account import reclassify_damaged_stock
        stock_in(self.w.product, self.dmg, 14, 5)                                 # old damaged stock: 70 on 1140
        post_entry(reference='OLD', description='قديم', lines=[(sound_account(), D('70'), D('0')),
                                                               (account('3999'), D('0'), D('70'))])
        entry = reclassify_damaged_stock()
        self.assertIsNotNone(entry)
        self.assertEqual(net(damaged_account()), D('70'))
        self.assertEqual(net(sound_account()), D('0'))
        self.assertIsNone(reclassify_damaged_stock())                             # never twice
        self.assertEqual(JournalEntry.objects.filter(reference__startswith='DMG-RECLASS').count(), 1)
        assertInventoryMatchesLedger(self)

    def test_nothing_when_1141_already_moves(self):
        from apps.tenant.inventory.inventory_account import reclassify_damaged_stock
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 4, 5)], payment_type='CREDIT')
        move(self.w.warehouse, self.dmg, self.w.product, 4)
        self.assertIsNone(reclassify_damaged_stock())
        assertInventoryMatchesLedger(self)


class CostOfTests(TestCase):
    """THE cost rule: the warehouse's average, else the sound warehouses', else the last purchase price, else 0; a
    damaged warehouse: its own batches only."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.other = make_warehouse(cls.w.branch, 'مخزن فاضي')
        cls.dmg = make_warehouse(cls.w.branch, 'توالف', is_damaged=True)

    def test_the_chain(self):
        from apps.tenant.inventory.cost import cost_of
        p = make_product(self.w.category, 'صنف تكلفة', last_purchase_price=D('11'))
        self.assertEqual(cost_of(p, self.other), D('11'))                          # nothing at all: last price
        stock_in(p, self.w.warehouse, 10, 8)
        self.assertEqual(cost_of(p, self.other), D('8'))                           # empty warehouse: the company's
        self.assertEqual(cost_of(p, self.w.warehouse), D('8'))
        stock_in(p, self.dmg, 10, 100)
        self.assertEqual(cost_of(p), D('8'))                                       # damaged never prices sound goods
        self.assertEqual(p.get_average_cost(), D('8'))
        self.assertEqual(cost_of(p, self.dmg), D('100'))                           # its own batches
        q = make_product(self.w.category, 'صنف تاني', last_purchase_price=D('9'))
        stock_in(q, self.w.warehouse, 1, 7)
        from apps.tenant.inventory.cost import costs_of
        self.assertEqual(cost_of(q, self.dmg), D('0'))                             # never a substitute
        self.assertEqual(costs_of([p, q], self.other), {p.pk: D('8'), q.pk: D('7')})
        self.assertEqual(costs_of([q], self.dmg), {q.pk: D('0')})


class DamagedScreensTests(_Base):

    def test_the_screens(self):
        move(self.w.warehouse, self.dmg, self.w.product, 10)
        login(self.client, self.w.admin)
        r = self.client.get(reverse('inventory:damaged_aging'))
        self.assertContains(r, self.w.product.name)
        self.assertContains(r, 'إعدام')
        r = self.client.get(reverse('inventory:damaged_aging'), {'export': 'excel'})
        self.assertEqual(r.status_code, 200)
        r = self.client.get(reverse('inventory:disposal_create'), {'warehouse': self.dmg.pk})
        self.assertContains(r, self.w.product.name)
        r = self.client.post(reverse('inventory:disposal_create'), {
            'warehouse': self.dmg.pk, 'product_id[]': [self.w.product.pk], 'quantity[]': ['2'],
            'reason': test_reason('STOCK_ADJ').pk, 'committee': 'أحمد'})
        from apps.tenant.inventory.models import DamagedDisposal
        doc = DamagedDisposal.objects.get()
        self.assertRedirects(r, reverse('inventory:disposal_detail', args=[doc.pk]))
        r = self.client.get(reverse('inventory:disposal_detail', args=[doc.pk]))
        self.assertContains(r, 'توقيعات اللجنة')
        self.assertContains(r, 'أحمد')
        self.assertContains(self.client.get(reverse('inventory:disposal_list')), doc.number)
        self.assertContains(self.client.get(reverse('inventory:scrap_sale_create'), {'warehouse': self.dmg.pk}),
                            self.w.product.name)
        assertInventoryMatchesLedger(self)

    def test_the_purchase_return_window_offers_the_damaged_warehouse(self):
        login(self.client, self.w.admin)
        r = self.client.get(reverse('invoicing:invoice_detail', args=[self.purchase.id]))
        self.assertContains(r, 'return_from_warehouse')
        self.assertContains(r, self.dmg.name)


class NoWritten1140Guard(TestCase):
    """«مفيش '1140' مكتوب في أي قيد برّه الدالة»: the inventory account comes from inventory_account_for() only.
    The code may name 1140 only where accounts are DEFINED (the chart, the mapping screen's list, the controlled
    accounts) and in the rule itself."""
    ALLOWED = {
        'apps/tenant/inventory/inventory_account.py',                          # the rule
        'apps/tenant/core/management/commands/setup_chart_of_accounts.py',     # the chart
        'apps/tenant/accounting/account_mapping.py',                           # ربط الحسابات: the codes list
        'apps/tenant/accounting/controlled.py',                                # the controlled accounts
        'apps/tenant/accounting/promotions_account.py',                        # 1141 defined (found by mapping)
    }

    def test_no_written_1140(self):
        root = Path(__file__).resolve().parents[4]
        found = []
        for path in (root / 'apps' / 'tenant').rglob('*.py'):
            rel = path.relative_to(root).as_posix()
            if '/tests/' in rel or '/migrations/' in rel or path.name.startswith('test') or rel in self.ALLOWED:
                continue
            for n, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
                code = line.split('#', 1)[0]
                if re.search(r"""['"]114[01]['"]""", code):
                    found.append(f'{rel}:{n}: {line.strip()}')
        self.assertEqual(found, [], 'حساب المخزون مكتوب بإيدك — استعمل inventory_account_for(warehouse):\n'
                         + '\n'.join(found))
