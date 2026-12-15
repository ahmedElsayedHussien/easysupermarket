from django.urls import path

from . import composite_views, statements_views, views

app_name = 'advanced_reports'

urlpatterns = [
    path('', views.index, name='index'),
    path('statements/', statements_views.statements, name='statements'),
    path('statements/ratios/', statements_views.statements_ratios, name='statements_ratios'),
    path('statements/save/', statements_views.statements_save, name='statements_save'),
    path('statements/apply-defaults/', statements_views.statements_apply_defaults,
         name='statements_apply_defaults'),
    path('c/<slug:key>/', composite_views.composite, name='composite'),
    path('r/<slug:key>/', views.preset, name='preset'),
    path('s/<slug:dataset>/', views.source, name='source'),
    path('s/<slug:dataset>/options/<slug:dim>/', views.options, name='options'),
    path('saved/new/', views.save, name='save'),
    path('saved/<int:pk>/', views.saved, name='saved'),
    path('saved/<int:pk>/update/', views.saved_update, name='saved_update'),
    path('saved/<int:pk>/delete/', views.saved_delete, name='saved_delete'),
]
