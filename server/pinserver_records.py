"""Read and manage the records of the local *test* pinserver (scripts/run_pinserver.py).

The blind pinserver (jade/pinserver/pindb.py) keeps one file per Jade PIN, named after
sha256(pin_pubkey), the public key the Jade derives for its PIN:

    <id>.pin   version (1) | hmac (32) | iv (16) + AES-CBC ciphertext (64 + padding)
               plaintext: sha256(pin_secret) (32) | aes_key (32) | wrong PIN count (1)
                          | replay counter (4, little endian, version 1 only)

The ciphertext key is hmac_sha256(aes_pin_data_key, pin_pubkey) and the pinserver never stores
pin_pubkey, so a record alone can only be integrity checked. scripts/run_pinserver.py writes
<id>.json next to it with the pin_pubkey it saw in the last request, plus a request log:
with that, the record can be decrypted and its wrong PIN counter reset.

This works only because the test server's private key is public (jade/server_private_key.key).
Never point this at a real pinserver's data.
"""
import hashlib
import hmac
import json
import os
import re
import struct
import time

MAX_WRONG = 3            # pindb deletes the record on the third wrong PIN
ID_RE = re.compile(r'^[0-9a-f]{64}$')

PIN_DIGITS = 6                           # Jade PINs are 6 digits (ui.h DIGIT_ENTRY_SIZE)
PIN_SPACE = 10 ** PIN_DIGITS             # 000000 .. 999999


class RecordError(Exception):
    pass


def _wally():
    try:
        import wallycore
        return wallycore
    except ImportError:
        return None


def _pins_dir(folder):
    sub = os.path.join(folder, 'pins')          # pindb uses ./pins when it exists
    return sub if os.path.isdir(sub) else folder


def _server_key(folder, jade_dir):
    for path in (os.path.join(folder, 'server_private_key.key'),
                 os.path.join(jade_dir, 'server_private_key.key')):
        if os.path.isfile(path):
            with open(path, 'rb') as f:
                return f.read()
    return None


def _aes_pin_data_key(w, privkey):
    return bytes(w.hmac_sha256(privkey, b'pin_data'))


def _read_meta(folder, rid):
    try:
        with open(os.path.join(folder, rid + '.json')) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write_atomic(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(data)
    os.replace(tmp, path)


def _decode(w, data_key, rid, data, pin_pubkey):
    """Everything that can be read from a .pin record."""
    out = {'size': len(data)}
    if len(data) != 129:
        out['error'] = f'unexpected size {len(data)} (expected 129 bytes)'
        return out, None
    version, hmac_recv, encrypted = data[0], data[1:33], data[33:]
    out.update(version=version, hmac=hmac_recv.hex(), iv=encrypted[:16].hex(), ciphertext=encrypted[16:].hex(),
               format={0: 'v0, no anti-replay counter', 1: 'v1, with anti-replay counter'}.get(version, 'unknown'))
    if w is None or data_key is None:
        return out, None
    pin_auth_key = w.hmac_sha256(data_key, bytes.fromhex(rid))
    out['hmac_ok'] = bytes(w.hmac_sha256(pin_auth_key, data[:1] + encrypted)) == hmac_recv
    if not pin_pubkey:
        return out, None
    pin_pubkey = bytes.fromhex(pin_pubkey)
    if bytes(w.sha256(pin_pubkey)).hex() != rid:
        out['error'] = 'the saved PIN public key does not match this record'
        return out, None
    storage_key = w.hmac_sha256(data_key, pin_pubkey)
    try:
        plain = bytes(w.aes_cbc(storage_key, encrypted[:16], encrypted[16:], w.AES_FLAG_DECRYPT))
    except Exception as e:
        out['error'] = f'cannot decrypt: {e}'
        return out, None
    if len(plain) not in (65, 69):
        out['error'] = f'unexpected plaintext size {len(plain)}'
        return out, None
    count = plain[64]
    out.update(decrypted=True, hash_pin_secret=plain[:32].hex(), aes_key=plain[32:64].hex(),
               wrong_attempts=count, tries_left=max(0, MAX_WRONG - count))
    if len(plain) == 69:
        out['replay_counter'] = int.from_bytes(plain[65:69], 'little')
    return out, plain


def list_records(folder, jade_dir):
    """All records (and the request logs of records the pinserver has deleted), newest first."""
    w = _wally()
    privkey = _server_key(folder, jade_dir)
    data_key = _aes_pin_data_key(w, privkey) if w and privkey else None
    pins = _pins_dir(folder)
    ids = set()
    for d in {pins, folder}:
        if os.path.isdir(d):
            for name in os.listdir(d):
                stem, ext = os.path.splitext(name)
                if ext in ('.pin', '.json') and ID_RE.match(stem):
                    ids.add(stem)
    records = []
    for rid in ids:
        meta = _read_meta(folder, rid)
        path = os.path.join(pins, rid + '.pin')
        rec = {'id': rid, 'exists': os.path.isfile(path), 'pin_pubkey': meta.get('pin_pubkey'),
               'first_seen': meta.get('first_seen'), 'last_seen': meta.get('last_seen'),
               'events': meta.get('events', [])}
        if rec['exists']:
            st = os.stat(path)
            rec['modified'] = st.st_mtime
            with open(path, 'rb') as f:
                info, _ = _decode(w, data_key, rid, f.read(), rec['pin_pubkey'])
            rec.update(info)
        records.append(rec)
    records.sort(key=lambda r: -(r.get('last_seen') or r.get('modified') or 0))
    return {'records': records, 'can_decrypt': bool(data_key),
            'missing': None if w else 'wallycore is not installed',
            'folder': folder}


def _check_id(rid):
    if not isinstance(rid, str) or not ID_RE.match(rid):
        raise RecordError('bad record id')


def reset_attempts(folder, jade_dir, rid):
    """Set the wrong PIN count of a record back to 0, keeping everything else."""
    _check_id(rid)
    w = _wally()
    if w is None:
        raise RecordError('wallycore is not installed')
    privkey = _server_key(folder, jade_dir)
    if not privkey:
        raise RecordError('test server key not found')
    meta = _read_meta(folder, rid)
    if not meta.get('pin_pubkey'):
        raise RecordError('PIN public key unknown: unlock the Jade once (or set its PIN again) '
                          'so the pinserver can record it')
    path = os.path.join(_pins_dir(folder), rid + '.pin')
    if not os.path.isfile(path):
        raise RecordError('the record no longer exists')
    with open(path, 'rb') as f:
        data = f.read()
    data_key = _aes_pin_data_key(w, privkey)
    info, plain = _decode(w, data_key, rid, data, meta['pin_pubkey'])
    if plain is None:
        raise RecordError(info.get('error') or 'cannot decrypt the record')
    if not info.get('hmac_ok'):
        raise RecordError('record integrity check failed')
    plain = plain[:64] + struct.pack('B', 0) + plain[65:]
    storage_key = w.hmac_sha256(data_key, bytes.fromhex(meta['pin_pubkey']))
    iv = os.urandom(16)
    encrypted = iv + bytes(w.aes_cbc(storage_key, iv, plain, w.AES_FLAG_ENCRYPT))
    version = data[:1]
    pin_auth_key = w.hmac_sha256(data_key, bytes.fromhex(rid))
    hmac_payload = bytes(w.hmac_sha256(pin_auth_key, version + encrypted))
    _write_atomic(path, version + hmac_payload + encrypted)
    _log(folder, rid, meta, 'reset', f'wrong PIN count {info["wrong_attempts"]} -> 0 (from jade.church)')
    return info['wrong_attempts']


def delete_record(folder, rid):
    """Remove a record and its log."""
    _check_id(rid)
    removed = []
    for path in (os.path.join(_pins_dir(folder), rid + '.pin'), os.path.join(folder, rid + '.json')):
        if os.path.isfile(path):
            os.remove(path)
            removed.append(os.path.basename(path))
    if not removed:
        raise RecordError('no such record')
    return removed


def _log(folder, rid, meta, op, result):
    import time
    now = time.time()
    meta.setdefault('first_seen', now)
    meta['events'] = (meta.get('events', []) + [{'time': now, 'op': op, 'result': result}])[-100:]
    _write_atomic(os.path.join(folder, rid + '.json'), json.dumps(meta, indent=1).encode())


def read_messages(folder, limit=2000):
    """The last `limit` entries of the pinserver message log (scripts/run_pinserver.py)."""
    lines = []
    for name in ('messages.jsonl.old', 'messages.jsonl'):
        try:
            with open(os.path.join(folder, name), 'rb') as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 3_000_000))          # enough for `limit` entries
                lines.extend(f.read().splitlines())
        except OSError:
            pass
    out = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass                                          # a line cut by the seek, or being written
    return out


def clear_messages(folder):
    for name in ('messages.jsonl', 'messages.jsonl.old'):
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            open(path, 'w').close()


# --- Crack the PIN: reverse a record's sha256(pin_secret) back to the 6-digit PIN ------------
#
# A record stores hash_pin_secret = sha256(pin_secret). The Jade firmware does not use the PIN
# digits directly: it salts them with a random, per-device private key before hashing
# (jade/main/process/pinclient.c get_pin_secret):
#
#     hmac_key   = hmac_sha256(unit_privatekey, 0x00)
#     pin_secret = hmac_sha256(hmac_key, <digit values>)      # e.g. "012345" -> 00 01 02 03 04 05
#     record      = ... sha256(pin_secret) ...
#
# So the PIN can only be recovered with that unit key -- which is the whole point of the salt, and
# why a real Jade (which never hands the key out) is safe. The emulator keeps its key in NVS
# (namespace "PIN", key "privatekey"), which we can read because this is the *test* setup, so a
# table of all 1,000,000 six-digit PINs reverses the hash.

NVS_MAGIC = b'JADE_NVS'


def nvs_pin_privatekey(nvs_bytes):
    """The unit PIN private key from an emulator NVS blob, or None (format: jade/libjade/nvs_flash.c)."""
    if not nvs_bytes or nvs_bytes[:len(NVS_MAGIC)] != NVS_MAGIC:
        return None
    p, end = len(NVS_MAGIC), len(nvs_bytes)
    try:
        while p < end:
            nsl = nvs_bytes[p]; p += 1; ns = nvs_bytes[p:p + nsl]; p += nsl
            kl = nvs_bytes[p]; p += 1; key = nvs_bytes[p:p + kl]; p += kl
            vl = int.from_bytes(nvs_bytes[p:p + 4], 'little'); p += 4
            val = nvs_bytes[p:p + vl]; p += vl
            if ns == b'PIN' and key == b'privatekey' and len(val) == 32:
                return bytes(val)
    except IndexError:
        return None
    return None


def _pin_digits(n):
    return bytes(int(c) for c in '%0*d' % (PIN_DIGITS, n))      # 42 -> b'\x00\x00\x00\x00\x04\x02'


def make_example(folder, jade_dir, nvs_bytes, host, port, pin=None):
    """Set a PIN record on the local pinserver exactly as a Jade would, using *this* emulator's
    unit key, so the per-device rainbow table can then reverse it. Returns {'pin', 'id'}.

    This mirrors jade/main/process/pinclient.c: derive pin_secret from the unit key and the PIN
    digits, sign the payload with the unit key, and POST set_pin. Because it uses the live unit
    key, the resulting record's pin_pubkey matches the device, so crack_records recovers the PIN.
    """
    import base64
    import random
    import sys
    import time
    import urllib.request

    w = _wally()
    if w is None:
        raise RecordError('wallycore is not installed')
    privkey = nvs_pin_privatekey(nvs_bytes)
    if not privkey:
        raise RecordError('this unit has no PIN key yet (set up a wallet on the emulator first)')
    spub = None
    pubpath = os.path.join(jade_dir, 'server_public_key.pub')
    if os.path.isfile(pubpath):
        with open(pubpath, 'rb') as f:
            spub = f.read()
    if not spub:
        raise RecordError('test server public key not found')

    if pin is None:
        pin = '%06d' % random.randint(0, PIN_SPACE - 1)
    if not (isinstance(pin, str) and len(pin) == PIN_DIGITS and pin.isdigit()):
        raise RecordError('PIN must be %d digits' % PIN_DIGITS)

    if jade_dir not in sys.path:
        sys.path.insert(0, jade_dir)
    from pinserver.client import PINClientECDHv2

    hmac_key = hmac.new(privkey, b'\x00', hashlib.sha256).digest()
    secret = hmac.new(hmac_key, _pin_digits(int(pin)), hashlib.sha256).digest()
    entropy = os.urandom(32)
    counter = (int(time.time()) & 0x7fffffff).to_bytes(4, 'little')   # ahead of any stored counter
    client = PINClientECDHv2(spub, counter)
    ske, cke = client.get_key_exchange()
    sig = w.ec_sig_from_bytes(privkey, w.sha256(cke + client.replay_counter + secret + entropy),
                              w.EC_FLAG_ECDSA | w.EC_FLAG_RECOVERABLE)
    enc = client.encrypt_request_payload(secret + entropy + sig)
    body = json.dumps({'data': base64.b64encode(cke + client.replay_counter + enc).decode()}).encode()
    url = 'http://%s:%d/set_pin' % (host, port)
    try:
        urllib.request.urlopen(urllib.request.Request(url, body, {'Content-Type': 'application/json'}),
                               timeout=10).read()
    except Exception as e:
        raise RecordError('the pinserver did not accept the example (%s): %s' % (url, e))
    rid = bytes(w.sha256(bytes(w.ec_public_key_from_private_key(privkey)))).hex()
    return {'pin': pin, 'id': rid}


_CRACKED = {}          # memorized results: (device_pubkey_hex, hash_pin_secret_hex) -> pin or None


def crack_records(folder, jade_dir, nvs_bytes=None):
    """Reverse each record's sha256(pin_secret) to its 6-digit PIN with this unit's rainbow table.

    A record is only cracked once: the result (the PIN, or None when it cannot be) is memorized in
    `_CRACKED`, keyed by the unit key in use, so repeat calls do no work and only a newly seen
    record triggers a table pass. `computed` says whether this call had to build the table.
    """
    info = list_records(folder, jade_dir)
    w = _wally()
    privkey = nvs_pin_privatekey(nvs_bytes)
    device_pubkey = None
    hmac_key = None
    if privkey:
        hmac_key = hmac.new(privkey, b'\x00', hashlib.sha256).digest()
        if w is not None:
            try:
                device_pubkey = bytes(w.ec_public_key_from_private_key(privkey)).hex()
            except Exception:
                device_pubkey = None

    # Records we could decrypt and have not yet cracked under the current unit key.
    todo = {}          # hash bytes -> hash hex
    if hmac_key is not None:
        for r in info['records']:
            hps = r.get('hash_pin_secret')
            if hps and (device_pubkey, hps) not in _CRACKED:
                todo[bytes.fromhex(hps)] = hps

    computed = bool(todo)
    elapsed = 0.0
    if todo:
        found = {}
        sha = hashlib.sha256
        new_hmac = hmac.new
        t0 = time.time()
        for n in range(PIN_SPACE):                             # salted like the firmware
            h = sha(new_hmac(hmac_key, _pin_digits(n), hashlib.sha256).digest()).digest()
            if h in todo:
                found[h] = '%06d' % n
        elapsed = time.time() - t0
        for raw, hps in todo.items():                          # remember hits *and* misses
            _CRACKED[(device_pubkey, hps)] = found.get(raw)

    results = []
    for r in info['records']:
        hps = r.get('hash_pin_secret')
        ppk = r.get('pin_pubkey')
        pin = _CRACKED.get((device_pubkey, hps)) if (hps and hmac_key is not None) else None
        reason = None
        if not hps:
            reason = 'deleted' if not r.get('exists') else ('encrypted' if ppk is None else 'unreadable')
        elif hmac_key is None:
            reason = 'no device key available'
        elif not pin:
            reason = ('made with a different device key' if device_pubkey and ppk and ppk != device_pubkey
                      else 'not a 6-digit PIN')
        results.append({'id': r['id'], 'exists': bool(r.get('exists')), 'pin_pubkey': ppk,
                        'hash_pin_secret': hps, 'pin': pin, 'reason': reason})

    return {'results': results, 'pin_space': PIN_SPACE, 'digits': PIN_DIGITS, 'elapsed': elapsed,
            'computed': computed, 'device_key': bool(hmac_key), 'device_pubkey': device_pubkey,
            'can_decrypt': info['can_decrypt'], 'missing': info['missing'], 'folder': folder}
