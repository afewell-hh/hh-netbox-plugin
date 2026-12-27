from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('netbox_hedgehog', '0059_interchange_audit_created'),
    ]

    operations = [
        migrations.AddField(
            model_name='planserverconnection',
            name='rack_policy',
            field=models.CharField(blank=True, default='', max_length=16),
        ),
    ]
