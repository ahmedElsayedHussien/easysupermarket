"""A product unit used by invoices / quotations / stock moves is never deleted (from the product screen's
formset or directly); a quotation line keeps its unit's factor like an invoice line."""
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase

from apps.tenant.core.tests.factories import build_world, make_invoice
from apps.tenant.inventory.forms import ProductUoMFormSet
from apps.tenant.inventory.models import ProductUoM, UnitOfMeasure


class UsedUnitTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        self.carton = ProductUoM.objects.create(product=self.w.product, uom=UnitOfMeasure.objects.create(name='كرتونة'),
                                                conversion_factor=D('12'))
        self.box = ProductUoM.objects.create(product=self.w.product, uom=UnitOfMeasure.objects.create(name='علبة'),
                                             conversion_factor=D('6'))

    def formset_deleting(self, unit):
        units = list(self.w.product.uoms.order_by('pk'))
        fs = ProductUoMFormSet(instance=self.w.product)
        data = {f'{fs.prefix}-TOTAL_FORMS': str(len(units)), f'{fs.prefix}-INITIAL_FORMS': str(len(units)),
                f'{fs.prefix}-MIN_NUM_FORMS': '0', f'{fs.prefix}-MAX_NUM_FORMS': '1000'}
        for i, u in enumerate(units):
            data.update({f'{fs.prefix}-{i}-id': str(u.pk), f'{fs.prefix}-{i}-uom': str(u.uom_id),
                         f'{fs.prefix}-{i}-conversion_factor': str(u.conversion_factor),
                         f'{fs.prefix}-{i}-barcode': u.barcode or '', f'{fs.prefix}-{i}-product': str(self.w.product.pk)})
            if u.is_base:
                data[f'{fs.prefix}-{i}-is_base'] = 'on'
            if u.pk == unit.pk:
                data[f'{fs.prefix}-{i}-DELETE'] = 'on'
        return ProductUoMFormSet(data, instance=self.w.product)

    def test_a_unit_used_in_an_invoice_is_not_deleted(self):
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 2, 40)], payment_type='CREDIT',
                     confirm=False)
        from apps.tenant.invoicing.models import InvoiceLine
        InvoiceLine.objects.filter(invoice__invoice_type='PURCHASE').update(uom=self.carton)
        fs = self.formset_deleting(self.carton)
        self.assertFalse(fs.is_valid())
        self.assertIn('مستخدمة', ' '.join(fs.non_form_errors()))
        with self.assertRaisesMessage(ValidationError, 'مستخدمة'):
            self.carton.delete()
        self.assertTrue(ProductUoM.objects.filter(pk=self.carton.pk).exists())

    def test_an_unused_unit_is_deleted(self):
        fs = self.formset_deleting(self.box)
        self.assertTrue(fs.is_valid(), fs.non_form_errors())
        fs.save()
        self.assertFalse(ProductUoM.objects.filter(pk=self.box.pk).exists())

    def test_a_unit_used_in_a_quotation_is_not_deleted_and_the_line_keeps_its_factor(self):
        from apps.tenant.invoicing.models import Quotation, QuotationLine
        q = Quotation.objects.create(partner=self.w.customer, branch=self.w.branch, warehouse=self.w.warehouse)
        line = QuotationLine.objects.create(quotation=q, product=self.w.product, quantity=D('2'), unit_price=D('100'),
                                            uom=self.carton)
        self.assertEqual((line.conversion_factor, line.base_quantity), (D('12'), D('24')))
        with self.assertRaisesMessage(ValidationError, 'مستخدمة'):
            self.carton.delete()
        ProductUoM.objects.filter(pk=self.carton.pk).update(conversion_factor=D('10'))   # the unit changes later
        line.refresh_from_db()
        self.assertEqual((line.conversion_factor, line.base_quantity), (D('12'), D('24')))   # the quotation does not

    def test_the_migration_fills_existing_quotation_lines(self):
        import importlib
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        from apps.tenant.invoicing.models import Quotation, QuotationLine
        q = Quotation.objects.create(partner=self.w.customer, branch=self.w.branch, warehouse=self.w.warehouse)
        line = QuotationLine.objects.create(quotation=q, product=self.w.product, quantity=D('1'), unit_price=D('5'),
                                            uom=self.box)
        QuotationLine.objects.filter(pk=line.pk).update(conversion_factor=None)            # as before the field
        historical = MigrationExecutor(connection).loader.project_state(
            ('invoicing', '0044_quotationline_conversion_factor')).apps
        importlib.import_module('apps.tenant.invoicing.migrations.0044_quotationline_conversion_factor') \
            .fill_factors(historical, None)
        line.refresh_from_db()
        self.assertEqual(line.conversion_factor, D('6'))
