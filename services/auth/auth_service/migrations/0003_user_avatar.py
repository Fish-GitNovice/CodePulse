from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("auth_service", "0002_email_password_accounts")]
    operations = [migrations.AddField(
        model_name="user", name="avatar_url", field=models.TextField(blank=True, default=""))]
