from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('google_workspace', '0002_admin_center_progress'),
    ]

    operations = [
        migrations.AddField(
            model_name='workspaceinvite',
            name='outside',
            field=models.BooleanField(default=False),
        ),
    ]
