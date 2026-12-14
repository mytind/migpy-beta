#!/usr/bin/env python3
"""
================================================================================
MIGPY Client Demonstration Script in Python (v4 Protocol Specification)
100% Identik & Kompatibel dengan Kotlin GatewayClient & UdpChatClient
================================================================================

Skrip ini adalah implementasi referensi lengkap untuk berkomunikasi dengan backend
dan gateway UDP MIGPY v4 menggunakan bahasa Python murni (tanpa dependensi compiler
`protoc` eksternal).

--------------------------------------------------------------------------------
ARSITEKTUR LENGKAP PROTOKOL MIGPY v4:
--------------------------------------------------------------------------------
1. Autentikasi REST API (HTTP POST /v1/login):
   - Mengirimkan kredensial (username & password).
   - Mengembalikan JSON yang berisi Access Token JWT (Bearer Token).

2. Pengelolaan Dompet & Transfer Credit (REST API):
   - `POST /v1/transfer/pin` : Mengatur/mengubah 6-digit PIN transfer.
   - `POST /v1/transfer`     : Transfer credit ke pengguna lain.
     * Keamanan Token = SHA-256 hex string dari (`toUsername` + `access_token`).

3. Informasi Room & Partisipan (REST API):
   - `GET /v1/rooms/{roomId}/users` : Mengambil daftar pengguna live di dalam room.

4. Socket UDP & 3-Way Handshake (Protobuf Envelope v4):
   - Paket UDP dibungkus dalam `Envelope` Protobuf v4 (`migpy.chat.v1.Envelope`).
   - Tahap 1: Client mengirim `OP_HELLO` (Opcode 1, Body field 10: Hello).
   - Tahap 2: Server membalas `OP_CHALLENGE` (Opcode 129 / 0x81, Body field 12: Challenge) -> ekstrak 16-byte `cookie`.
   - Tahap 3: Client mengirim `OP_HELLO_PROOF` (Opcode 2, Body field 11: HelloProof).
   - Tahap 4: Server membalas `OP_HELLO_OK` (Opcode 130 / 0x82, Body field 13: HelloOK) -> ekstrak `assigned_session_id` & `session_key` (32-byte).

5. Sesi Terautentikasi (Connected Session):
   - Setiap paket terautentikasi wajib membawa:
     a) `auth_tag` (Field 8) : Tanda tangan HMAC-SHA256 16-byte dari header + payload menggunakan `session_key`.
     b) `routing_token` (Field 9) : `ChatRoutingToken` Protobuf terenkripsi HMAC yang membawa otorisasi `session_id`, `user_id`, dan `room_id`.
   - Perintah Utama:
     * Keep-Alive Heartbeat : `OP_PING` (Opcode 3, Body field 14).
     * Join Room           : `OP_JOIN` (Opcode 5, Body field 21: RoomRef) -> Server membalas Roster `OP_ROOM_STATE` (Opcode 137 / 0x89).
     * Send Room Message   : `OP_ROOM_MESSAGE` (Opcode 7, Body field 22: RoomMessage -> WireMessage).
     * Kick User Command   : `OP_KICK` (Opcode 15, Body field 20: KickCommand).
     * Leave Room          : `OP_LEAVE` (Opcode 6, Body field 21: RoomRef).
================================================================================
"""

import socket
import json
import time
import threading
import os
import hmac
import hashlib
import requests

# ==============================================================================
# KONFIGURASI ENDPOINT & KREDENSIAL CLIENT
# ==============================================================================

REST_BASE_URL = "https://api.migpy.com/v1"
UDP_GATEWAY_HOST = "gateway.migpy.com"
UDP_GATEWAY_PORT = 9191

USERNAME = "test01"
PASSWORD = "test123"
ROOM_ID = "jakarta-utara"
TARGET_KICK_USER = "hashcode"  # Username target di dalam room untuk contoh tindakan kick

# Bit Capabilities Protokol UDP (Persis seperti UdpCapabilities di Kotlin):
# APP_EVENT_PROTOBUF (1 << 8 = 256) | HEARTBEAT_PROTOBUF (1 << 9 = 512) = 768 (0x0300)
UDP_CAPABILITIES = (1 << 8) | (1 << 9)


# ==============================================================================
# 1. HELPER PROTOBUF WIRE FORMAT (SERIALIZER / DESERIALIZER PURE PYTHON)
# ==============================================================================

def encode_varint(value):
    """
    Meng-encode integer 64-bit/32-bit menjadi format Google Protobuf Base-128 Varint.

    :param value: Integer bernilai non-negatif.
    :return: bytes terenkode varint.
    """
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value & 0x7F)
    return bytes(out)


def decode_varint(buf, pos):
    """
    Mendekode byte varint Google Protobuf dari posisi buffer tertentu.

    :param buf: Buffer byte array.
    :param pos: Indeks posisi mulai membaca.
    :return: Tuple (nilai_integer, posisi_baru_buffer).
    """
    result = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
    raise ValueError("Malformed varint buffer")


def encode_field(field_number, wire_type, data_bytes):
    """
    Meng-encode satu field Protobuf tipe Length-Delimited (wire type 2).
    Tag = (field_number << 3) | wire_type.
    """
    tag = (field_number << 3) | wire_type
    return encode_varint(tag) + encode_varint(len(data_bytes)) + data_bytes


def encode_varint_field(field_number, value):
    """Meng-encode satu field Protobuf tipe Varint (wire type 0)."""
    tag = (field_number << 3) | 0
    return encode_varint(tag) + encode_varint(value)


def encode_bytes_field(field_number, b):
    """Meng-encode field Protobuf bertipe raw bytes (wire type 2)."""
    return encode_field(field_number, 2, b)


def encode_string_field(field_number, s):
    """Meng-encode field Protobuf bertipe string UTF-8 (wire type 2)."""
    return encode_field(field_number, 2, s.encode('utf-8'))


# ==============================================================================
# 2. ENVELOPE & ROUTING TOKEN ENCODERS (Persis ChatEnvelopeProto.kt)
# ==============================================================================

def encode_envelope(version, opcode, flags, session_id, sequence, ack, timestamp, auth_tag, body_field_number, body_bytes, routing_token=b""):
    """
    Serialisasi datagram Protobuf `migpy.chat.v1.Envelope` (v4 Protocol).

    Struktur Header Envelope:
    - Field 1 (FIELD_VERSION)       : uint32 = 4
    - Field 2 (FIELD_OPCODE)        : uint32 = Opcode frame (misal: 1=HELLO, 5=JOIN, 7=MESSAGE)
    - Field 3 (FIELD_FLAGS)         : uint32 = Bitmask flags (1=RELIABLE, 2=ACK, 4=RESPONSE)
    - Field 4 (FIELD_SESSION)       : uint64 = Assigned session ID (0L saat handshake)
    - Field 5 (FIELD_SEQUENCE)      : uint32 = Sequence number pengirim
    - Field 6 (FIELD_ACK)           : uint32 = Sequence number ack terakhir
    - Field 7 (FIELD_TIMESTAMP)     : uint32 = Unix timestamp (detik)
    - Field 8 (FIELD_TAG)           : bytes  = HMAC-SHA256 auth tag 16-byte (WAJIB ADA, b"" jika handshake)
    - Field 9 (FIELD_ROUTING_TOKEN) : bytes  = Signed ChatRoutingToken (opsional, untuk frame terautentikasi)
    - Field 10..29 (BODY_*)         : bytes  = Tipe body sesuai opcode (oneof)
    """
    out = bytearray()
    out.extend(encode_varint_field(1, version))
    out.extend(encode_varint_field(2, opcode))
    out.extend(encode_varint_field(3, flags))
    out.extend(encode_varint_field(4, session_id))
    out.extend(encode_varint_field(5, sequence))
    out.extend(encode_varint_field(6, ack))
    out.extend(encode_varint_field(7, timestamp))
    # Field 8 (FIELD_TAG) WAJIB ditulis selalu di wire format (0x42 0x00 jika b"")
    out.extend(encode_bytes_field(8, auth_tag if auth_tag is not None else b""))
    if routing_token:
        out.extend(encode_bytes_field(9, routing_token))
    out.extend(encode_field(body_field_number, 2, body_bytes))
    return bytes(out)


def encode_routing_token(session_id, user_id, room_id, key):
    """
    Membuat Protobuf `ChatRoutingToken` (Field 9 Envelope) persis seperti `ChatRoutingTokenProto.kt`.

    Struktur Field ChatRoutingToken:
    - Field 1 (version)          : uint32 = 1
    - Field 2 (session_id)       : uint64 = Session ID hasil handshake
    - Field 3 (user_id)          : string = Username pemilik sesi
    - Field 4 (room_id)          : string = Room ID tujuan (opsional)
    - Field 5 (issued_at_unix_ms): uint64 = Epoch ms pembuatan token
    - Field 6 (expires_at_unix_ms): uint64 = Epoch ms kadaluwarsa token (TTL 5 menit)
    - Field 7 (signature)        : bytes  = HMAC-SHA256 16-byte dari field 1..6 menggunakan `key`
    """
    if not session_id or not user_id or not key:
        return b""
    now_ms = int(time.time() * 1000)
    expires_ms = now_ms + (300 * 1000)

    body = bytearray()
    body.extend(encode_varint_field(1, 1))
    body.extend(encode_varint_field(2, session_id))
    body.extend(encode_string_field(3, user_id))
    if room_id:
        body.extend(encode_string_field(4, room_id))
    body.extend(encode_varint_field(5, now_ms))
    body.extend(encode_varint_field(6, expires_ms))

    sig = hmac.new(key, body, hashlib.sha256).digest()[:16]
    body.extend(encode_bytes_field(7, sig))
    return bytes(body)


def calculate_hmac_tag(key, version, opcode, flags, session_id, sequence, ack, timestamp, body_field_number, body_bytes, routing_token=b""):
    """
    Kalkulasi HMAC-SHA256 16-byte persis seperti `ChatEnvelopeProto.kt` di Kotlin.

    Alur:
    1. Encode base envelope dengan tag kosong `b""` di Field 8.
    2. Hitung HMAC-SHA256 dari base envelope menggunakan `key` 32-byte milik sesi.
    3. Ambil 16 byte pertama sebagai auth_tag.
    """
    base = encode_envelope(version, opcode, flags, session_id, sequence, ack, timestamp, b"", body_field_number, body_bytes, routing_token)
    return hmac.new(key, base, hashlib.sha256).digest()[:16]


# ==============================================================================
# 3. BODY ENCODERS PROTOBUF (MESSAGE PAYLOADS)
# ==============================================================================

def encode_hello(token, nonce, capabilities=UDP_CAPABILITIES):
    """Payload Hello (Opcode 1, Field 10): Field 1=token, Field 2=nonce, Field 3=capabilities."""
    body = bytearray()
    body.extend(encode_bytes_field(1, token.encode('utf-8')))
    body.extend(encode_bytes_field(2, nonce))
    body.extend(encode_varint_field(3, capabilities))
    return bytes(body)


def encode_hello_proof(cookie, nonce, token, capabilities=UDP_CAPABILITIES):
    """Payload HelloProof (Opcode 2, Field 11): Field 1=cookie, Field 2=nonce, Field 3=token, Field 4=capabilities."""
    body = bytearray()
    body.extend(encode_bytes_field(1, cookie))
    body.extend(encode_bytes_field(2, nonce))
    body.extend(encode_bytes_field(3, token.encode('utf-8')))
    body.extend(encode_varint_field(4, capabilities))
    return bytes(body)


def encode_ping(nonce=b""):
    """Payload Ping (Opcode 3, Field 14): Field 1=nonce."""
    body = bytearray()
    body.extend(encode_bytes_field(1, nonce))
    return bytes(body)


def encode_room_ref(room_id):
    """Payload RoomRef (Opcode 5/6, Field 21): Field 1=room_id."""
    body = bytearray()
    body.extend(encode_string_field(1, room_id))
    return bytes(body)


def encode_wire_message(text):
    """
    Payload WireMessage untuk isi pesan teks chat.
    Field 1=id (16-byte UUID), Field 2=clientMessageId (16-byte UUID), Field 3=contentType (1=Text), Field 4=flags (0), Field 5=content (bytes UTF-8).
    """
    msg_id = os.urandom(16)
    client_msg_id = os.urandom(16)
    content_bytes = text.encode('utf-8')

    body = bytearray()
    body.extend(encode_bytes_field(1, msg_id))
    body.extend(encode_bytes_field(2, client_msg_id))
    body.extend(encode_varint_field(3, 1))
    body.extend(encode_varint_field(4, 0))
    body.extend(encode_bytes_field(5, content_bytes))
    return bytes(body)


def encode_room_message(room_id, text):
    """Payload RoomMessage (Opcode 7, Field 22): Field 1=room_id, Field 2=WireMessage."""
    wire_msg = encode_wire_message(text)
    body = bytearray()
    body.extend(encode_string_field(1, room_id))
    body.extend(encode_bytes_field(2, wire_msg))
    return bytes(body)


def encode_kick_command(room_id, target, initiator="", reason=""):
    """
    Payload KickCommand (Opcode 15, Field 20): Field 1=room_id, Field 2=initiator, Field 3=target, Field 4=reason.
    Persis seperti `ChatKickProto.kt` di Kotlin.
    """
    body = bytearray()
    body.extend(encode_string_field(1, room_id))
    if initiator:
        body.extend(encode_string_field(2, initiator))
    body.extend(encode_string_field(3, target))
    if reason:
        body.extend(encode_string_field(4, reason))
    return bytes(body)


# ==============================================================================
# 4. PROTOBUF PARSER / DECODER HELPERS
# ==============================================================================

def parse_envelope(data):
    """Mendekode tag & value dari buffer biner envelope Protobuf."""
    pos = 0
    fields = {}
    while pos < len(data):
        tag, pos = decode_varint(data, pos)
        field_number = tag >> 3
        wire_type = tag & 7
        if wire_type == 0:
            val, pos = decode_varint(data, pos)
            fields[field_number] = val
        elif wire_type == 2:
            length, pos = decode_varint(data, pos)
            val = data[pos:pos+length]
            pos += length
            fields[field_number] = val
        elif wire_type == 1:
            val = data[pos:pos+8]
            pos += 8
            fields[field_number] = val
        elif wire_type == 5:
            val = data[pos:pos+4]
            pos += 4
            fields[field_number] = val
        else:
            raise ValueError(f"Unsupported wire type {wire_type}")
    return fields


def parse_nested_body(body_bytes):
    """Helper shortcut untuk membaca sub-message Protobuf bertingkat."""
    return parse_envelope(body_bytes)


def parse_room_member(member_bytes):
    """Mendekode satu objek `RoomStateMember` dari Roster `OP_ROOM_STATE` (ChatRoomStateProto.kt)."""
    sub = parse_nested_body(member_bytes)
    username = sub.get(1, b"").decode('utf-8', errors='ignore') if 1 in sub and isinstance(sub[1], bytes) else ""
    role = sub.get(2, 1) if 2 in sub else 1
    badge = sub.get(4, b"").decode('utf-8', errors='ignore') if 4 in sub and isinstance(sub[4], bytes) else ""
    return {"username": username, "role": role, "badge": badge}


def parse_room_state_members(body_bytes):
    """
    Mendekode snapshot Roster partisipan room dari `OP_ROOM_STATE` (Opcode 137 / 0x89).
    Persis seperti `ChatRoomStateProto.kt` di Kotlin.
    """
    members = []
    pos = 0
    while pos < len(body_bytes):
        try:
            tag, pos = decode_varint(body_bytes, pos)
            field_number = tag >> 3
            wire_type = tag & 7
            if wire_type == 0:
                _, pos = decode_varint(body_bytes, pos)
            elif wire_type == 2:
                length, pos = decode_varint(body_bytes, pos)
                val_bytes = body_bytes[pos:pos+length]
                pos += length
                if field_number == 5:  # Field 5 pada RoomState = repeated RoomStateMember
                    m = parse_room_member(val_bytes)
                    if m["username"]:
                        members.append(m)
            elif wire_type == 1:
                pos += 8
            elif wire_type == 5:
                pos += 4
            else:
                break
        except Exception:
            break
    return members


# ==============================================================================
# 5. REST API SERVICES (LOGIN, TRANSFER, ROOM PARTICIPANTS)
# ==============================================================================

def step1_login_api():
    """Langkah 1: Mengirim HTTP POST /v1/login untuk mendapatkan Access Token JWT."""
    url = f"{REST_BASE_URL}/login"
    payload = {"username": USERNAME, "password": PASSWORD, "invisible": False}
    print(f"[HTTP] Login ke {url} (User: '{USERNAME}')...")
    try:
        response = requests.post(url, json=payload, timeout=10)
        if response.status_code == 200:
            token = response.json().get("data", {}).get("token")
            print(f"[HTTP] ✅ Login Sukses! Token: {token[:25]}...")
            return token
        else:
            print(f"[HTTP] ❌ Login Gagal ({response.status_code}): {response.text}")
            return None
    except Exception as e:
        print(f"[HTTP] ❌ Error REST API Login: {e}")
        return None


def set_transfer_pin(token, password=PASSWORD, new_pin="123456"):
    """
    Mengatur / mengubah PIN 6-digit untuk transfer credit (HTTP POST /v1/transfer/pin).

    :param token: Access Token JWT hasil login.
    :param password: Password akun pengirim.
    :param new_pin: PIN 6-digit angka baru (misal "123456").
    """
    url = f"{REST_BASE_URL}/transfer/pin"
    headers = {"Authorization": f"Bearer {token}"}
    payload = {"password": password, "newPin": new_pin}
    print(f"[HTTP] Mengatur PIN Transfer (POST /v1/transfer/pin)...")
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=10)
        if response.status_code in (200, 201):
            print("[HTTP] ✅ PIN Transfer Berhasil Diatur!")
            return True
        else:
            print(f"[HTTP] ⚠️ Set PIN Response ({response.status_code}): {response.text}")
            return False
    except Exception as e:
        print(f"[HTTP] ❌ Error Set PIN: {e}")
        return False


def transfer_credit(token, to_username, amount, pin="123456"):
    """
    Transfer Credit ke pengguna lain via REST API (HTTP POST /v1/transfer).

    Persyaratan Keamanan Backend Spesifikasi §8.4:
    - `token` : String SHA-256 Hex 64-karakter dari (`to_username` + `access_token`).
    - `pin`   : PIN 6-digit angka pengirim.

    :param token: Access Token JWT pengirim.
    :param to_username: Username penerima transfer.
    :param amount: Nominal credit yang ditransfer.
    :param pin: PIN 6-digit transfer.
    """
    url = f"{REST_BASE_URL}/transfer"
    headers = {"Authorization": f"Bearer {token}"}

    # SHA-256 Hex String dari (to_username + token)
    security_token = hashlib.sha256((to_username + token).encode('utf-8')).hexdigest()

    payload = {
        "toUsername": to_username,
        "amount": amount,
        "token": security_token,
        "pin": pin
    }
    print(f"[HTTP] Transfer Credit ({amount} CR) ke '{to_username}'...")
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=10)
        if response.status_code == 200:
            res_data = response.json()
            data_obj = res_data.get("data", {})
            sisa_saldo = data_obj.get("balanceAfter") or data_obj.get("balance") or "OK"
            print(f"[HTTP] ✅ Transfer Credit BERHASIL! ({amount} CR ke '{to_username}' | Sisa Saldo: {sisa_saldo})")
            return res_data
        else:
            print(f"[HTTP] ❌ Transfer Credit Gagal ({response.status_code}): {response.text}")
            return None
    except Exception as e:
        print(f"[HTTP] ❌ Error Transfer Credit: {e}")
        return None


def step1c_get_room_participants_api(token, room_id=ROOM_ID):
    """
    Mengambil daftar pengguna yang sedang aktif di dalam room via REST API (HTTP GET /v1/rooms/{roomId}/users).

    :param token: Access Token JWT.
    :param room_id: ID room target (misal: "jakarta-utara").
    """
    url = f"{REST_BASE_URL}/rooms/{room_id}/users"
    headers = {"Authorization": f"Bearer {token}"}
    print(f"[HTTP] Mengambil partisipan room '{room_id}' (GET /v1/rooms/{room_id}/users)...")
    try:
        response = requests.get(url, headers=headers, timeout=10)
        if response.status_code == 200:
            data_obj = response.json().get("data", {})
            users = data_obj.get("users", []) if isinstance(data_obj, dict) else (data_obj if isinstance(data_obj, list) else [])
            names = [u.get("username") or u.get("name") or str(u.get("id")) for u in users if isinstance(u, dict)]
            print(f"[HTTP] ✅ Partisipan Room REST ({len(names)} user): {names}")
            return names
        else:
            print(f"[HTTP] ❌ Gagal partisipan ({response.status_code})")
            return None
    except Exception as e:
        print(f"[HTTP] ❌ Error partisipan: {e}")
        return None


# ==============================================================================
# 6. KONEKSI SOCKET UDP & HANDSHAKE 3-WAY (100% PERSIS KOTLIN UDPCHATCLIENT)
# ==============================================================================

def step2_udp_handshake_and_session(token):
    """
    Membuka koneksi socket UDP, menjalankan Handshake v4 3-Way, serta mengelola sesi terautentikasi.

    Alur Handshake:
    1. Resolusi Host DNS `gateway.migpy.com` -> IP Target.
    2. Socket Setup & Connect (Buffer size 1MB, handshake timeout 5 detik).
    3. Generate 16-byte random `client_nonce`.
    4. Kirim `OP_HELLO` (Opcode 1) -> Terima `OP_CHALLENGE` (Opcode 129 / 0x81) & ambil 16-byte `cookie`.
    5. Kirim `OP_HELLO_PROOF` (Opcode 2) -> Terima `OP_HELLO_OK` (Opcode 130 / 0x82) & ambil `session_id` & `session_key`.
    6. Setelah CONNECTED: jalankan Heartbeat Thread (OP_PING / Opcode 3) & aktivasi event loop.
    """
    try:
        resolved_ip = socket.gethostbyname(UDP_GATEWAY_HOST)
    except socket.gaierror as e:
        print(f"[UDP] ❌ Gagal DNS host {UDP_GATEWAY_HOST}: {e}")
        return

    server_address = (resolved_ip, UDP_GATEWAY_PORT)
    print(f"\n[UDP] Membuka Socket ke {resolved_ip}:{UDP_GATEWAY_PORT} ({UDP_GATEWAY_HOST})")

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1048576)  # 1MB receive buffer
    except Exception:
        pass

    sock.connect(server_address)
    sock.settimeout(5.0)  # Timeout handshake 5 detik

    client_nonce = os.urandom(16)

    try:
        # Tahap 1: Kirim OP_HELLO (Opcode 1)
        print("[UDP] 🔄 Handshake v4: Mengirim OP_HELLO (Opcode 1)...")
        now_sec = int(time.time())
        hello_body = encode_hello(token, client_nonce)
        hello_env = encode_envelope(4, 1, 0, 0, 0, 0, now_sec, b"", 10, hello_body)
        sock.send(hello_env)

        # Tahap 2: Terima OP_CHALLENGE (Opcode 129 / 0x81)
        data = sock.recv(16432)
        env = parse_envelope(data)
        if env.get(2) == 132:
            print("[UDP] ❌ Gateway menolak handshake.")
            sock.close()
            return

        cookie = parse_nested_body(env.get(12, b"")).get(1, b"\x00" * 16)
        print("[UDP] 🔄 Handshake v4: OP_CHALLENGE diterima. Mengirim OP_HELLO_PROOF (Opcode 2)...")

        # Tahap 3: Kirim OP_HELLO_PROOF (Opcode 2)
        proof_body = encode_hello_proof(cookie, client_nonce, token)
        proof_env = encode_envelope(4, 2, 0, 0, 0, 0, int(time.time()), b"", 11, proof_body)
        sock.send(proof_env)

        # Tahap 4: Terima OP_HELLO_OK (Opcode 130 / 0x82)
        data = sock.recv(16432)
        env = parse_envelope(data)
        assigned_session_id = env.get(4, 0)

        ok_fields = parse_nested_body(env.get(13, b""))
        session_key = ok_fields.get(2, b"")
        user_id = ok_fields.get(5, b"").decode('utf-8', errors='ignore')

        print(f"[UDP] ✅ Handshake BERHASIL! (Session ID: {assigned_session_id} | User: '{user_id}')")

    except socket.timeout:
        print("[UDP] ❌ Handshake TIMEOUT. Gateway tidak merespons.")
        sock.close()
        return
    except Exception as e:
        print(f"[UDP] ❌ Error Handshake: {e}")
        sock.close()
        return

    # Sesi Terautentikasi (CONNECTED)
    running = threading.Event()
    running.set()
    seq_counter = [1]

    def send_authenticated_frame(opcode, body_field_number, body_bytes, reliable=False, room_id=ROOM_ID):
        """Helper internal untuk membungkus frame terautentikasi HMAC & ChatRoutingToken."""
        seq_val = seq_counter[0]
        seq_counter[0] += 1
        flags = 1 if reliable else 0
        now_sec = int(time.time())
        routing_token = encode_routing_token(assigned_session_id, user_id, room_id, session_key)
        tag = calculate_hmac_tag(session_key, 4, opcode, flags, assigned_session_id, seq_val, 0, now_sec, body_field_number, body_bytes, routing_token)
        env = encode_envelope(4, opcode, flags, assigned_session_id, seq_val, 0, now_sec, tag, body_field_number, body_bytes, routing_token)
        sock.send(env)

    def send_room_message(text, target_room=ROOM_ID):
        """Mengirim pesan teks chat ke room (OP_ROOM_MESSAGE / Opcode 7)."""
        print(f"[UDP -> OUT] 💬 Send CHAT ke '{target_room}': \"{text}\"")
        msg_body = encode_room_message(target_room, text)
        send_authenticated_frame(opcode=7, body_field_number=22, body_bytes=msg_body, reliable=True, room_id=target_room)

    def send_kick(target_user, reason="Spamming"):
        """Mengirim perintah Kick user di room (OP_KICK / Opcode 15)."""
        print(f"[UDP -> OUT] ⚡ Send KICK user '{target_user}' di room '{ROOM_ID}' (Alasan: {reason})")
        kick_body = encode_kick_command(ROOM_ID, target_user, initiator=user_id, reason=reason)
        send_authenticated_frame(opcode=15, body_field_number=20, body_bytes=kick_body, reliable=True, room_id=ROOM_ID)

    def send_leave_room(target_room=ROOM_ID):
        """Mengirim perintah keluar dari room (OP_LEAVE / Opcode 6)."""
        print(f"[UDP -> OUT] 🚪 Send LEAVE room '{target_room}'")
        leave_body = encode_room_ref(target_room)
        send_authenticated_frame(opcode=6, body_field_number=21, body_bytes=leave_body, reliable=True, room_id=target_room)

    def heartbeat_worker():
        """Background Worker Thread untuk pengiriman Heartbeat PING berkala (15 detik)."""
        while running.is_set():
            try:
                ping_body = encode_ping(client_nonce)
                send_authenticated_frame(opcode=3, body_field_number=14, body_bytes=ping_body, reliable=False, room_id="")
                print("[UDP -> OUT] 💓 Keep-Alive PING")
            except Exception as e:
                print(f"[UDP -> OUT] PING Error: {e}")
            time.sleep(15)

    hb_thread = threading.Thread(target=heartbeat_worker, daemon=True)
    hb_thread.start()

    try:
        # 1. Mengirim perintah JOIN Room (Opcode 5)
        print(f"[UDP -> OUT] 🚪 Send JOIN room '{ROOM_ID}' (Opcode 5)")
        join_body = encode_room_ref(ROOM_ID)
        send_authenticated_frame(opcode=5, body_field_number=21, body_bytes=join_body, reliable=True, room_id=ROOM_ID)

        # 2. Demo Urutan Aktivitas Otomatis
        def demo_sequence():
            time.sleep(2)
            send_room_message(f"Halo teman-teman di {ROOM_ID}! Salam dari Python Client v4.", ROOM_ID)

            time.sleep(2)
            if TARGET_KICK_USER:
                send_kick(TARGET_KICK_USER, reason="Menunggu aturan room")

            time.sleep(3)
            send_leave_room(ROOM_ID)

        threading.Thread(target=demo_sequence, daemon=True).start()

        # Non-blocking Socket Loop dengan Timeout 1.0 detik agar responsif terhadap SIGINT (Ctrl+C)
        sock.settimeout(1.0)
        while running.is_set():
            try:
                packet = sock.recv(16432)
            except socket.timeout:
                continue
            except Exception as e:
                if not running.is_set():
                    break
                print(f"[UDP Socket Error]: {e}")
                break

            env = parse_envelope(packet)
            opcode = env.get(2)

            if opcode == 137:  # OP_ROOM_STATE (0x89)
                members = parse_room_state_members(env.get(22, env.get(20, b"")))
                roster = [m['username'] for m in members if m['username']]
                print(f"[UDP <- IN] 🎉 JOINED ROOM '{ROOM_ID}' | Roster UDP ({len(roster)} user): {roster}")
            elif opcode == 133:  # OP_ROOM_EVENT (0x85)
                sub = parse_nested_body(env.get(22, b""))
                wire_sub = parse_nested_body(sub.get(2, b""))
                txt = wire_sub.get(5, b"").decode('utf-8', errors='ignore')
                print(f"[UDP <- IN] 💬 CHAT INBOUND: \"{txt}\"")
            elif opcode == 138:  # OP_APP_EVENT (0x8A)
                sub = parse_nested_body(env.get(20, env.get(25, b"")))
                evt_name = sub.get(1, b"").decode('utf-8', errors='ignore') if isinstance(sub.get(1), bytes) else ""
                err_name = sub.get(2, b"").decode('utf-8', errors='ignore') if isinstance(sub.get(2), bytes) else ""
                print(f"[UDP <- IN] 📢 APP_EVENT (Event: '{evt_name}' | Error: '{err_name or 'None'}')")
            elif opcode == 139:  # OP_KICK_VOTE_STATUS (0x8B)
                print(f"[UDP <- IN] 🗳️ KICK_VOTE_STATUS Diterima")
            elif opcode == 140:  # OP_KICK_RESULT (0x8C)
                print(f"[UDP <- IN] ⚠️ KICK_RESULT Diterima")
            elif opcode == 131:  # OP_PONG (0x83)
                print(f"[UDP <- IN] 💓 PONG (Heartbeat OK)")
            elif opcode == 132:  # OP_ERROR (0x84)
                print(f"[UDP <- IN] ❌ SERVER ERROR (Opcode 132)")
            else:
                print(f"[UDP <- IN] Packet Opcode {opcode} ({len(packet)} bytes)")

    except KeyboardInterrupt:
        print("\n[UDP] Dihentikan oleh user (Ctrl+C).")
    finally:
        running.clear()
        sock.close()
        print("[UDP] Socket ditutup. Selesai.")


# ==============================================================================
# ENTRY POINT UTAMA SCRIPT DEMO
# ==============================================================================

if __name__ == "__main__":
    print("=== MIGPY Python Client Demo (Full Protocol Specification & Clean Output) ===")
    jwt_token = step1_login_api()
    if jwt_token:
        # Opsional Contoh 1: Atur PIN Transfer 6-digit (Password + New PIN)
        # set_transfer_pin(jwt_token, password=PASSWORD, new_pin="123456")

        # Opsional Contoh 2: Transfer Credit (Transfer ke 'hashcode' sebesar 10 CR dengan PIN '123456')
        # transfer_credit(jwt_token, to_username="hashcode", amount=10, pin="123456")

        # Mengambil daftar partisipan room via REST API
        step1c_get_room_participants_api(jwt_token, ROOM_ID)

        # Menjalankan koneksi UDP Handshake, Join Room, Roster, Chat, Kick, & Leave Room
        step2_udp_handshake_and_session(jwt_token)
    else:
        print("[MAIN] Proses dihentikan karena autentikasi HTTP gagal.")
