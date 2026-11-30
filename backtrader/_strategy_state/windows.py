"""Owner-only Windows state directory creation."""

import os

_WIN_ERROR_ALREADY_EXISTS = 183


class Win32SecurityUnavailable(RuntimeError):
    pass


def _owner_only_security_attributes(*, inherit: bool = False):
    """Build a Win32 SECURITY_ATTRIBUTES granting GENERIC_ALL only to current user."""

    try:
        import pywintypes
        import win32api
        import win32con
        import win32security
    except ImportError:
        raise Win32SecurityUnavailable("OWNER_UNAVAILABLE") from None

    try:
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            owner = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        finally:
            win32api.CloseHandle(token)
        sd = win32security.SECURITY_DESCRIPTOR()
        dacl = win32security.ACL()
        if inherit:
            flags = win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE
            dacl.AddAccessAllowedAceEx(
                win32security.ACL_REVISION, flags, win32con.GENERIC_ALL, owner
            )
        else:
            dacl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_ALL, owner)
        sd.SetSecurityDescriptorDacl(1, dacl, 0)
        sd.SetSecurityDescriptorControl(
            win32security.SE_DACL_PROTECTED, win32security.SE_DACL_PROTECTED
        )
        sa = win32security.SECURITY_ATTRIBUTES()
        sa.SECURITY_DESCRIPTOR = sd
        return sa
    except pywintypes.error:
        raise Win32SecurityUnavailable("OWNER_UNAVAILABLE") from None


def _mkdir_owner_only_windows(path) -> None:
    """Create a directory atomically with an owner-only protected DACL."""

    try:
        import pywintypes
        import win32file
    except ImportError:
        raise Win32SecurityUnavailable("OWNER_UNAVAILABLE") from None

    sa = _owner_only_security_attributes(inherit=True)
    try:
        win32file.CreateDirectory(os.fspath(path), sa)
    except pywintypes.error as exc:
        if exc.winerror == _WIN_ERROR_ALREADY_EXISTS:
            raise FileExistsError(exc.strerror) from None
        raise OSError(exc.winerror, exc.strerror) from None
