from django import forms
from .models import UnitOfMeasure

class BaseGlassForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs['class'] = 'form-check-input bg-dark-glass'
            elif isinstance(field.widget, forms.Select):
                field.widget.attrs['class'] = 'form-select bg-dark-glass text-white'
            else:
                field.widget.attrs['class'] = 'form-control bg-dark-glass text-white'

class UnitOfMeasureForm(BaseGlassForm):
    class Meta:
        model = UnitOfMeasure
        fields = ['name', 'eta_code']

    def __init__(self, *args, **kwargs):
        from apps.tenant.einvoicing.units import unit_choices
        super().__init__(*args, **kwargs)
        # the ETA unit types file, as a list (a code typed by hand is checked against it too)
        field = self.fields['eta_code']
        from apps.tenant.einvoicing.units import UNKNOWN_UNIT
        self.fields['eta_code'] = forms.ChoiceField(choices=unit_choices(), required=False, label=field.label,
                                                    help_text='من قايمة وحدات منظومة الضرايب. فاضي = يتعرف من الاسم.',
                                                    error_messages={'invalid_choice': UNKNOWN_UNIT + '.'})
        self.fields['eta_code'].widget.attrs['class'] = 'form-select bg-dark-glass text-white'

from .models import Product, ProductUoM
from django.forms import inlineformset_factory

class ProductForm(BaseGlassForm):
    class Meta:
        model = Product
        fields = [
            'name', 'name_en', 'product_type', 'expense_account', 'has_imei', 'has_serial', 'barcode', 'sku', 'egs_code', 'gpc_code',
            'category', 'sale_price', 'min_sale_price', 'is_taxable',
            'min_stock_level', 'max_stock_level', 'is_active',
            'allow_negative_stock', 'has_expiry', 'description', 'image'
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if 'barcode' in self.fields:
            self.fields['barcode'].required = True
        if 'expense_account' in self.fields:              # a posting (leaf) expense account
            self.fields['expense_account'].queryset = self.fields['expense_account'].queryset.filter(
                children__isnull=True).order_by('code')
        if 'egs_code' in self.fields:
            self.fields['egs_code'].help_text = ('اختياري: اتركه فارغاً — يُرسل الصنف بكود EGS لفئته. '
                                                 'أكواد الفئات من: منظومة الضرائب ← تسجيل أكواد الأصناف.')
        if 'image' in self.fields:
            self.fields['image'].widget.attrs['accept'] = 'image/*'
            self.fields['image'].help_text = 'تُحوَّل الصورة تلقائياً إلى WebP خفيف (أقصى بُعد 800px).'

    IMAGE_MAX_BYTES = 15 * 1024 * 1024

    def clean(self):
        data = super().clean()
        if data.get('product_type') != 'SERVICE':
            data['expense_account'] = None                 # only a service carries one
        return data

    def clean_barcode(self):
        """The main barcode must not be another product's / unit's / extra barcode."""
        code = (self.cleaned_data.get('barcode') or '').strip() or None
        if code:
            from .barcodes import validate_main_barcode
            from django.core.exceptions import ValidationError as DjangoValidationError
            try:
                validate_main_barcode(code, product_id=self.instance.pk)
            except DjangoValidationError as e:
                raise forms.ValidationError(e.messages)
        return code

    def clean_image(self):
        from django.core.files.uploadedfile import UploadedFile
        img = self.cleaned_data.get('image')
        if img and isinstance(img, UploadedFile) and img.size > self.IMAGE_MAX_BYTES:
            raise forms.ValidationError('حجم الصورة يجب ألا يتجاوز 15 ميجابايت.')
        return img

class ProductUoMForm(BaseGlassForm):
    class Meta:
        model = ProductUoM
        fields = ['uom', 'conversion_factor', 'barcode', 'is_base']

class BaseProductUoMFormSet(forms.BaseInlineFormSet):
    """A unit used by invoices / quotations / stock moves cannot be deleted from the product screen."""

    def clean(self):
        super().clean()
        used = [form.instance.uom.name for form in self.deleted_forms
                if form.instance.pk and form.instance.is_used()]
        if used:
            raise forms.ValidationError(
                'الوحدة ' + '، '.join(f'«{n}»' for n in used) + ' مستخدمة في فواتير أو عروض أسعار أو حركات مخزون — '
                'مينفعش تتمسح. سيبها زي ما هي.')


ProductUoMFormSet = inlineformset_factory(
    Product,
    ProductUoM,
    formset=BaseProductUoMFormSet,
    form=ProductUoMForm,
    fields=['uom', 'conversion_factor', 'barcode', 'is_base'],
    extra=1,
    can_delete=True
)
