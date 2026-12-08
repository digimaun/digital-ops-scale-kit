"""Give new files the current user as owner for a while, as a standard user's token does.

An elevated administrator's token, which GitHub-hosted Windows runners use, makes the
Administrators group the default owner of every new file.
"""

import ctypes
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes

_TOKEN_QUERY = 0x0008
_TOKEN_ADJUST_DEFAULT = 0x0080
_TOKEN_USER = 1
_TOKEN_OWNER = 4


def _libraries():
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    for function, arguments, result in (
        (advapi.OpenProcessToken, [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)], wintypes.BOOL),
        (advapi.GetTokenInformation,
         [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)],
         wintypes.BOOL),
        (advapi.SetTokenInformation, [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
        (advapi.ConvertSidToStringSidW, [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)], wintypes.BOOL),
        (kernel.GetCurrentProcess, [], wintypes.HANDLE),
        (kernel.CloseHandle, [wintypes.HANDLE], wintypes.BOOL),
        (kernel.LocalFree, [ctypes.c_void_p], ctypes.c_void_p),
    ):
        function.argtypes, function.restype = arguments, result
    return advapi, kernel


def _information(advapi, token, kind) -> ctypes.Array:
    size = wintypes.DWORD()
    advapi.GetTokenInformation(token, kind, None, 0, ctypes.byref(size))
    buffer = ctypes.create_string_buffer(size.value)
    if not advapi.GetTokenInformation(token, kind, buffer, size, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    return buffer


def _first_sid(advapi, kernel, buffer) -> str:
    # TOKEN_USER and TOKEN_OWNER both start with a pointer to their SID.
    text = wintypes.LPWSTR()
    if not advapi.ConvertSidToStringSidW(ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.byref(text)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return text.value
    finally:
        kernel.LocalFree(text)


@contextmanager
def _token() -> Iterator[tuple]:
    advapi, kernel = _libraries()
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(
        kernel.GetCurrentProcess(), _TOKEN_QUERY | _TOKEN_ADJUST_DEFAULT, ctypes.byref(token),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield advapi, kernel, token
    finally:
        kernel.CloseHandle(token)


def default_owner() -> tuple[str, str]:
    """Return the token's user and the owner it gives new files, as SID strings."""
    with _token() as (advapi, kernel, token):
        return (
            _first_sid(advapi, kernel, _information(advapi, token, _TOKEN_USER)),
            _first_sid(advapi, kernel, _information(advapi, token, _TOKEN_OWNER)),
        )


@contextmanager
def user_as_default_owner() -> Iterator[None]:
    """Make the current user the owner of files this process creates, then restore the previous owner."""
    with _token() as (advapi, kernel, token):
        user = _information(advapi, token, _TOKEN_USER)
        previous = _information(advapi, token, _TOKEN_OWNER)
        owner = ctypes.c_void_p(ctypes.cast(user, ctypes.POINTER(ctypes.c_void_p))[0])
        if not advapi.SetTokenInformation(token, _TOKEN_OWNER, ctypes.byref(owner), ctypes.sizeof(owner)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            advapi.SetTokenInformation(token, _TOKEN_OWNER, previous, len(previous))
