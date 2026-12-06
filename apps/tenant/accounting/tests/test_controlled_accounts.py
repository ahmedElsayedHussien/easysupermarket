"""مراجعة المحاسبة 1/5 — بند 1: الحسابات المحكومة في القيد اليدوي (المخزون، خزن المناديب، الشيكات)."""
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from apps.tenant.accounting.models import Account, JournalEntry
from apps.tenant.core.tests.factories import account, add_perms, build_world, login, make_treasury, make_user


class ControlledAccountsTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.accountant = make_user(role='ACCOUNTANT', branch=cls.w.branch, perms=('accounting.add_journalentry',))

    def post(self, user, debit_account, credit_account, description='manual', amount='10'):
        login(self.client, user)
        return self.client.post(reverse('accounting:journal_create'), {
            'date': '2026-12-01', 'description': description,
            'items-TOTAL_FORMS': '2', 'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000',
            'items-0-account': debit_account.pk, 'items-0-debit': amount, 'items-0-credit': '0',
            'items-1-account': credit_account.pk, 'items-1-debit': '0', 'items-1-credit': amount,
        })

    def fresh(self, user):
        return type(user).objects.get(pk=user.pk)

    def test_the_screen_is_open_to_the_permission_not_only_the_admin(self):
        login(self.client, self.accountant)
        self.assertEqual(self.client.get(reverse('accounting:journal_create')).status_code, 200)
        login(self.client, self.w.cashier)                        # no add_journalentry
        self.assertEqual(self.client.get(reverse('accounting:journal_create')).status_code, 302)

    def test_an_ordinary_manual_entry_still_posts(self):
        self.post(self.accountant, account('1195'), account('3100'), description='ordinary')
        self.assertEqual(JournalEntry.objects.get(description='ordinary').status, JournalEntry.POSTED)

    def test_a_manual_entry_on_inventory_is_refused_and_nothing_is_saved(self):
        r = self.post(self.accountant, account('1140'), account('3100'), description='on stock')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'بيتحكم فيه السيستم من مستنداته')
        self.assertContains(r, 'تسوية مخزون')
        self.assertFalse(JournalEntry.objects.filter(description='on stock').exists())

    def test_with_the_permission_it_posts_with_a_warning_and_is_logged(self):
        from apps.tenant.core.models import AuditLog
        add_perms(self.accountant, 'accounting.post_to_controlled_accounts')
        user = self.fresh(self.accountant)
        r = self.post(user, account('1140'), account('3100'), description='stock fix')
        entry = JournalEntry.objects.get(description='stock fix')
        self.assertEqual(entry.status, JournalEntry.POSTED)
        self.assertIn('بيتحكم فيه السيستم', ' '.join(str(m) for m in r.wsgi_request._messages))
        log = AuditLog.objects.filter(object_id=str(entry.pk), user=user).latest('id')
        self.assertIn('قيد يدوي على حساب بيتحكم فيه السيستم', log.changes)

    def test_the_cheque_accounts_and_a_rep_cash_box_are_controlled(self):
        from apps.tenant.invoicing.models import SalesRep
        box = make_treasury(self.w.branch)
        self.assertIsNotNone(box.account_id)
        rep_user = make_user(role='SALES_REP', branch=self.w.branch)
        SalesRep.objects.create(employee=rep_user.employee_profile, treasury=box)
        for acc, why in ((account('1185'), 'الشيكات'), (account('2170'), 'الشيكات'), (box.account, 'خزنة مندوب')):
            r = self.post(self.accountant, acc, account('3100'), description=f'on {acc.code}')
            self.assertContains(r, why)
            self.assertFalse(JournalEntry.objects.filter(description=f'on {acc.code}').exists())

    def test_the_maintenance_wip_account_is_controlled(self):
        r = self.post(self.accountant, account('1146'), account('3100'), description='on wip')
        self.assertContains(r, 'صيانة تحت التنفيذ')
        self.assertFalse(JournalEntry.objects.filter(description='on wip').exists())

    def test_the_account_mapped_for_inventory_is_controlled_too(self):
        from apps.tenant.accounting.account_mapping import clear_cache
        from apps.tenant.accounting.models import AccountMapping
        other = Account.objects.create(code='1149', name='مخزون تاني', account_type=Account.ASSET,
                                       parent=account('1100'))
        AccountMapping.objects.update_or_create(code='1140', defaults={'account': other})
        clear_cache()
        self.addCleanup(clear_cache)
        r = self.post(self.accountant, other, account('3100'), description='mapped stock')
        self.assertContains(r, 'تسوية مخزون')
        self.assertFalse(JournalEntry.objects.filter(description='mapped stock').exists())

    def test_the_account_list_marks_them(self):
        login(self.client, self.accountant)
        field = self.client.get(reverse('accounting:journal_create')).context['items_formset'].forms[0] \
            .fields['account']
        self.assertIn('محتاج صلاحية', field.label_from_instance(account('1140')))
        self.assertNotIn('🔒', field.label_from_instance(account('1195')))
        add_perms(self.accountant, 'accounting.post_to_controlled_accounts')
        login(self.client, self.fresh(self.accountant))
        r = self.client.get(reverse('accounting:journal_create'))
        field = r.context['items_formset'].forms[0].fields['account']
        self.assertTrue(field.queryset.filter(code='1140').exists())
        self.assertIn('🔒', field.label_from_instance(account('1140')))
        self.assertNotIn('🔒', field.label_from_instance(account('1195')))
        self.assertContains(r, 'بيتحكم فيها السيستم من مستنداته')

    def test_the_permission_is_in_the_catalog_and_in_no_role_default(self):
        from apps.tenant.core.permission_catalog import ALL_PERMS, ROLE_DEFAULTS
        self.assertIn('accounting.post_to_controlled_accounts', ALL_PERMS)
        self.assertEqual([r for r, codes in ROLE_DEFAULTS.items() if 'accounting.post_to_controlled_accounts' in codes],
                         [])
        self.assertIn('accounting.add_journalentry', ROLE_DEFAULTS['ACCOUNTANT'])
