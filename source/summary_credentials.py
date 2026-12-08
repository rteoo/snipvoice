"""Store summary API keys in the current user's native credential vault."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from functools import cache
import sys

from i18n import N_, tr
from summary_providers import MAX_KEY_BYTES, PROVIDERS, is_valid_key


_WINDOWS_PREFIX = "Snipvoice/MeetingSummary/"
_MAC_SERVICE = b"io.github.rteoo.snipvoice.meeting-summary"
_WINDOWS_ERROR = N_("Não foi possível acessar o Gerenciador de Credenciais. Entre no Windows com sua conta e tente novamente.")
_MAC_ERROR = N_("Não foi possível acessar as Chaves do macOS. Desbloqueie as chaves de início de sessão e permita o acesso do Snipvoice.")


class SummaryCredentialError(RuntimeError):
    """The OS vault could not securely complete a credential operation."""


class _WindowsCredential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.c_void_p),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


class _WindowsVault:
    _GENERIC = 1
    _LOCAL_MACHINE = 2  # Persist for this OS user on this machine only.
    _NOT_FOUND = 1168

    def __init__(self):
        api = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
        credential = ctypes.POINTER(_WindowsCredential)
        api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                 ctypes.POINTER(credential)]
        api.CredReadW.restype = wintypes.BOOL
        api.CredWriteW.argtypes = [credential, wintypes.DWORD]
        api.CredWriteW.restype = wintypes.BOOL
        api.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        api.CredDeleteW.restype = wintypes.BOOL
        api.CredFree.argtypes = [ctypes.c_void_p]
        api.CredFree.restype = None
        self._api = api

    def read(self, provider, *, presence_only=False):
        credential = ctypes.POINTER(_WindowsCredential)()
        ok = self._api.CredReadW(_WINDOWS_PREFIX + provider, self._GENERIC, 0,
                                 ctypes.byref(credential))
        if not ok:
            if ctypes.get_last_error() == self._NOT_FOUND:
                return None
            raise SummaryCredentialError(tr(_WINDOWS_ERROR))
        try:
            if presence_only:
                return True
            data = credential.contents
            return _read_key(data.CredentialBlob, data.CredentialBlobSize, _WINDOWS_ERROR)
        finally:
            self._api.CredFree(credential)

    def write(self, provider, key):
        data = key.encode("ascii")
        buffer = ctypes.create_string_buffer(data)
        credential = _WindowsCredential(
            Type=self._GENERIC, TargetName=_WINDOWS_PREFIX + provider,
            CredentialBlobSize=len(data), CredentialBlob=ctypes.addressof(buffer),
            Persist=self._LOCAL_MACHINE,
        )
        try:
            if not self._api.CredWriteW(ctypes.byref(credential), 0):
                raise SummaryCredentialError(tr(_WINDOWS_ERROR))
        finally:
            ctypes.memset(buffer, 0, len(buffer))

    def delete(self, provider):
        ok = self._api.CredDeleteW(_WINDOWS_PREFIX + provider, self._GENERIC, 0)
        if not ok and ctypes.get_last_error() != self._NOT_FOUND:
            raise SummaryCredentialError(tr(_WINDOWS_ERROR))


class _MacVault:
    _NOT_FOUND = -25300
    _DUPLICATE = -25299

    def __init__(self):
        # The macOS app uses the user's file-based keychain. The native generic
        # password API supplies app access controls without an iCloud entitlement.
        security = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
        foundation = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ref = ctypes.c_void_p
        ref_out = ctypes.POINTER(ref)
        length = ctypes.c_uint32
        name = ctypes.c_char_p
        error = ctypes.c_int32
        security.SecKeychainCopyDefault.argtypes = [ref_out]
        security.SecKeychainCopyDefault.restype = error
        security.SecKeychainFindGenericPassword.argtypes = [ref, length, name, length, name,
                                                          ctypes.POINTER(length), ref_out, ref_out]
        security.SecKeychainFindGenericPassword.restype = error
        security.SecKeychainAddGenericPassword.argtypes = [ref, length, name, length, name,
                                                         length, ref, ref_out]
        security.SecKeychainAddGenericPassword.restype = error
        security.SecKeychainItemModifyAttributesAndData.argtypes = [ref, ref, length, ref]
        security.SecKeychainItemModifyAttributesAndData.restype = error
        security.SecKeychainItemFreeContent.argtypes = [ref, ref]
        security.SecKeychainItemFreeContent.restype = error
        security.SecKeychainItemDelete.argtypes = [ref]
        security.SecKeychainItemDelete.restype = error
        foundation.CFRelease.argtypes = [ref]
        foundation.CFRelease.restype = None
        self._api = security
        self._release = foundation.CFRelease

    @contextmanager
    def _default_keychain(self):
        keychain = ctypes.c_void_p()
        self._check(self._api.SecKeychainCopyDefault(ctypes.byref(keychain)))
        try:
            yield keychain
        finally:
            self._release(keychain)

    @staticmethod
    def _check(status):
        if status:
            raise SummaryCredentialError(tr(_MAC_ERROR))

    @contextmanager
    def _find(self, keychain, account, *, include_key=False):
        size = ctypes.c_uint32()
        data = ctypes.c_void_p()
        item = ctypes.c_void_p()
        status = self._api.SecKeychainFindGenericPassword(
            keychain, len(_MAC_SERVICE), _MAC_SERVICE, len(account), account,
            ctypes.byref(size) if include_key else None,
            ctypes.byref(data) if include_key else None, ctypes.byref(item),
        )
        if status == self._NOT_FOUND:
            yield None, None
            return
        self._check(status)
        try:
            key = _read_key(data, size.value, _MAC_ERROR) if include_key else None
            yield item, key
        finally:
            if data:
                self._api.SecKeychainItemFreeContent(None, data)
            self._release(item)

    def read(self, provider, *, presence_only=False):
        with self._default_keychain() as keychain:
            with self._find(keychain, provider.encode("ascii"), include_key=not presence_only) as (item, key):
                return (True if item else None) if presence_only else key

    def write(self, provider, key):
        account = provider.encode("ascii")
        data = key.encode("ascii")
        buffer = ctypes.create_string_buffer(data)
        try:
            with self._default_keychain() as keychain:
                status = self._api.SecKeychainAddGenericPassword(
                    keychain, len(_MAC_SERVICE), _MAC_SERVICE, len(account), account,
                    len(data), buffer, None,
                )
                if status == self._DUPLICATE:
                    with self._find(keychain, account) as (item, _):
                        if not item:
                            raise SummaryCredentialError(tr(_MAC_ERROR))
                        status = self._api.SecKeychainItemModifyAttributesAndData(item, None, len(data), buffer)
                self._check(status)
        finally:
            ctypes.memset(buffer, 0, len(buffer))

    def delete(self, provider):
        with self._default_keychain() as keychain:
            with self._find(keychain, provider.encode("ascii")) as (item, _):
                if item:
                    status = self._api.SecKeychainItemDelete(item)
                    if status != self._NOT_FOUND:
                        self._check(status)


def _read_key(data, size, error):
    if not data or not 0 < size <= MAX_KEY_BYTES:
        raise SummaryCredentialError(tr(error))
    try:
        key = ctypes.string_at(data, size).decode("ascii")
    except UnicodeError:
        raise SummaryCredentialError(tr(error)) from None
    if not is_valid_key(key):
        raise SummaryCredentialError(tr(error))
    return key


@cache
def _vault():
    try:
        if sys.platform == "win32":
            return _WindowsVault()
        if sys.platform == "darwin":
            return _MacVault()
    except (OSError, AttributeError):
        raise SummaryCredentialError(tr(_WINDOWS_ERROR if sys.platform == "win32" else _MAC_ERROR)) from None
    raise SummaryCredentialError(tr("O armazenamento seguro de chaves exige o Windows ou macOS."))


def _check_provider(provider):
    if provider not in PROVIDERS:
        raise SummaryCredentialError(tr("Selecione um provedor de resumo válido para gerenciar a chave de API."))


def get_key(provider):
    """Read a key for authenticated generation. A missing item returns None."""
    _check_provider(provider)
    return _vault().read(provider)


def has_key(provider):
    """Check presence for settings without returning the credential."""
    _check_provider(provider)
    return _vault().read(provider, presence_only=True) is True


def set_key(provider, key):
    """Write or replace a single provider's key in the OS vault."""
    _check_provider(provider)
    if not is_valid_key(key):
        raise SummaryCredentialError(tr("Informe uma chave de API válida, sem espaços nem quebras de linha."))
    _vault().write(provider, key)


def delete_key(provider):
    """Remove a single provider's key. Removing an absent item succeeds."""
    _check_provider(provider)
    _vault().delete(provider)
