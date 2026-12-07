from django.contrib.auth.hashers import make_password
from django.db import migrations


def create_default_super_admin(apps, schema_editor):
    CustomUser = apps.get_model('accounts', 'CustomUser')
    user, created = CustomUser.objects.get_or_create(
        username='gregen',
        defaults={
            'role': 'super_admin',
            'is_staff': True,
            'is_superuser': True,
            'is_active': True,
            'password': make_password('gregenadmin@calicut'),
        },
    )
    if not created:
        user.role = 'super_admin'
        user.is_staff = True
        user.is_superuser = True
        user.is_active = True
        user.password = make_password('gregenadmin@calicut')
        user.save()


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0002_alter_customuser_role'),
    ]

    operations = [
        migrations.RunPython(create_default_super_admin, migrations.RunPython.noop),
    ]
