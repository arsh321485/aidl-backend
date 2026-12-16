from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0043_deletion_request'),
    ]

    operations = [
        migrations.AddField(
            model_name='rewardoffer',
            name='countries',
            field=models.CharField(blank=True, default='', max_length=400),
        ),
    ]
