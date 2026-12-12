from django.contrib import admin
from .models import Partner

@admin.register(Partner)
class PartnerAdmin(admin.ModelAdmin):
    list_display = ('name', 'partner_type', 'phone', 'is_active', 'outstanding_balance')
    list_filter = ('partner_type', 'is_active')
    search_fields = ('name', 'phone')
