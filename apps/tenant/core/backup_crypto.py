"""Backup files encrypted with the backup password (BACKUP_PASSWORD in .env): AES-256-GCM over the dump, streamed
in chunks (a dump of any size never sits in memory).

    MAGIC (8) | salt (16) | chunks…
    chunk  = length of the ciphertext (4, big endian) | nonce (12) | ciphertext + tag
    the key: scrypt(password, salt); every chunk is authenticated with the header, its number and whether it is the
    last one — a chunk changed, moved, dropped, or the file cut short is refused.

A wrong password fails on the first chunk (WrongPassword) before anything is written; a file that is not one of
these is read as an old, unencrypted backup (is_encrypted)."""
import os
import struct

MAGIC = b'MASARBK1'
SUFFIX = '.enc'
SALT_BYTES = 16
NONCE_BYTES = 12
CHUNK = 1024 * 1024
SCRYPT = {'length': 32, 'n': 2 ** 15, 'r': 8, 'p': 1}


class WrongPassword(Exception):
    """The password does not open this backup (or the file was changed)."""


class BadBackup(Exception):
    """Not a complete encrypted backup (cut short, or not one at all)."""


def backup_password():
    from django.conf import settings
    return (getattr(settings, 'BACKUP_PASSWORD', '') or '').strip()


def is_encrypted(path):
    try:
        with open(path, 'rb') as fh:
            return fh.read(len(MAGIC)) == MAGIC
    except OSError:
        return False


def _key(password, salt):
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    return Scrypt(salt=salt, **SCRYPT).derive(password.encode('utf-8'))


def _aad(header, index, last):
    return header + struct.pack('>QB', index, 1 if last else 0)


def encrypt_file(src, dst, password):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not password:
        raise ValueError('no backup password')
    salt = os.urandom(SALT_BYTES)
    header = MAGIC + salt
    aes = AESGCM(_key(password, salt))
    with open(src, 'rb') as fin, open(dst, 'wb') as fout:
        fout.write(header)
        index = 0
        chunk = fin.read(CHUNK)
        while True:
            following = fin.read(CHUNK)
            last = not following
            nonce = os.urandom(NONCE_BYTES)
            sealed = aes.encrypt(nonce, chunk, _aad(header, index, last))
            fout.write(struct.pack('>I', len(sealed)) + nonce + sealed)
            if last:
                break
            chunk, index = following, index + 1


def _chunks(path, password):
    """Yield the plain chunks of an encrypted backup — WrongPassword / BadBackup on the first problem."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    with open(path, 'rb') as fin:
        header = fin.read(len(MAGIC) + SALT_BYTES)
        if len(header) != len(MAGIC) + SALT_BYTES or not header.startswith(MAGIC):
            raise BadBackup('not an encrypted backup')
        aes = AESGCM(_key(password or '', header[len(MAGIC):]))
        index = 0
        while True:
            size = fin.read(4)
            if len(size) != 4:
                raise BadBackup('the file ends before its last part')
            (length,) = struct.unpack('>I', size)
            nonce, sealed = fin.read(NONCE_BYTES), fin.read(length)
            if len(nonce) != NONCE_BYTES or len(sealed) != length:
                raise BadBackup('the file ends in the middle of a part')
            last = fin.peek(1)[:1] == b'' if hasattr(fin, 'peek') else _at_end(fin)
            try:
                plain = aes.decrypt(nonce, sealed, _aad(header, index, last))
            except InvalidTag:
                if index == 0:
                    try:                            # the right password, but the file was cut after this part
                        aes.decrypt(nonce, sealed, _aad(header, index, not last))
                    except InvalidTag:
                        raise WrongPassword('wrong password')
                    raise BadBackup('the file ends before its last part')
                raise BadBackup('a part of the file was changed')
            yield plain
            if last:
                return
            index += 1


def _at_end(fh):
    here = fh.tell()
    more = fh.read(1)
    fh.seek(here)
    return more == b''


def check_password(path, password):
    """True when ``password`` opens the backup (only its first part is read)."""
    try:
        next(_chunks(path, password))
        return True
    except WrongPassword:
        return False


def decrypt_file(src, dst, password):
    """Write the plain dump to ``dst``; on any failure ``dst`` is removed and the error raised."""
    try:
        with open(dst, 'wb') as fout:
            for plain in _chunks(src, password):
                fout.write(plain)
    except BaseException:
        try:
            os.remove(dst)
        except OSError:
            pass
        raise
