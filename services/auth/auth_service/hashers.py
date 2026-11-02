"""Import existing account hashes without reading or recovering passwords."""
import hashlib
import hmac
from django.contrib.auth.hashers import BasePasswordHasher, mask_hash


class LegacyScryptHasher(BasePasswordHasher):
    algorithm = "codepulse_scrypt"

    def verify(self, password, encoded):
        try:
            _, salt, expected = encoded.split("$")
            digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1, dklen=32)
            return hmac.compare_digest(digest.hex(), expected)
        except (ValueError, TypeError):
            return False

    def safe_summary(self, encoded):
        algorithm, salt, digest = encoded.split("$")
        return {"algorithm": algorithm, "salt": mask_hash(salt), "hash": mask_hash(digest)}

    def must_update(self, encoded):
        return True

    def harden_runtime(self, password, encoded):
        pass
