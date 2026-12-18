from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0056_van_count_reason'),
    ]

    operations = [
        migrations.AddField(
            model_name='systemsetting',
            name='show_nav_damaged_goods',
            field=models.BooleanField(default=True, verbose_name='التالف'),
        ),
    ]
