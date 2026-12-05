"""مراجعة المحاسبة 1/5 — البنود 2–7: كود الحساب ونوعه وأبوه، القيد العكسي (حسابات موقوفة، تاريخه)، والقيد اليدوي
(الكل أو مفيش، والمسودات القديمة)."""
import datetime
from decimal import Decimal as D
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.accounting.models import Account, JournalEntry, JournalItem
from apps.tenant.core.tests.factories import (account, assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_user)


def leaf(code, name='حساب تجربة', parent='1100', kind=Account.ASSET):
    return Account.objects.create(code=code, name=name, account_type=kind, parent=account(parent))


def post_entry(debit, credit, amount='10', date=None):
    e = JournalEntry.objects.create(date=date or timezone.localdate(), description='تجربة')
    JournalItem.objects.create(entry=e, account=debit, debit=D(amount), credit=D('0'))
    JournalItem.objects.create(entry=e, account=credit, debit=D('0'), credit=D(amount))
    e.post()
    return e


class AccountCodeTests(TestCase):
    """2) the code is locked by postings, a default-chart code, or a mapping — the name stays editable."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_the_inventory_code_is_refused_its_name_is_not(self):
        acc = account('1140')
        acc.code = '1141'
        with self.assertRaisesMessage(ValidationError, 'شجرة الحسابات الأساسية'):
            acc.save()
        acc = account('1140')
        acc.name = 'المخزون السلعي'
        acc.save()
        self.assertEqual(account('1140').name, 'المخزون السلعي')

    def test_postings_or_a_mapping_lock_the_code_a_free_account_does_not(self):
        from apps.tenant.accounting.account_mapping import clear_cache
        from apps.tenant.accounting.models import AccountMapping
        used = leaf('1197')
        post_entry(used, account('3100'))
        used.code = '1198'
        with self.assertRaisesMessage(ValidationError, 'عليه حركات'):
            used.save()
        mapped = leaf('1199')
        AccountMapping.objects.update_or_create(code='1145', defaults={'account': mapped})
        clear_cache()
        self.addCleanup(clear_cache)
        mapped.code = '1189'
        with self.assertRaisesMessage(ValidationError, 'ربط الحسابات'):
            mapped.save()
        free = leaf('1188')
        free.code = '1187'
        free.save()
        self.assertTrue(Account.objects.filter(code='1187').exists())

    def test_the_screen_disables_a_locked_code(self):
        from apps.tenant.accounting.forms import AccountForm
        self.assertTrue(AccountForm(instance=account('1140')).fields['code'].disabled)
        self.assertFalse(AccountForm(instance=leaf('1188')).fields['code'].disabled)

    def test_setup_never_recreates_a_default_whose_operation_is_mapped(self):
        from apps.tenant.accounting.models import AccountMapping
        from apps.tenant.core.management.commands.setup_chart_of_accounts import setup_chart_of_accounts_data
        other = leaf('1196', 'ضريبة خصم من المنبع (حساب تاني)')
        post_entry(other, account('3100'))
        AccountMapping.objects.update_or_create(code='1155', defaults={'account': other})
        Account.objects.filter(code='1155').delete()
        setup_chart_of_accounts_data()
        self.assertFalse(Account.objects.filter(code='1155').exists())


class AccountTypeAndParentTests(TestCase):
    """3) the type (or a move under a parent of another type) is locked by postings in the subtree; 4) a parent never
    has postings of its own."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_the_type_is_locked_by_its_own_postings_or_a_child_s(self):
        acc = leaf('1197')
        post_entry(acc, account('3100'))
        acc.account_type = Account.EXPENSE
        with self.assertRaisesMessage(ValidationError, 'نوع الحساب مقفول'):
            acc.save()
        group = Account.objects.create(code='1300', name='مجموعة', account_type=Account.ASSET, parent=account('1000'))
        child = Account.objects.create(code='1301', name='فرعي', account_type=Account.ASSET, parent=group)
        post_entry(child, account('3100'))
        group = Account.objects.get(pk=group.pk)
        group.account_type = Account.LIABILITY
        with self.assertRaisesMessage(ValidationError, 'نوع الحساب مقفول'):
            group.save()
        free = leaf('1188')
        free.account_type = Account.EXPENSE
        free.save()

    def test_a_move_under_a_parent_of_another_type_follows_the_same_rule(self):
        acc = leaf('1197')
        post_entry(acc, account('3100'))
        acc = Account.objects.get(pk=acc.pk)
        acc.parent = account('5200') if Account.objects.filter(code='5200').exists() else account('5000')
        with self.assertRaisesMessage(ValidationError, 'نوع الحساب مقفول'):
            acc.save()
        acc = Account.objects.get(pk=acc.pk)
        acc.parent = account('1200')                                   # same type: fine
        acc.save()

    def test_an_account_with_postings_is_never_a_parent(self):
        from apps.tenant.accounting.forms import AccountForm
        used = leaf('1197')
        post_entry(used, account('3100'))
        with self.assertRaisesMessage(ValidationError, 'مينفعش يبقى حساب أب'):
            Account.objects.create(code='1197001', name='تحته', account_type=Account.ASSET, parent=used)
        self.assertFalse(AccountForm().fields['parent'].queryset.filter(pk=used.pk).exists())
        moved = leaf('1188')
        moved.parent = used
        with self.assertRaisesMessage(ValidationError, 'مينفعش يبقى حساب أب'):
            moved.save()


class ReversalTests(TestCase):
    """5) a reversal posts on a stopped account; 6) its date is never before the original's."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_cancelling_a_document_whose_account_was_stopped_since(self):
        from apps.tenant.services.invoice_service import cancel_invoice
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 10, 4)], payment_type='CREDIT')
        sale = make_invoice(self.w, lines=[(self.w.product, 1, 10)], payment_type='CREDIT')
        Account.objects.filter(code='4110').update(is_active=False)            # the sales account stopped
        cancel_invoice(sale.id, user=self.w.admin)
        sale.refresh_from_db()
        self.assertEqual(sale.status, 'CANCELLED')
        assertInventoryMatchesLedger(self)

    def test_a_normal_entry_still_refuses_a_stopped_account(self):
        acc = leaf('1197')
        Account.objects.filter(pk=acc.pk).update(is_active=False)
        with self.assertRaisesMessage(ValidationError, 'حساب موقوف'):
            post_entry(Account.objects.get(pk=acc.pk), account('3100'))

    def test_the_reversal_date(self):
        from apps.tenant.services.journal_service import reverse_journal_entry
        today = timezone.localdate()
        later = post_entry(account('1195'), account('3100'), date=today + datetime.timedelta(days=3))
        with self.assertRaisesMessage(ValidationError, 'قبل تاريخ القيد الأصلي'):
            reverse_journal_entry(later, reason='x', date=today)
        self.assertEqual(reverse_journal_entry(later, reason='x').date, today + datetime.timedelta(days=3))
        earlier = post_entry(account('1195'), account('3100'), date=today - datetime.timedelta(days=3))
        self.assertEqual(reverse_journal_entry(earlier, reason='x').date, today)


class ManualEntryAllOrNothingTests(TestCase):
    """7) a manual entry is saved and posted, or nothing is kept; old drafts: a filter and the admin deletes them."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.accountant = make_user(role='ACCOUNTANT', branch=cls.w.branch,
                                   perms=('accounting.add_journalentry', 'accounting.view_journalentry'))

    def data(self, description='manual'):
        return {'date': timezone.localdate().isoformat(), 'description': description,
                'items-TOTAL_FORMS': '2', 'items-INITIAL_FORMS': '0',
                'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000',
                'items-0-account': account('1195').pk, 'items-0-debit': '10', 'items-0-credit': '0',
                'items-1-account': account('3100').pk, 'items-1-debit': '0', 'items-1-credit': '10'}

    def test_a_failed_posting_keeps_nothing_and_the_lines_come_back(self):
        login(self.client, self.accountant)
        with mock.patch.object(JournalEntry, 'post', side_effect=ValidationError('سبب الرفض')):
            r = self.client.post(reverse('accounting:journal_create'), self.data('will fail'))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'القيد ماتحفظش')
        self.assertContains(r, 'سبب الرفض')
        self.assertEqual(r.context['items_formset'].forms[0]['debit'].value(), '10')
        self.assertFalse(JournalEntry.objects.filter(description='will fail').exists())

    def test_a_good_entry_posts_and_the_accountant_sees_the_list(self):
        login(self.client, self.accountant)
        r = self.client.post(reverse('accounting:journal_create'), self.data('good'))
        self.assertRedirects(r, reverse('accounting:journal_list'), fetch_redirect_response=False)
        self.assertEqual(JournalEntry.objects.get(description='good').status, JournalEntry.POSTED)
        self.assertEqual(self.client.get(reverse('accounting:journal_list')).status_code, 200)

    def test_old_drafts_a_filter_and_the_admin_deletes_them(self):
        draft = JournalEntry.objects.create(date=timezone.localdate(), description='old draft')
        posted = post_entry(account('1195'), account('3100'))
        login(self.client, self.w.admin)
        listed = self.client.get(reverse('accounting:journal_list'), {'status': 'DRAFT'}).context['entries']
        self.assertEqual([e.pk for e in listed], [draft.pk])
        url = reverse('accounting:journal_delete_draft', args=[posted.pk])
        self.client.post(url)
        self.assertTrue(JournalEntry.objects.filter(pk=posted.pk).exists())          # posted: never
        login(self.client, self.accountant)
        self.client.post(reverse('accounting:journal_delete_draft', args=[draft.pk]))
        self.assertTrue(JournalEntry.objects.filter(pk=draft.pk).exists())           # admin only
        login(self.client, self.w.admin)
        self.client.post(reverse('accounting:journal_delete_draft', args=[draft.pk]))
        self.assertFalse(JournalEntry.objects.filter(pk=draft.pk).exists())
