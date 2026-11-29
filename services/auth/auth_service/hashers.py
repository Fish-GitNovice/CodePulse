"""Import existing account hashes without reading or recovering passwords."""
import hashlib
import hmac
from django.contrib.auth.hashers import BasePasswordHasher, mask_hash


class LegacyScryptHasher(BasePasswordHasher):
    algorithm = "codepulse_scrypt"

    def verify(self, password, encoded):
        try:
            parts = encoded.split("$")
            if len(parts) == 4 and parts[1] == "s2":
                _, _, salt, expected = parts
                digest = hashlib.scrypt(
                    password.encode("utf-8"), salt=bytes.fromhex(salt),
                    n=131072, r=8, p=1, maxmem=256 * 1024 * 1024, dklen=32,
                )
            elif len(parts) == 3:
                _, salt, expected = parts
                digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1, dklen=32)
            else:
                return False
            return hmac.compare_digest(digest.hex(), expected)
        except (ValueError, TypeError):
            return False

    def safe_summary(self, encoded):
        parts = encoded.split("$")
        if len(parts) == 4 and parts[1] == "s2":
            algorithm, _, salt, digest = parts
        else:
            algorithm, salt, digest = parts
        return {"algorithm": algorithm, "salt": mask_hash(salt), "hash": mask_hash(digest)}

    def must_update(self, encoded):
        return True

    def harden_runtime(self, password, encoded):
        pass
