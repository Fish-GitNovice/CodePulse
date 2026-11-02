from django.db import migrations, models
from django.db.models.functions import Lower


class Migration(migrations.Migration):
    dependencies = [("auth_service", "0001_initial")]
    operations = [
        migrations.RenameField(model_name="user", old_name="phone", new_name="legacy_phone"),
        migrations.AlterField(model_name="user", name="legacy_phone",
                              field=models.CharField(max_length=11, unique=True, null=True, blank=True)),
        migrations.AddConstraint(model_name="user", constraint=models.UniqueConstraint(
            Lower("email"), condition=~models.Q(email=""), name="auth_email_lower_unique")),
        migrations.DeleteModel(name="Challenge"),
    ]
