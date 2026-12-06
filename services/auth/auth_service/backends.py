from django.contrib.auth.backends import ModelBackend
from django.db.models import Q
from django.db.models.functions import Lower
from .models import User


class UsernameOrPhoneBackend(ModelBackend):
    # Keep the import path so existing Django sessions remain valid after migration.
    def authenticate(self, request, username=None, password=None, **kwargs):
        if not username or password is None:
            return None
        needle = username.lower()
        user = User.objects.alias(
            _u_lower=Lower("username"), _e_lower=Lower("email")
        ).filter(Q(_u_lower=needle) | Q(_e_lower=needle)).first()
        if user is None:
            User().set_password(password)  # Match password hashing work for unknown users.
        elif user.check_password(password) and self.user_can_authenticate(user):
            return user
