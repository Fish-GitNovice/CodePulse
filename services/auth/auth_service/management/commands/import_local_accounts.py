"""Read-only source, atomic destination, preview by default, preserve stable user IDs."""
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from auth_service.models import User


class Command(BaseCommand):
    help = "Preview or import users.sqlite3 accounts; existing records are never overwritten"

    def add_arguments(self, parser):
        parser.add_argument("source", type=Path)
        parser.add_argument("--apply", action="store_true", help="Write after validating all source rows")

    def handle(self, *args, **options):
        path = options["source"].resolve()
        if not path.is_file():
            raise CommandError("Source database does not exist")
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                rows = db.execute("SELECT uid, username, phone, nickname, salt, password_hash, created_at FROM users").fetchall()
        except sqlite3.Error as exc:
            raise CommandError("Source database schema is invalid") from exc
        added = skipped = 0
        try:
            with transaction.atomic():
                for row in rows:
                    if row["uid"] in {"u-1001", "u-2002"}:
                        skipped += 1  # Reference-service demo users have a public test password.
                        continue
                    if (not row["username"] or len(row["username"]) > 150
                            or not row["uid"] or len(row["uid"]) > 64 or len(row["salt"]) != 16
                            or len(row["password_hash"]) != 32):
                        raise CommandError("Invalid source account; no accounts imported")
                    existing = User.objects.filter(Q(pk=row["uid"]) | Q(legacy_phone=row["phone"])
                                                   | Q(username__iexact=row["username"])).first()
                    if existing:
                        if (existing.pk, existing.username, existing.legacy_phone) != (row["uid"], row["username"], row["phone"]):
                            raise CommandError("Conflicting account; no accounts imported")
                        skipped += 1
                        continue
                    User.objects.create(id=row["uid"], username=row["username"], legacy_phone=row["phone"],
                        nickname=row["nickname"], date_joined=datetime.fromtimestamp(row["created_at"], tz=timezone.utc),
                        password=f"codepulse_scrypt${bytes(row['salt']).hex()}${bytes(row['password_hash']).hex()}")
                    added += 1
                if not options["apply"]:
                    transaction.set_rollback(True)
        except (ValueError, TypeError, OverflowError) as exc:
            raise CommandError("Invalid source account; no accounts imported") from exc
        self.stdout.write(f"{'Imported' if options['apply'] else 'Preview (no changes)'}: {added}; skipped: {skipped}")
