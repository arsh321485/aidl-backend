from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0041_reward_offer"),
    ]

    operations = [
        migrations.AddField(
            model_name="aidluser",
            name="licence_renewed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
