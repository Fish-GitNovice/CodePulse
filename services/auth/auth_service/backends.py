from django.contrib.auth.backends import ModelBackend
from django.db.models import Q
from .models import User


class UsernameOrPhoneBackend(ModelBackend):
    # Keep the import path so existing Django sessions remain valid after migration.
    def authenticate(self, request, username=None, password=None, **kwargs):
        if not username or password is None:
            return None
        user = User.objects.filter(Q(username__iexact=username) | Q(email__iexact=username)).first()
        if user is None:
            User().set_password(password)  # Match password hashing work for unknown users.
        elif user.check_password(password) and self.user_can_authenticate(user):
            return user
