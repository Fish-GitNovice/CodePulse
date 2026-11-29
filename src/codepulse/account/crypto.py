"""会话文件的字段级加密与密钥环。

为什么要自己写一层，而不用系统钥匙串直接存字符串：会话文件里除了两个令牌，
还有明文的时间、域名、账号列表——把整份文件塞进 DPAPI 会让文件不可读、不可
诊断，也没法做「加密失败但保留原文件」的降级。这里只加密敏感字段，其余照旧。

三层结构（与 ``docs/account-sso.md`` 记录的方案一致）：

```
protector（本机 DPAPI 保护的一份 32 字节密钥，对应上游的原生 protector）
   │  wrap（AES-256-GCM，framing=file）
   ▼
keyblob（<config>/account/keyblob，含 wrapped data key）
   │  unwrap
   ▼
data key（32 字节）──► 字段级 AES-256-GCM
```

两条必须守住的性质：

* **AAD 绑定用途、资源与字段路径**。把 ``auth.access_token`` 的密文搬到
  ``auth.refresh_token``，或把 A 账号会话里的密文搬到 B 账号文件里，解密都会
  失败。否则「换文件复活会话」就成立，登出标记也拦不住。
* **``keyId`` 先比后解**。密钥环被换掉时给出明确错误（``KeyMismatchError``），
  而不是一个笼统的 GCM 校验失败——前者能告诉用户「换机器了，重新登录」。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import sys
import threading
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .session import KeyMismatchError

SUITE = 1
KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16
# 密文在 JSON 里的标记键。见到它就按密文处理，没见到就当明文/空——迁移旧数据
# 时不需要另一套解析路径。
SEALED_MARK = "$sealed"

KEYBLOB_NAME = "keyblob"
PROTECTOR_NAME = "protector.bin"
PROTECTOR_PURPOSE = "codepulse-protector-v1"


# ── 基础 AEAD ───────────────────────────────────────────────────────────
def derive_key_id(key: bytes) -> str:
    """密钥标识：只暴露密钥的哈希前 8 字节，不泄露密钥本身。"""
    return hashlib.sha256(b"codepulse-key-id\x00" + key).hexdigest()[:16]


def field_aad(*, purpose: str, resource_id: str, field_path: str) -> bytes:
    """附加认证数据：用途 + 资源 + 字段路径 + 分帧方式。

    这里任何一个维度写错，都会变成「解密失败」而不是「解出别人的令牌」。
    """
    return f"codepulse-at-rest|v1|{purpose}|{resource_id}|{field_path}|framing=field".encode("utf-8")


def seal(key: bytes, plaintext: str, *, purpose: str, resource_id: str,
         field_path: str) -> dict:
    if len(key) != KEY_BYTES:
        raise ValueError("数据密钥长度必须是 32 字节")
    nonce = secrets.token_bytes(NONCE_BYTES)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"),
                                     field_aad(purpose=purpose, resource_id=resource_id,
                                               field_path=field_path))
    body, tag = ciphertext[:-TAG_BYTES], ciphertext[-TAG_BYTES:]
    return {
        SEALED_MARK: SUITE,
        "key_id": derive_key_id(key),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "auth_tag": base64.b64encode(tag).decode("ascii"),
        "ciphertext": base64.b64encode(body).decode("ascii"),
    }


def unseal(key: bytes, envelope: dict, *, purpose: str, resource_id: str,
           field_path: str) -> str:
    if not isinstance(envelope, dict) or SEALED_MARK not in envelope:
        raise ValueError("不是本方案的密文封装")
    if int(envelope.get(SEALED_MARK, 0)) != SUITE:
        raise ValueError(f"不支持的加密套件 {envelope.get(SEALED_MARK)}")
    key_id = str(envelope.get("key_id", ""))
    if key_id and key_id != derive_key_id(key):
        raise KeyMismatchError("密文与当前密钥不匹配")
    try:
        blob = (base64.b64decode(envelope["ciphertext"]) + base64.b64decode(envelope["auth_tag"]))
        return AESGCM(key).decrypt(base64.b64decode(envelope["nonce"]), blob,
                                   field_aad(purpose=purpose, resource_id=resource_id,
                                             field_path=field_path)).decode("utf-8")
    except (InvalidTag, KeyError, TypeError, ValueError) as exc:
        raise ValueError("密文校验失败或格式损坏") from exc


def is_sealed(value: Any) -> bool:
    return isinstance(value, dict) and SEALED_MARK in value


# ── protector：本机密钥的保管者 ─────────────────────────────────────────
class _WindowsDpapi:
    """DPAPI 的最小绑定。

    只用 ``CryptProtectData`` / ``CryptUnprotectData`` 两个函数，不引第三方包：
    protector 的作用是「同机同用户的进程能读，换台机器读不了」，DPAPI 正好是
    这个语义。
    """

    available = sys.platform == "win32"

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        class DataBlob(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        self._ctypes = ctypes
        self._blob = DataBlob
        self._crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        self._kernel32.LocalFree.restype = ctypes.c_void_p
        self._crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(DataBlob), wintypes.LPCWSTR, ctypes.POINTER(DataBlob),
            ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob)]
        self._crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(DataBlob), ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(DataBlob),
            ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob)]

    def _wrap_blob(self, payload: bytes):
        buffer = self._ctypes.create_string_buffer(payload, len(payload))
        return self._blob(len(payload), self._ctypes.cast(buffer, self._ctypes.POINTER(self._ctypes.c_char))), buffer

    def protect(self, payload: bytes) -> bytes:
        blob, buffer = self._wrap_blob(payload)
        out = self._blob()
        # CRYPTPROTECT_UI_FORBIDDEN：后台登录流程里绝不能弹系统对话框。
        if not self._crypt32.CryptProtectData(self._ctypes.byref(blob), PROTECTOR_PURPOSE,
                                              None, None, None, 0x1, self._ctypes.byref(out)):
            raise OSError(self._ctypes.get_last_error(), "CryptProtectData 失败")
        try:
            return self._ctypes.string_at(out.pbData, out.cbData)
        finally:
            if out.pbData:
                self._kernel32.LocalFree(out.pbData)
            del buffer

    def unprotect(self, payload: bytes) -> bytes:
        blob, buffer = self._wrap_blob(payload)
        out = self._blob()
        if not self._crypt32.CryptUnprotectData(self._ctypes.byref(blob), None, None, None, None,
                                                0x1, self._ctypes.byref(out)):
            raise OSError(self._ctypes.get_last_error(), "CryptUnprotectData 失败")
        try:
            return self._ctypes.string_at(out.pbData, out.cbData)
        finally:
            if out.pbData:
                self._kernel32.LocalFree(out.pbData)
            del buffer


class Protector:
    """保管 32 字节 protector 密钥。

    起点是 ``<config>/account/protector.bin``：Windows 上是 DPAPI 密文，其它
    平台上是 0600 权限的原始字节。两者都只在本机可读；差别在 ``mode`` 上如实
    回报，界面据此显示「本机加密：系统保护 / 文件权限」。
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self._dpapi = _WindowsDpapi() if _WindowsDpapi.available else None
        self.mode = "dpapi" if self._dpapi is not None else "file"
        self.key: bytes = b""

    # ── 载入 ────────────────────────────────────────────────────────────
    def load_or_create(self) -> "Protector":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            stored = self.path.read_bytes()
        except FileNotFoundError:
            stored = None
        if stored:
            self.key = self._open(stored)
            return self
        key = secrets.token_bytes(KEY_BYTES)
        payload = self._close(key)
        temporary = self.path.with_name(f"{self.path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        temporary.write_bytes(payload)
        _restrict(temporary)
        try:
            # 独占创建：两个进程同时首启时，只有一个的 link 会成功，另一个
            # 直接读到已经存在的那份，不会互相覆盖掉对方的密钥。
            os.link(temporary, self.path)
        except FileExistsError:
            pass
        except OSError:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                fd = None
            if fd is not None:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
        finally:
            try:
                temporary.unlink()
            except OSError:
                pass
        self.key = self._open(self.path.read_bytes())
        return self

    def _close(self, key: bytes) -> bytes:
        return self._dpapi.protect(key) if self._dpapi is not None else key

    def _open(self, payload: bytes) -> bytes:
        key = self._dpapi.unprotect(payload) if self._dpapi is not None else payload
        if len(key) != KEY_BYTES:
            raise KeyMismatchError("protector 密钥长度异常")
        return key

    # ── 对外 ────────────────────────────────────────────────────────────
    @property
    def key_id(self) -> str:
        return derive_key_id(self.key)

    def wrap(self, data_key: bytes) -> dict:
        """把数据密钥包成 keyblob 里的一个 slot（framing=file，AAD 绑用途）。"""
        nonce = secrets.token_bytes(NONCE_BYTES)
        aad = f"codepulse-at-rest|v1|{PROTECTOR_PURPOSE}|keyblob|data_key|framing=file".encode()
        blob = AESGCM(self.key).encrypt(nonce, data_key, aad)
        return {"nonce": base64.b64encode(nonce).decode("ascii"),
                "blob": base64.b64encode(blob).decode("ascii")}

    def unwrap(self, slot: dict) -> bytes:
        if not isinstance(slot, dict):
            raise ValueError("密钥槽格式无效")
        try:
            nonce = base64.b64decode(slot["nonce"])
            aad = f"codepulse-at-rest|v1|{PROTECTOR_PURPOSE}|keyblob|data_key|framing=file".encode()
            return AESGCM(self.key).decrypt(nonce, base64.b64decode(slot["blob"]), aad)
        except (InvalidTag, KeyError, TypeError, ValueError) as exc:
            raise ValueError("protector 解密数据密钥失败") from exc


def _restrict(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass                      # Windows 上 chmod 只改只读位，靠 DPAPI 兜底


# ── 密钥环 ──────────────────────────────────────────────────────────────
class Keyring:
    """``keyblob``：装着被 protector 包裹的数据密钥。

    只支持一种 slot 类型（``static-v1``）——本机只有一个 protector。上游的
    ``asym-v1``（用户/开发者双层信封）是给多设备共享准备的，本项目还没有那个
    场景，先留着版本号不假装支持。
    """

    VERSION = 1

    def __init__(self, path: Path, protector: Protector, data_key: bytes):
        self.path = Path(path)
        self.protector = protector
        self.data_key = data_key

    @property
    def key_id(self) -> str:
        return derive_key_id(self.data_key)

    @classmethod
    def load_or_create(cls, config_dir, *, protector: Protector | None = None) -> "Keyring":
        config_dir = Path(config_dir)
        protector = (protector or Protector(config_dir / PROTECTOR_NAME)).load_or_create()
        path = config_dir / KEYBLOB_NAME
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, dict) and raw.get("key_id"):
            return cls._restore(path, protector, raw)
        data_key = secrets.token_bytes(KEY_BYTES)
        ring = cls(path, protector, data_key)
        if not ring._write(first=True):
            try:
                disk_raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise KeyMismatchError("并发创建密钥环后无法读取已有密钥环") from exc
            if isinstance(disk_raw, dict) and disk_raw.get("key_id"):
                return cls._restore(path, protector, disk_raw)
            raise KeyMismatchError("并发创建密钥环后读取到的密钥环格式无效")
        return ring

    @classmethod
    def _restore(cls, path: Path, protector: Protector, raw: dict) -> "Keyring":
        slots = [slot for slot in raw.get("slots") or []
                 if isinstance(slot, dict) and slot.get("type") == "static-v1"]
        slot = next((item for item in slots
                     if item.get("protector_key_id") == protector.key_id
                     and isinstance(item.get("wrapped"), dict)), None)
        if slot is None:
            # protector 换了（换机器/换用户）：密钥环里没有任何一把本机打得开的
            # 数据密钥。这不是能自愈的情况，交给调用方决定重新登录。
            raise KeyMismatchError("密钥环里的密钥与当前 protector 不匹配")
        try:
            data_key = protector.unwrap(slot["wrapped"])
        except (KeyError, ValueError, TypeError, InvalidTag) as exc:
            raise KeyMismatchError("密钥环里的数据密钥无法解开") from exc
        if derive_key_id(data_key) != str(raw.get("key_id")):
            raise KeyMismatchError("密钥环记录的数据密钥指纹不一致")
        return cls(path, protector, data_key)

    def _write(self, *, first: bool = False) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self.VERSION,
            "key_id": self.key_id,
            "slots": [{"type": "static-v1", "protector_key_id": self.protector.key_id,
                       "wrapped": self.protector.wrap(self.data_key)}],
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        temporary = self.path.with_name(f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        temporary.write_text(text, encoding="utf-8")
        _restrict(temporary)
        won = True
        if first:
            try:
                os.link(temporary, self.path)     # 独占：并发首启只有一份生效
            except FileExistsError:
                won = False
            except OSError:
                try:
                    fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    won = False
                else:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        handle.write(text)
                    _restrict(self.path)
        else:
            os.replace(temporary, self.path)
        try:
            temporary.unlink()
        except OSError:
            pass
        return won

    def describe(self) -> str:
        return f"{self.protector.mode} · {self.key_id}"


# ── 字段级编解码 ────────────────────────────────────────────────────────
class FieldCodec:
    """按字段规格加解密一份会话字典。

    ``SPEC`` 是这张表：只有列出来的字段会被加密，其余原样落盘（时间、域名、
    账号列表要能直接读，诊断和迁移都靠它们）。新增敏感字段时必须同时加进
    ``SPEC``，否则它会以明文写出——这是本文件最需要被 review 的一行改动。
    """

    SPEC: tuple[str, ...] = (
        "auth.access_token",
        "auth.refresh_token",
        "account.nickname",
        "account.phone",
        "accounts[*].nickname",
        "accounts[*].phone",
        "all_accounts[*].nickname",
        "all_accounts[*].phone",
    )

    def __init__(self, key: bytes, *, purpose: str, resource_id: str, spec=None):
        self.key = key
        self.purpose = purpose
        self.resource_id = resource_id
        self.spec = tuple(spec or self.SPEC)

    def encode(self, payload: dict) -> dict:
        data = json.loads(json.dumps(payload, ensure_ascii=False))     # 深拷贝
        for path in self.spec:
            for container, key in self._resolve(data, path):
                value = container.get(key)
                if isinstance(value, str) and value:
                    container[key] = seal(self.key, value, purpose=self.purpose,
                                          resource_id=self.resource_id, field_path=path)
        return data

    def decode(self, payload: dict) -> dict:
        data = json.loads(json.dumps(payload, ensure_ascii=False))
        for path in self.spec:
            for container, key in self._resolve(data, path):
                value = container.get(key)
                if is_sealed(value):
                    container[key] = unseal(self.key, value, purpose=self.purpose,
                                            resource_id=self.resource_id, field_path=path)
        return data

    def _resolve(self, data: dict, path: str) -> list[tuple[dict, str]]:
        """解析 ``a.b`` 与 ``a[*].b`` 两种路径，返回 (容器, 键)。

        当前 SPEC 只需要这两种形态（顶层字段、一层账号列表），这里不写通用路径
        解析器：多一种语法就多一处可能与 SPEC 不一致的地方。
        """
        if "[*]" in path:
            name, _, tail = path.partition("[*].")
            items = data.get(name)
            if not isinstance(items, list) or not tail:
                return []
            return [(item, tail) for item in items if isinstance(item, dict)]
        head, _, tail = path.partition(".")
        if not tail:
            return [(data, head)]
        container = data.get(head)
        return [(container, tail)] if isinstance(container, dict) else []
