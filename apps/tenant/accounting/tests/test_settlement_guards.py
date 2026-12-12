"""Guards of «التسويات»: the movements are written only by accounting.allocation_services (allocate / unallocate),
and for every partner: open on invoices − on account + not on invoices = his statement balance."""
import datetime
import pathlib
import re
from decimal import Decimal as D

from django.conf import settings
from django.test import SimpleTestCase, TestCase

from apps.tenant.accounting.allocation_services import allocate, open_invoices, unallocate
from apps.tenant.accounting.models import Voucher
from apps.tenant.core.tests.factories import assertInventoryMatchesLedger, build_world, make_invoice, make_partner
from apps.tenant.partners.models import Partner
from apps.tenant.partners.services import batch_get_partners_balances

WRITE = re.compile(r'DocumentAllocation\.objects\.(create|bulk_create|update|get_or_create|update_or_create)\b'
                   r'|(?<!class )DocumentAllocation\(')
ALLOWED = {'apps/tenant/accounting/allocation_services.py'}


class OneWriterGuard(SimpleTestCase):
    def test_only_allocation_services_writes_the_movements(self):
        root = pathlib.Path(settings.BASE_DIR)
        bad = []
        for path in (root / 'apps').rglob('*.py'):
            rel = path.relative_to(root).as_posix()
            if '/migrations/' in rel or '/tests/' in rel or rel.split('/')[-1].startswith('test') or rel in ALLOWED:
                continue
            if WRITE.search(path.read_text(encoding='utf-8')):
                bad.append(rel)
        self.assertEqual(bad, [], 'حركات التسوية بتتكتب من allocation_services بس (allocate / unallocate)')


class BalanceIdentityGuard(TestCase):
    def test_every_partner_adds_up(self):
        w = build_world()
        make_invoice(w, invoice_type='PURCHASE', lines=[(w.product, 500, 1)], payment_type='CREDIT')
        today = datetime.date.today()
        c1, c2 = make_partner('عميل ١', opening_balance=D('250'), opening_balance_date=today), make_partner('عميل ٢')
        a = make_invoice(w, lines=[(w.product, 1, 900)], payment_type='CREDIT', partner=c1)
        make_invoice(w, lines=[(w.product, 1, 400)], payment_type='CREDIT', partner=c2)
        make_invoice(w, invoice_type='RETURN_SALE', lines=[(w.product, 1, 50)], payment_type='CREDIT', partner=c2)
        v = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D('700'), partner=c1,
                                   account=c1.receivable_account, payment_method=Voucher.CASH, treasury=w.treasury,
                                   branch=w.branch, date=today, description='تحصيل')
        v.confirm_voucher()
        allocate(v, {a.pk: D('500')}, w.admin)
        unallocate(v, a, D('200'), w.admin, reason='جزء')
        partners = list(Partner.objects.all())
        balances = batch_get_partners_balances(partner_qs=Partner.objects.all())
        for kind, sign in (('SALE', 1), ('PURCHASE', -1)):
            for pid, d in open_invoices(partners, kind).items():
                self.assertEqual(d['open_total'] - d['on_account'] + d['not_on_invoices'], d['balance'])
                self.assertEqual(d['balance'], sign * (balances.get(pid) or {}).get('final_balance', D('0')))
        assertInventoryMatchesLedger(self)
