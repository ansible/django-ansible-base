from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ('dab_rbac', '0011_assignment_object_ansible_id'),
    ]

    operations = [
        migrations.AlterUniqueTogether(
            name='dabcontenttype',
            unique_together={('app_label', 'model'), ('service', 'model')},
        ),
    ]
