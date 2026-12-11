"""Small stdlib bindings to local OS facilities absent from Python's os module."""
import ctypes as c
import errno
import os
import sys


LIBC = c.CDLL(None, use_errno=True)


def native(name, result, *args):
    func = getattr(LIBC, name, None)
    if func is None:
        raise OSError(errno.ENOTSUP, 'Required native filesystem operation unavailable')
    func.restype = result
    func.argtypes = args
    return func


def exclusive_rename(src_fd, src, dst_fd, dst):
    # Linux renameat2(RENAME_NOREPLACE); Darwin renameatx_np(RENAME_EXCL).
    name, flag = ('renameatx_np', 4) if sys.platform == 'darwin' else ('renameat2', 1)
    fn = native(name, c.c_int, c.c_int, c.c_char_p, c.c_int, c.c_char_p, c.c_uint)
    if fn(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), flag) != 0:
        raise OSError(c.get_errno(), 'Cannot move format record without replacing an existing entry')


def exchange(src_fd, src, dst_fd, dst):
    name = 'renameatx_np' if sys.platform == 'darwin' else 'renameat2'
    fn = native(name, c.c_int, c.c_int, c.c_char_p, c.c_int, c.c_char_p, c.c_uint)
    if fn(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), 2) != 0:
        raise OSError(c.get_errno(), 'Atomic file exchange failed')


def copy_policy(src, dst):
    """Copy the effective access policy while the staged file is still private."""
    original = os.fstat(src)
    staged = os.fstat(dst)
    if (staged.st_uid, staged.st_gid) != (original.st_uid, original.st_gid):
        os.fchown(dst, original.st_uid, original.st_gid)
    os.fchmod(dst, original.st_mode & 0o7777)
    if sys.platform == 'darwin':
        copy = native('fcopyfile', c.c_int, c.c_int, c.c_int, c.c_void_p, c.c_uint32)
        if copy(src, dst, None, 1 | 4) != 0:  # COPYFILE_ACL | COPYFILE_XATTR
            raise OSError(c.get_errno(), 'Cannot preserve file access policy')
    else:
        attrs = {k: os.getxattr(src, k) for k in os.listxattr(src)}
        inherited = set(os.listxattr(dst))
        for key in inherited:
            if key not in attrs:
                os.removexattr(dst, key)
        for key, value in attrs.items():
            if key not in inherited or os.getxattr(dst, key) != value:
                os.setxattr(dst, key, value)
        if attrs != {k: os.getxattr(dst, k) for k in os.listxattr(dst)}:
            raise OSError(errno.EACCES, 'Cannot preserve file access policy')
    staged = os.fstat(dst)
    if ((staged.st_mode, staged.st_uid, staged.st_gid) !=
            (original.st_mode, original.st_uid, original.st_gid) or acl_grants(dst)):
        raise OSError(errno.EACCES, 'Cannot preserve file access policy')


def acl_grants(fd, ancestor=False):
    # Linux's POSIX ACL mask is reflected in the group mode bits. Darwin's
    # extended allow entries are independent of those bits and can be inherited.
    if sys.platform != 'darwin':
        return False
    ptr = c.c_void_p
    get = native('acl_get_fd', ptr, c.c_int)
    entry = native('acl_get_entry', c.c_int, ptr, c.c_int, c.POINTER(ptr))
    tag = native('acl_get_tag_type', c.c_int, ptr, c.POINTER(c.c_int))
    perms = native('acl_get_permset_mask_np', c.c_int, ptr, c.POINTER(c.c_uint64))
    free = native('acl_free', c.c_int, ptr)
    c.set_errno(0)
    acl = get(fd)
    if not acl:
        if c.get_errno() == errno.ENOENT:  # No FILESEC_ACL property.
            return False
        raise OSError(c.get_errno() or errno.ENOTSUP, 'Cannot inspect access permissions')
    try:
        item, kind, mask = ptr(), c.c_int(), c.c_uint64()
        which = 0  # ACL_FIRST_ENTRY; subsequent calls use ACL_NEXT_ENTRY (-1).
        while entry(acl, which, c.byref(item)) == 0:
            which = -1
            if tag(item, c.byref(kind)) != 0 or perms(item, c.byref(mask)) != 0:
                raise OSError(c.get_errno(), 'Cannot inspect access permissions')
            if kind.value == 1:  # ACL_EXTENDED_ALLOW, including inheritable grants.
                # For ancestors only grants that permit mutation or permission
                # changes can redirect a lookup. Private objects accept no grants.
                write_mask = sum(1 << bit for bit in (2, 4, 5, 6, 8, 10, 12, 13))
                if not ancestor or mask.value & write_mask:
                    return True
        if c.get_errno() != errno.EINVAL:  # Darwin reports EINVAL at end of ACL.
            raise OSError(c.get_errno(), 'Cannot enumerate access permissions')
        return False
    finally:
        free(acl)
