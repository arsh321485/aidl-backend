from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('google_classroom', '0010_schoolsetup'),
    ]

    operations = [
        migrations.AddField(
            model_name='aidlclass',
            name='renewals',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
