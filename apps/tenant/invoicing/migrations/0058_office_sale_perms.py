from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('invoicing', '0057_bonus_max_and_lookback'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='invoice',
            options={'ordering': ['-date', '-created_at'], 'permissions': [('add_purchase_invoice', 'إنشاء فواتير ومرتجعات الشراء'), ('add_sales_return', 'عمل مرتجع مبيعات'), ('add_sales_return_no_invoice', 'مرتجع مبيعات بدون فاتورة (رصيد أول المدة)'), ('cancel_invoice', 'إلغاء فاتورة مرحلة'), ('add_rep_shortage_invoice', 'فاتورة عجز مندوب (بيع عجز العربية / توالفها على «عجز مبيعات»)'), ('view_rep_shortage_report', 'تقرير فواتير عجز المناديب (مبالغ على موظفين بأسمائهم)'), ('override_overdue_block', 'تجاوز منع الآجل لعميل عنده فواتير متأخرة'), ('add_office_sale', 'فاتورة بيع من المكتب'), ('change_office_sale_price', 'تعديل السعر في فاتورة بيع المكتب')], 'verbose_name': 'فاتورة', 'verbose_name_plural': 'الفواتير'},
        ),
    ]
