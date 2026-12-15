"""Uploaded files: one folder per company, served only through the checked view (core.media)."""
import io
import os
import shutil
import tempfile

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.test import TestCase, override_settings

from apps.tenant.core.media import tenant_folder
from apps.tenant.core.tests.factories import add_perms, build_world, login, make_user


class MediaTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.clerk = make_user(role='CASHIER', branch=cls.w.branch)
        cls.owner = make_user(role='CASHIER', branch=cls.w.branch)

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        patcher = override_settings(MEDIA_ROOT=self.root)
        patcher.enable()
        self.addCleanup(patcher.disable)
        self.folder = tenant_folder()

    def put(self, name, data=b'file-bytes'):
        path = os.path.join(self.root, *name.split('/'))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as fh:
            fh.write(data)
        return name

    def get(self, name, user=None):
        if user is not None:
            login(self.client, user)
        return self.client.get('/media/' + name)

    def product_image(self):
        name = self.put(f'{self.folder}/products/p.webp')
        type(self.w.product).objects.filter(pk=self.w.product.pk).update(image=name)
        return name

    def employee_doc(self, filename='id.pdf'):
        from apps.tenant.hr.models import EmployeeDocument
        name = self.put(f'{self.folder}/employee_docs/{filename}', b'<html>x</html>' if filename.endswith('.html') else b'%PDF')
        EmployeeDocument.objects.create(employee=self.owner.employee_profile, doc_type='ID', file=name)
        return name

    # -- storage ------------------------------------------------------------------------------
    def test_new_uploads_go_under_the_company_folder(self):
        name = default_storage.save('products/new.webp', ContentFile(b'x'))
        self.assertTrue(name.startswith(f'{self.folder}/products/'), name)
        self.assertTrue(os.path.isfile(os.path.join(self.root, self.folder, 'products', os.path.basename(name))))
        from apps.tenant.hr.models import EmployeeDocument
        doc = EmployeeDocument(employee=self.owner.employee_profile, doc_type='ID')
        doc.file.save('card.pdf', ContentFile(b'%PDF'), save=True)
        self.assertTrue(doc.file.name.startswith(f'{self.folder}/employee_docs/'), doc.file.name)
        self.assertEqual(self.get(doc.file.name, self.owner).status_code, 200)

    # -- the checks ---------------------------------------------------------------------------
    def test_anonymous_is_sent_to_login(self):
        r = self.get(self.product_image())
        self.assertEqual(r.status_code, 302)
        self.assertIn('/login/', r['Location'])

    def test_product_image_for_any_user_of_the_company(self):
        r = self.get(self.product_image(), self.clerk)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(b''.join(r.streaming_content), b'file-bytes')

    def test_another_company_file_is_404(self):
        name = self.put('othercompany/products/p.webp')
        self.assertEqual(self.get(name, self.w.admin).status_code, 404)

    def test_paths_climbing_out_are_404(self):
        self.put('secret.txt')
        self.put(f'{self.folder}/products/p.webp')
        login(self.client, self.w.admin)
        for path in (f'{self.folder}/products/../../secret.txt', f'{self.folder}/../secret.txt',
                     f'{self.folder}/products/%2e%2e/%2e%2e/secret.txt', f'{self.folder}\\..\\secret.txt'):
            self.assertEqual(self.client.get('/media/' + path).status_code, 404, path)
        self.assertEqual(self.client.get('/media//' + os.path.join(self.root, 'secret.txt')).status_code, 404)

    def test_employee_document_needs_permission_or_ownership(self):
        name = self.employee_doc()
        self.assertEqual(self.get(name, self.clerk).status_code, 403)
        self.assertEqual(self.get(name, self.owner).status_code, 200)
        add_perms(self.clerk, 'hr.view_employeeprofile')
        self.assertEqual(self.get(name, self.clerk).status_code, 200)

    def test_cheque_needs_view_cheque(self):
        import datetime
        from apps.tenant.accounting.models import Cheque
        name = self.put(f'{self.folder}/cheques/c.webp')
        today = datetime.date.today()
        Cheque.objects.create(cheque_type='RECEIVABLE', cheque_number='1', amount=10, received_date=today, due_date=today,
                              partner=self.w.customer, treasury=self.w.treasury, attachment=name)
        self.assertEqual(self.get(name, self.clerk).status_code, 403)
        add_perms(self.clerk, 'accounting.view_cheque')
        self.assertEqual(self.get(name, self.clerk).status_code, 200)

    def test_html_is_downloaded_never_rendered(self):
        r = self.get(self.employee_doc('page.html'), self.w.admin)
        self.assertEqual(r.status_code, 200)
        self.assertIn('attachment', r['Content-Disposition'])

    def test_legacy_file_served_only_when_a_row_of_the_company_uses_it(self):
        name = self.put('products/old.webp')
        self.assertEqual(self.get(name, self.clerk).status_code, 404)
        type(self.w.product).objects.filter(pk=self.w.product.pk).update(image=name)
        self.assertEqual(self.get(name, self.clerk).status_code, 200)

    # -- moving the old files -----------------------------------------------------------------
    def test_move_media_to_tenants(self):
        name = self.put('products/old.webp')
        Product = type(self.w.product)
        Product.objects.filter(pk=self.w.product.pk).update(image=name)
        out = io.StringIO()
        call_command('move_media_to_tenants', '--dry-run', stdout=out)
        self.assertIn('هيتنقل 1', out.getvalue())
        self.assertEqual(Product.objects.get(pk=self.w.product.pk).image.name, name)

        call_command('move_media_to_tenants', stdout=io.StringIO())
        new = f'{self.folder}/products/old.webp'
        self.assertEqual(Product.objects.get(pk=self.w.product.pk).image.name, new)
        self.assertTrue(os.path.isfile(os.path.join(self.root, self.folder, 'products', 'old.webp')))
        self.assertFalse(os.path.exists(os.path.join(self.root, 'products', 'old.webp')))
        self.assertEqual(self.get(new, self.clerk).status_code, 200)
