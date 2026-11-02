from django.contrib.sessions.models import Session
from django.core.management.base import BaseCommand
from django.utils import timezone

from auth_service.models import Grant, RateBucket, Ticket


class Command(BaseCommand):
    help = "Remove expired login tickets, rate buckets, grants and browser sessions"

    def handle(self, *args, **options):
        now = timezone.now()
        for model, field in [(Ticket, "expires"), (RateBucket, "resets"),
                             (Grant, "refresh_expires"), (Session, "expire_date")]:
            count, _ = model.objects.filter(**{field + "__lt": now}).delete()
            self.stdout.write(f"{model.__name__}: {count}")
