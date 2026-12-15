from django import forms
from .models import Equipment, Rental
from apps.tenant.accounting.models import Treasury, EWallet

class EquipmentForm(forms.ModelForm):
    """A new equipment enters the asset register (its cost source like a fixed asset: opening / treasury / bank /
    supplier) and gets depreciation; editing an existing one changes its card only."""
    cost_source = forms.ChoiceField(label='مصدر التكلفة', required=False, initial='OPENING')
    treasury = forms.ModelChoiceField(queryset=None, required=False, label='الخزنة')
    bank_account = forms.ModelChoiceField(queryset=None, required=False, label='البنك')
    supplier = forms.ModelChoiceField(queryset=None, required=False, label='المورد (آجل)')
    purchase_date = forms.DateField(required=False, label='تاريخ الشراء',
                                    widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control bg-dark-glass text-white'}))
    useful_life_years = forms.DecimalField(required=False, initial=5, label='العمر الإنتاجي (سنين)',
                                           widget=forms.NumberInput(attrs={'class': 'form-control bg-dark-glass text-white', 'step': '0.5'}))

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        from apps.tenant.accounting.asset_services import ACQUISITION_SOURCES
        from apps.tenant.accounting.models import BankAccount, Treasury
        from apps.tenant.partners.models import Partner
        self.fields['cost_source'].choices = ACQUISITION_SOURCES
        self.fields['treasury'].queryset = Treasury.objects.business()
        self.fields['bank_account'].queryset = BankAccount.objects.all()
        self.fields['supplier'].queryset = Partner.objects.filter(partner_type__in=['SUPPLIER', 'BOTH'], is_active=True)
        from apps.tenant.accounting.money_access import limit_money_fields
        limit_money_fields(self, user, pays=('treasury', 'bank_account'))
        self.fields['treasury'].queryset = self.fields['treasury'].queryset.filter(pk__in=Treasury.objects.business().values('pk'))
        for name in ('cost_source', 'treasury', 'bank_account', 'supplier'):
            self.fields[name].widget.attrs['class'] = 'form-select bg-dark-glass text-white'
        if self.instance.pk:                         # the cost and its source are booked: the card only
            for name in ('cost_source', 'treasury', 'bank_account', 'supplier', 'purchase_date', 'useful_life_years',
                         'opening_balance_date'):
                self.fields.pop(name, None)
            self.fields['purchase_cost'].disabled = True

    def clean(self):
        data = super().clean()
        from apps.tenant.accounting.money_access import check_pays
        check_pays(self, self.user, *{'TREASURY': ('treasury',), 'BANK': ('bank_account',)}.get(data.get('cost_source'), ()))
        return data

    class Meta:
        model = Equipment
        fields = ['name', 'code', 'purchase_cost', 'daily_rate', 'is_active', 'opening_balance_date']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control bg-dark-glass text-white'}),
            'code': forms.TextInput(attrs={'class': 'form-control bg-dark-glass text-white'}),
            'purchase_cost': forms.NumberInput(attrs={'class': 'form-control bg-dark-glass text-white', 'step': '0.01'}),
            'daily_rate': forms.NumberInput(attrs={'class': 'form-control bg-dark-glass text-white', 'step': '0.01'}),
            'is_active': forms.CheckboxInput(attrs={'class': 'form-check-input bg-dark-glass'}),
            'opening_balance_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control bg-dark-glass text-white'}),
        }

class RentalForm(forms.ModelForm):
    class Meta:
        model = Rental
        fields = ['equipment', 'customer', 'start_date', 'days_rented', 'payment_method', 'treasury', 'ewallet']
        widgets = {
            'equipment': forms.Select(attrs={'class': 'form-select bg-dark-glass text-white'}),
            'customer': forms.Select(attrs={'class': 'form-select bg-dark-glass text-white'}),
            'start_date': forms.DateInput(attrs={'class': 'form-control bg-dark-glass text-white', 'type': 'date'}),
            'days_rented': forms.NumberInput(attrs={'class': 'form-control bg-dark-glass text-white', 'min': '1'}),
            'payment_method': forms.Select(attrs={'class': 'form-select bg-dark-glass text-white'}),
            'treasury': forms.Select(attrs={'class': 'form-select bg-dark-glass text-white'}),
            'ewallet': forms.Select(attrs={'class': 'form-select bg-dark-glass text-white'}),
        }

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)
        # Only show available equipment
        if not self.instance.pk:
            self.fields['equipment'].queryset = Equipment.objects.filter(status=Equipment.STATUS_AVAILABLE, is_active=True)
        if self.user is not None:
            from apps.tenant.accounting.forms import document_treasuries
            from apps.tenant.core.access import own_or_shared
            self.fields['treasury'].queryset = document_treasuries(self.user)
            self.fields['ewallet'].queryset = own_or_shared(EWallet.objects.all(), self.user)

    def clean(self):
        cleaned_data = super().clean()
        payment_method = cleaned_data.get('payment_method')
        if payment_method == Rental.PAYMENT_CASH and self.user:
            is_admin = self.user.is_superuser or (hasattr(self.user, 'employee_profile') and self.user.employee_profile.is_admin())
            from apps.tenant.invoicing.models import POSSession
            open_session = POSSession.objects.filter(user=self.user, status=POSSession.OPEN).first()
            if not open_session and not is_admin:
                raise forms.ValidationError({'payment_method': 'عذراً، يجب فتح وردية كاشير أولاً لتسجيل الإيجار النقدي (الكاش). يُرجى التوجه لشاشة نقطة البيع وفتح الوردية.'})
        return cleaned_data
