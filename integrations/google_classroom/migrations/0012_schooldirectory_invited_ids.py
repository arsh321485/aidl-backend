from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('google_classroom', '0011_aidlclass_renewals'),
    ]

    operations = [
        migrations.AddField(
            model_name='schooldirectory',
            name='invited_ids',
            field=models.JSONField(blank=True, default=list),
        ),
    ]
