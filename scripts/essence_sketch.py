"""Native monthly sketches. Only an existing legacy book needs a current.md link."""
import datetime
import os
from pathlib import Path
import runpy
import stat
import uuid

import essence_store as store


ROTATE = Path(__file__).resolve().with_name('sketchbook-rotate')
MONTH_LIMIT = 16 * 1024 * 1024


def _current(book, path):
    try:
        info = os.stat('current.md', dir_fd=book, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid():
        store.unsafe()
    leaf = os.readlink('current.md', dir_fd=book)
    prefix = path + '/sketchbook/'
    if leaf.startswith(prefix):
        leaf = leaf[len(prefix):]
    if not store.MONTH.fullmatch(leaf):
        store.unsafe()
    try:
        with store.fd_at(book, leaf, os.O_RDONLY) as fd:
            store.private_file(fd, store.LIMIT_BYTES)
    except FileNotFoundError:
        store.unsafe()
    return leaf


def _publish(book, dest, make_temp):
    temp = '.sketch-' + uuid.uuid4().hex
    try:
        make_temp(temp)
        os.replace(temp, dest, src_dir_fd=book, dst_dir_fd=book)
        os.fsync(book)
    finally:
        try:
            os.unlink(temp, dir_fd=book)
        except FileNotFoundError:
            pass


def _append(book, path, meta, text, now, fmt):
    month = now.strftime('%Y-%m')
    current = _current(book, path)
    entry = f"- {fmt['stamp'](now)} {text}\n".encode('utf-8')
    latest = max((n[:-3] for n in store.names_at(book) if store.MONTH.fullmatch(n)), default='')
    if latest[:7] > month:
        store.conflict('A newer sketch month already exists. Check the system clock.')
    if latest[:7] == month:
        dest = latest + '.md'  # includes early rotations: YYYY-MM-DD.md
    else:
        dest = month + '.md'
        source = current or (latest + '.md' if latest else None)
        if source:
            try:
                lines = store.read_at(book, source, MONTH_LIMIT).decode('utf-8').splitlines()
            except UnicodeDecodeError:
                store.unsafe()
            scope = 'all' if meta.get('scope') == 'personal' else 'work'
            page, _ = fmt['open_items_page'](lines, now, source, month, scope)
        else:
            page = fmt['empty_month'](month, now)
        content = page.encode('utf-8')
        if len(content) + len(entry) > MONTH_LIMIT:
            store.conflict('Carried blocks leave no room for a note. Review the source month.')
        _publish(book, dest, lambda tmp: store.new_file(book, tmp, content))

    with store.fd_at(book, dest, os.O_RDWR | os.O_APPEND) as fd:
        size = store.private_file(fd, MONTH_LIMIT).st_size
        if size and os.pread(fd, 1, size - 1) != b'\n':
            entry = b'\n' + entry
        if size + len(entry) > MONTH_LIMIT:
            raise store.StoreError('conflict', 'Rotate this full month before appending another note.')
        if current and current != dest:
            _publish(book, 'current.md', lambda tmp: os.symlink(dest, tmp, dir_fd=book))
        store.write_bytes(fd, entry)
    return {'id': 'month:' + dest[:-3]}


def append(args):
    text = args['text']
    if not isinstance(text, str) or len(text) > 16384 or '\x00' in text:
        raise store.StoreError('invalid_request', 'Supply a note of at most 16384 characters.')
    text = ' '.join(text.splitlines()).strip()
    if not text or any(0xd800 <= ord(c) <= 0xdfff for c in text):
        raise store.StoreError('invalid_request', 'Supply a nonempty Unicode note.')
    path = args['path']
    with store.open_store(path, exclusive=True) as root:
        meta = store.require_native(root)
        fmt = runpy.run_path(str(ROTATE))  # packaged formatter, never a script from the store
        try:
            now = datetime.datetime.now(fmt['zone']())
        except fmt['Refused'] as exc:
            raise store.StoreError('invalid_request', str(exc)) from exc
        try:
            os.mkdir('sketchbook', 0o700, dir_fd=root)
            os.fsync(root)
        except FileExistsError:
            pass
        with store.fd_at(root, 'sketchbook', os.O_RDONLY | os.O_DIRECTORY) as book:
            store.check_owned(os.fstat(book))
            return _append(book, path, meta, text, now, fmt)
