from django.urls import path

from . import views

app_name = 'advanced_reports'

urlpatterns = [
    path('', views.index, name='index'),
    path('r/<slug:key>/', views.preset, name='preset'),
    path('s/<slug:dataset>/', views.source, name='source'),
    path('s/<slug:dataset>/options/<slug:dim>/', views.options, name='options'),
    path('saved/new/', views.save, name='save'),
    path('saved/<int:pk>/', views.saved, name='saved'),
    path('saved/<int:pk>/update/', views.saved_update, name='saved_update'),
    path('saved/<int:pk>/delete/', views.saved_delete, name='saved_delete'),
]
