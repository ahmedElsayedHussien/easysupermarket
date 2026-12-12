from django.urls import path
from . import views
from . import dashboard_views

app_name = 'partners'
urlpatterns = [
    path('dashboard/', dashboard_views.partners_dashboard, name='dashboard'),
    path('suppliers/', views.supplier_list, name='supplier_list'),
    path('customers/', views.customer_list, name='customer_list'),
    path('aging/', views.aging_report, name='aging_report'),
    path('create/', views.partner_create, name='partner_create'),
    path('<int:pk>/edit/', views.partner_edit, name='partner_edit'),
    path('<int:pk>/suspension/', views.partner_suspension, name='partner_suspension'),
    path('ledger/', views.partner_ledger_index, name='partner_ledger_index'),
    path('<int:pk>/ledger/', views.partner_ledger, name='partner_ledger'),
    path('<int:pk>/invoices/', views.partner_invoices_statement, name='partner_invoices_statement'),
    path('<int:pk>/ledger/export-excel/', views.partner_ledger_export_excel, name='partner_ledger_export_excel'),
]
