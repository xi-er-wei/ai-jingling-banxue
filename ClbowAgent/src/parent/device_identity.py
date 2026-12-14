from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from urllib.parse import urlsplit

from src.parent import store

PAIRING_TTL = 120
ENROLLMENT_TTL = 86400


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def secure_transport(tls: bool, remote_ip: str, forwarded_proto: str, allow_insecure: bool) -> bool:
    return bool(allow_insecure or tls or (remote_ip in {'127.0.0.1', '::1'}
                                         and forwarded_proto == 'https'))


def credential(device_code: str) -> dict | None:
    code = store.normalize_device_code(device_code)
    with store._LOCK:
        item = store._load()['device_credentials'].get(code)
        return dict(item) if item else None


def authenticate(device_code: str, client_id: str, token: str) -> bool:
    code = store.normalize_device_code(device_code)
    with store._LOCK:
        db = store._load()
        item = db['device_credentials'].get(code)
        valid = bool(item and token and item.get('secret_hash')
                     and item.get('client_id') == client_id
                     and hmac.compare_digest(item['secret_hash'], digest(token)))
        if valid and 'ticket_hash' in item:
            item.pop('ticket_hash', None)
            item.pop('ticket_expires', None)
            store._save(db)
        return valid


def issue_enrollment(device_code: str, client_id: str, ws_url: str, ota_url: str) -> str:
    code = store.normalize_device_code(device_code)
    if not code or not client_id or len(client_id) > 64:
        raise ValueError('invalid_device_identity')
    if urlsplit(ws_url).scheme != 'wss' or urlsplit(ota_url).scheme != 'https':
        raise ValueError('secure_urls_required')
    ticket = secrets.token_hex(32)
    with store._LOCK:
        db = store._load()
        existing = db['device_credentials'].get(code, {})
        if (existing.get('secret_hash') and not existing.get('ticket_hash')) or code in db['devices']:
            raise ValueError('device_already_enrolled')
        db['device_credentials'][code] = {
            'client_id': client_id, 'ws_url': ws_url, 'ota_url': ota_url,
            'ticket_hash': digest(ticket), 'ticket_expires': time.time() + ENROLLMENT_TTL,
        }
        store._save(db)
    return ticket


def enroll(device_code: str, client_id: str, ticket: str) -> tuple[dict, str]:
    code = store.normalize_device_code(device_code)
    with store._LOCK:
        db = store._load()
        item = db['device_credentials'].get(code)
        if (not item or item['client_id'] != client_id
                or item.get('ticket_expires', 0) <= time.time() or not ticket
                or not hmac.compare_digest(item.get('ticket_hash', ''), digest(ticket))):
            raise ValueError('invalid_enrollment')
        secret = digest('device-auth-v1|' + code + '|' + client_id + '|' + ticket)
        item['secret_hash'] = digest(secret)
        store._save(db)
        return dict(item), secret


def create_pairing(device_code: str, connection_id: str) -> dict:
    code = store.normalize_device_code(device_code)
    with store._LOCK:
        db = store._load()
        if not db['device_credentials'].get(code, {}).get('secret_hash'):
            raise ValueError('device_not_enrolled')
        if code in db['devices']:
            raise ValueError('device_already_bound')
        now = time.time()
        db['pairing_codes'] = {key: value for key, value in db['pairing_codes'].items()
                               if value['expires_at'] > now and value['device_code'] != code}
        if len(db['pairing_codes']) >= 1000:
            raise ValueError('pairing_capacity')
        while True:
            pin = f'{secrets.randbelow(100000000):08d}'
            hashed = digest(pin)
            if hashed not in db['pairing_codes']:
                break
        item = {'device_code': code, 'connection_id': connection_id,
                'expires_at': now + PAIRING_TTL}
        db['pairing_codes'][hashed] = item
        store._save(db)
        return {**item, 'pairing_code': pin, 'expires_in': PAIRING_TTL}


def pairing_target(pin: str) -> dict | None:
    if len(pin) != 8 or not pin.isascii() or not pin.isdigit():
        return None
    with store._LOCK:
        item = store._load()['pairing_codes'].get(digest(pin))
        return dict(item) if item and item['expires_at'] > time.time() else None


def clear_pairing(device_code: str, connection_id: str) -> None:
    code = store.normalize_device_code(device_code)
    with store._LOCK:
        db = store._load()
        remaining = {key: value for key, value in db['pairing_codes'].items()
                     if not (value['device_code'] == code and value['connection_id'] == connection_id)}
        if len(remaining) != len(db['pairing_codes']):
            db['pairing_codes'] = remaining
            store._save(db)


def claim(family_id: str, pin: str, connection_id: str, expected_code: str = '') -> dict:
    with store._LOCK:
        db = store._load()
        item = db['pairing_codes'].get(digest(pin))
        if (not item or item['expires_at'] <= time.time()
                or item['connection_id'] != connection_id):
            raise ValueError('invalid_pairing_code')
        code = item['device_code']
        if expected_code and store.normalize_device_code(expected_code) != code:
            raise ValueError('device_code_mismatch')
        if family_id not in db['families']:
            raise ValueError('family_not_found')
        binding = db['devices'].get(code)
        if binding and binding['family_id'] != family_id:
            raise ValueError('device_bound_other_family')
        if not binding:
            binding = {'device_id': code, 'family_id': family_id,
                       'binding_id': secrets.token_hex(16), 'bound_at': store._now_str(), 'last_seen': ''}
            db['devices'][code] = binding
        db['pairing_codes'].pop(digest(pin), None)
        store._save(db)
        return {**binding, 'device_code': code}


def install_session(sessions: dict, session):
    """登记设备连接：连接对象留进程内，可序列化元数据镜像到 Redis（T3）。"""
    code = store.normalize_device_code(session.device_id)
    previous = sessions.get(code)
    sessions[code] = session
    try:
        from src.parent import session_registry
        session_registry.mirror_session(session)
    except Exception as e:
        print(f"[会话] 元数据镜像失败（忽略）: {e}")
    return previous


def remove_session(sessions: dict, session) -> bool:
    """移除设备连接：同时清理 Redis 中的会话元数据（T3）。"""
    code = store.normalize_device_code(session.device_id)
    if sessions.get(code) is not session:
        return False
    del sessions[code]
    try:
        from src.parent import session_registry
        session_registry.drop_session(code)
    except Exception as e:
        print(f"[会话] 元数据清理失败（忽略）: {e}")
    return True


def is_pairing_phrase(text: str) -> bool:
    import re
    phrase = re.sub(r"[\s，。！？,.!?]", "", text or "")
    return phrase in {"我要绑定词宠", "开始设备配对", "我要绑定设备"}
