from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("shop", "0001_initial")]

    operations = [
        migrations.RenameField("customer", "email", "email_address"),
        migrations.AddField("customer", "phone", models.CharField(max_length=20, null=True)),
    ]
