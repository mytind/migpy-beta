# Panduan Klien: Login, Keep Alive, dan Chat Room

Dokumen ini menjelaskan cara sebuah klien terhubung ke layanan chat, mulai dari
login sampai dapat mengirim pesan dan melakukan moderasi room.

Panduan ini bersifat umum dan tidak bergantung pada bahasa pemrograman atau
framework tertentu. Semua contoh payload menggunakan JSON agar mudah dibaca;
pada transport UDP, payload aplikasi sebenarnya dibungkus dalam `AppFrame`
Protobuf.

---

## 1. Ringkasan alur

Ada tiga lapisan yang harus dipahami:

| Lapisan | Media | Digunakan untuk |
|---|---|---|
| REST API | HTTP/HTTPS | Login, refresh token, data room, dan operasi non-chat |
| Transport UDP | Datagram UDP | Membuka sesi, heartbeat transport, dan pengiriman frame |
| Aplikasi chat | JSON di dalam `AppFrame` | Join/leave room, teks room, dan ping aplikasi |

Urutan besarnya:

```text
1. Login lewat REST          -> mendapatkan access token
2. Buka sesi UDP             -> handshake dan autentikasi transport
3. Tunggu auth_ok            -> sesi chat siap
4. Kirim heartbeat berkala   -> sesi tetap hidup
5. Join room                 -> mulai menerima dan mengirim pesan
6. Kirim teks / kick         -> lewat frame aplikasi
7. Leave room                -> keluar dari room
```

Login user **tidak** dilakukan lewat UDP. UDP hanya menerima access token yang
sudah diperoleh dari REST.

---

## 2. Endpoint dan konfigurasi

### 2.1 REST API

Semua endpoint REST berada di bawah base URL:

```text
<base-url>/v1/
```

Contoh:

```text
<base-url>/v1/login
```

Base URL, sertifikat TLS, dan batas laju request ditentukan oleh operator
layanan. Klien tidak boleh meng-hardcode alamat produksi di dalam source code
yang dibagikan.

### 2.2 Gateway UDP

Host dan port gateway UDP diberikan oleh operator layanan, misalnya:

```text
UDP host: gateway-migpy
UDP port: 9191
```

Gunakan endpoint UDP yang disediakan untuk lingkungan yang sedang dipakai.
Jangan mengarahkan klien produksi ke server pengembangan.

### 2.3 Format data

- REST memakai `Content-Type: application/json`.
- Frame aplikasi chat memakai JSON yang di-encode ke dalam `AppFrame` Protobuf.
- Beberapa perintah memakai payload Protobuf langsung, misalnya
  `OP_SLASH_COMMAND`.

---

## 3. Login lewat REST

### 3.1 Request

```http
POST /v1/login
Content-Type: application/json
```

Body:

```json
{
  "username": "alice",
  "password": "rahasia",
  "invisible": false
}
```

Field:

| Field | Wajib | Keterangan |
|---|---|---|
| `username` | Ya | Username akun |
| `password` | Ya | Password akun |
| `invisible` | Tidak | Default `false`; jika `true`, user tampil offline |

Request login tidak memerlukan header `Authorization`.

### 3.2 Response sukses

Response memakai envelope:

```json
{
  "status": "success",
  "data": {
    "token": "eyJhbGciOi...",
    "refreshToken": "def50200...",
    "expiresIn": 300,
    "username": "alice"
  }
}
```

Field penting:

| Field | Keterangan |
|---|---|
| `data.token` | Access token untuk REST dan handshake UDP |
| `data.refreshToken` | Token untuk memperbarui sesi |
| `data.expiresIn` | Masa berlaku access token dalam detik |
| `data.username` | Username akun yang login |

Response dapat membawa data profil tambahan, seperti kontak, level, kredit,
avatar, atau status presence. Klien harus mengabaikan field yang tidak
dikenalnya.

### 3.3 Response gagal

Bentuk error:

```json
{
  "error": "<ERROR_TYPE>",
  "data": {
    "message": "Penjelasan dari server"
  }
}
```

Klien harus menampilkan `data.message` bila tersedia, tanpa membocorkan detail
internal server. Jika login gagal, jangan membuka sesi UDP.

### 3.4 Setelah login berhasil

Setelah menerima token:

1. Simpan access token dan refresh token dengan aman.
2. Jadwalkan refresh sebelum `expiresIn` habis.
3. Buka sesi UDP menggunakan access token.
4. Jangan mengirim password ke gateway UDP.

---

## 4. Membuka sesi UDP

### 4.1 Handshake transport

Handshake dilakukan sebelum frame chat boleh dikirim:

| Arah | Opcode | Nama | Fungsi |
|---|---:|---|---|
| Client → Server | `0x01` | `HELLO` | Mengirim access token dan parameter sesi |
| Server → Client | `0x81` | `CHALLENGE` | Memberikan tantangan |
| Client → Server | `0x02` | `HELLO_PROOF` | Membuktikan kepemilikan token |
| Server → Client | `0x82` | `HELLO_OK` | Memberikan `session_id` dan session key |

Setelah `HELLO_OK`:

- semua frame memakai `session_id` dari server;
- integritas frame dilindungi dengan session key;
- frame dengan sesi lama akan ditolak atau dibuang server.

`HELLO_OK` hanya berarti transport siap. Sesi chat belum siap sampai klien
menerima `auth_ok`.

### 4.2 `auth_ok`

Server mengirim event sistem `auth_ok` setelah sesi terdaftar:

```json
{
  "event": "system",
  "time": 1730000000000,
  "data": {
    "type": "auth_ok",
  }
}
```



Setelah `auth_ok` diterima, klien boleh:

- mengirim heartbeat aplikasi;
- melakukan join room;
- mengirim pesan;
- menerima event chat.

Jika `auth_ok` tidak diterima dalam batas waktu yang wajar, klien harus
menganggap autentikasi gagal dan mencoba ulang atau meminta login baru.

Rekomendasi:

- timeout autentikasi: 15 detik per percobaan;
- maksimal 3 percobaan;
- backoff eksponensial, mulai dari 2 detik.

---

## 5. Keep alive

Ada dua mekanisme heartbeat yang berjalan bersamaan. Keduanya memiliki fungsi
berbeda dan tidak saling menggantikan.

### 5.1 Heartbeat aplikasi

Klien mengirim ping aplikasi secara berkala:

```json
{
  "type": "ping"
}
```

Ping ini dikirim sebagai JSON di dalam `OP_APP_FRAME` (`0x0C`), bukan sebagai
`OP_PING` transport.

Rekomendasi interval: **30 detik**.

Server menggunakan ping ini untuk menilai apakah sesi chat masih aktif. Jika
tidak ada ping dalam jangka waktu tertentu, server dapat menganggap sesi
timeout. Klien harus mengirim ping lebih sering daripada batas timeout server.

### 5.2 Heartbeat transport

Selain ping aplikasi, klien menjaga jalur UDP dengan dua paket:

| Opcode | Nama | Balasan | Fungsi |
|---|---:|---|---|
| `0x10` | `OP_HEARTBEAT` | Tidak ada balasan khusus | Menjaga binding sesi dan metadata |
| `0x03` | `OP_PING` | `OP_PONG` (`0x83`) | Membuktikan gateway masih menjawab |

Rekomendasi interval: **30 detik**, mengirim `OP_HEARTBEAT` lalu `OP_PING`.

`OP_HEARTBEAT` dapat membawa metadata sesi, termasuk identitas user dan token.
Jangan mencetak payload ini ke log publik.

### 5.3 Deteksi koneksi mati

Klien sebaiknya memiliki watchdog:

1. Periksa waktu frame masuk terakhir secara berkala, misalnya setiap 10 detik.
2. Jika tidak ada frame masuk selama 90 detik, anggap koneksi mati.
3. Tutup sesi lama dan lakukan reconnect.
4. Setelah tersambung, autentikasi ulang dan join kembali room yang masih
   diikuti.

Rekomendasi reconnect:

- tunggu 1 detik sebelum percobaan pertama;
- maksimal 3 percobaan autentikasi;
- gunakan backoff eksponensial;
- hentikan reconnect jika koneksi memang sengaja ditutup oleh user.

### 5.4 Ringkasan

| Mekanisme | Interval | Tujuan |
|---|---:|---|
| Ping aplikasi `{"type":"ping"}` | 30 detik | Liveness sesi chat |
| `OP_HEARTBEAT` | 30 detik | Menjaga binding sesi UDP |
| `OP_PING` | 30 detik | Mendapat `OP_PONG` |
| Watchdog | cek 10 detik, timeout 90 detik | Mendeteksi koneksi mati |
| Reconnect | 1 detik + 3 percobaan | Memulihkan koneksi |

---

## 6. Masuk room

### 6.1 Prasyarat

- Sesi UDP sudah aktif dan `auth_ok` sudah diterima.
- User memenuhi syarat untuk masuk room.
- Klien tidak sedang menunggu join lain. Lakukan join satu per satu.

### 6.2 Perintah join

Kirim command JSON berikut sebagai `OP_APP_FRAME` (`0x0C`):

```json
{
  "message": "room",
  "data": {
    "to": "indonesia-chat",
    "type": "command",
    "content": {
      "cmd": "join_room"
    }
  }
}
```

Catatan:

- `to` adalah ID room.
- `type` harus `"command"`.
- Nama command adalah `join_room`.
- Jangan memakai opcode lama `OP_JOIN` (`0x05`) untuk alur ini.

### 6.3 Response sukses

Server membalas event `room` dengan `action` bernilai `"joined"`. Response
untuk user yang baru join membawa snapshot anggota dan metadata room:

```json
{
  "event": "room",
  "time": 1730000001000,
  "data": {
    "action": "joined",
    "roomId": "indonesia-chat",
    "roomName": "Indonesia Chat",
    "owner": "alice",
    "description": "Room obrolan umum",
    "users": [
      {
        "username": "alice",
        "role": "owner",
        "level": 4,
        "status": "online"
      }
    ]
  }
}
```

Join dianggap berhasil jika:

1. `event` adalah `"room"`;
2. `action` adalah `"joined"`;
3. `roomId` sama dengan room yang di-join;
4. terdapat array `users` (boleh kosong), atau metadata `roomName`, `owner`,
   atau `description` yang tidak kosong.

Jika tidak ada respons dalam **10 detik**, klien harus menganggap join gagal
dan tidak menampilkan room sebagai aktif. `ROOM_ALREADY_JOINED` dapat
diperlakukan sebagai sukses karena user memang sudah berada di room.

### 6.4 Error join yang umum

| Error | Arti |
|---|---|
| `ROOM_NOT_FOUND` | Room tidak ditemukan |
| `ROOM_FULL` | Kapasitas room penuh |
| `ROOM_LOCKED` | Room sedang dikunci |
| `BANNED_FROM_ROOM` | User dilarang masuk room |
| `ROOM_JOIN_COOLDOWN` | User masih dalam cooldown setelah dikeluarkan, atau 6 detik setelah keluar room sendiri |
| `LEVEL_TOO_LOW` | Level user tidak mencukupi |
| `KICKED` | User dikeluarkan dari room |

Tampilkan error pada aksi join, bukan sebagai pesan di riwayat room yang belum
pernah dimasuki.

Role global **ADMINISTRATOR/ADMIN/CS** serta owner/moderator room tidak dikenai
`ROOM_FULL` maupun `ROOM_JOIN_COOLDOWN`: mereka tetap bisa masuk room yang sudah
penuh dan langsung berpindah room tanpa jeda. Pengecualian ini diputuskan
gateway dari role di PostgreSQL; klien hanya menampilkan hasilnya.

### 6.5 Join ulang setelah reconnect

Setelah koneksi pulih, klien dapat mengirim `join_room` kembali untuk room yang
masih ingin diikuti.

Aturan yang disarankan:

- kirim satu join pada satu waktu;
- tunggu respons sebelum mengirim join berikutnya;
- jangan otomatis join kembali ke room yang baru saja ditinggalkan user;
- setelah aplikasi ditutup paksa, bersihkan membership lama dengan
  `leave_room` sebelum memulai sesi baru;
- leave yang bukan aksi user keluar room (bersihkan membership sisa proses
  sebelumnya, logout, shutdown proses) dikirim dengan `"automatic": true`
  supaya gateway tidak memulai jeda 6 detik yang akan menahan JOIN berikutnya.
  Flag ini hanya dihormati bila sesi pengirim belum terdaftar di room.

---

## 7. Keluar room

### 7.1 Perintah leave

Kirim command JSON berikut sebagai `OP_APP_FRAME` (`0x0C`):

```json
{
  "message": "room",
  "data": {
    "to": "indonesia-chat",
    "type": "command",
    "content": {
      "cmd": "leave_room"
    }
  }
}
```

Jangan memakai opcode lama `OP_LEAVE` (`0x06`) untuk alur ini.

Tambahkan `"automatic": true` di dalam `content` untuk leave housekeeping
(membersihkan membership sisa proses sebelumnya, logout, atau shutdown proses):

```json
{
  "message": "room",
  "data": {
    "to": "indonesia-chat",
    "type": "command",
    "content": {
      "cmd": "leave_room",
      "automatic": true
    }
  }
}
```

Leave `automatic` tetap mengeluarkan user dari room, tetapi gateway **tidak**
memulai jeda 6 detik untuk member biasa sesudahnya. Tanpa flag ini, JOIN tepat
setelah app dibuka lagi akan ditolak `ROOM_JOIN_COOLDOWN`.

Flag ini **hanya dihormati bila sesi pengirim belum terdaftar di room**
(kasus cleanup cold start). Leave dari sesi yang sedang duduk di room selalu
dianggap aksi user dan tetap memulai jeda 6 detik, berapa pun isi flag-nya.

### 7.2 Sifat operasi

Leave dapat dilakukan tanpa menunggu ACK khusus:

- kirim `leave_room`;
- tutup sesi room di klien;
- hapus room dari daftar room aktif;
- cegah join ulang otomatis ke room tersebut.

Jika koneksi sudah terputus, server akan membersihkan membership berdasarkan
timeout koneksi. Klien tetap harus menutup sesi room secara lokal.

### 7.3 Saat logout

Sebelum menutup socket, kirim `leave_room` untuk semua room yang masih
diikuti. Ini mencegah user tertinggal sebagai anggota room di server.

Urutan yang disarankan:

```text
leave_room untuk setiap room
  -> tutup sesi UDP
  -> hapus token lokal
```

---

## 8. Mengirim teks ke room

### 8.1 Payload teks

Kirim sebagai `OP_APP_FRAME` (`0x0C`):

```json
{
  "message": "room",
  "data": {
    "to": "indonesia-chat",
    "content": "halo semua",
    "type": "text"
  }
}
```

Field:

| Field | Wajib | Keterangan |
|---|---|---|
| `message` | Ya | Harus `"room"` |
| `data.to` | Ya | ID room tujuan |
| `data.content` | Ya | Isi pesan |
| `data.type` | Ya | Harus `"text"` |

### 8.2 Membalas pesan

Untuk membalas pesan tertentu, tambahkan field opsional:

```json
{
  "message": "room",
  "data": {
    "to": "indonesia-chat",
    "content": "setuju",
    "type": "text",
    "replyToId": "msg-123",
    "replyToSender": "budi",
    "replyToContent": "Halo"
  }
}
```

Kirim field `replyTo*` hanya jika nilainya tersedia.

### 8.3 Teks yang diawali `/`

Input yang diawali `/` diperlakukan sebagai slash command, bukan teks biasa.
Klien harus mengirimnya melalui jalur `OP_SLASH_COMMAND` (`0x0E`).

Jika command tidak dikenal, server akan mengembalikan error command. Tampilkan
error tersebut di room tempat command dikirim.

### 8.4 Hasil pengiriman

Pesan yang berhasil diproses akan disiarkan server sebagai event `room` dengan
`action` bernilai `"message"`. Klien dapat menampilkan pesan berdasarkan event
tersebut.

Pengiriman teks tidak memerlukan request REST.

---

## 9. Kick user dari room

### 9.1 Perintah

Kick dikirim sebagai slash command:

```text
/kick <username>
```

Payload menggunakan `OP_SLASH_COMMAND` (`0x0E`) dengan Protobuf `SlashCommand`:

| Field | Nomor | Nilai untuk `/kick budi` |
|---|---:|---|
| `room_id` | 1 | `indonesia-chat` |
| `command` | 2 | `kick` |
| `args` | 3 | `budi` |
| `target` | 4 | Kosong untuk command room |

`target` hanya digunakan untuk slash command private. Untuk kick room, konteks
tujuan ada di `room_id`.

Kick **bukan** `OP_KICK` (`0x0F`) dan **bukan** pesan teks biasa.

### 9.2 Perilaku server

Otoritas kick divalidasi **hanya** di gateway `migpy-go` dari sesi
terautentikasi (field `initiator` di payload tidak pernah dipercaya). Edge
`migpy-udp` hanya memvalidasi bentuk Protobuf lalu meneruskan frame; edge tidak
punya tabel role dan tidak pernah memberi atau menambah hak akses.

| Pelaku | Boleh kick |
|---|---|
| `administrator` | semua role global: `user`, `cs`, `admin`, termasuk sesama `administrator` |
| `admin` | `user` saja |
| `cs` | `user` saja |
| owner/moderator room | `user` saja |
| `user` | vote kick untuk `user` saja (bila fitur kick room diaktifkan) |

Aturan umum:

- target harus berada di room;
- owner/moderator room selalu kebal dari kick siapa pun (jabatan room dikelola
  owner room, bukan hierarki role global);
- role global **ADMINISTRATOR/ADMIN/CS** tidak dapat dikick oleh `user`; hanya
  `administrator` yang boleh mengeluarkan role tersebut;
- pelaku yang dilindungi tidak dapat mengkick dirinya sendiri;
- role global dibaca dari PostgreSQL, sehingga promosi/demosi berlaku walau
  metadata anggota di Redis masih basi; otoritas juga divalidasi ulang pada
  ballot vote yang mencapai ambang (target yang dipromosikan di tengah vote
  tidak jadi dikeluarkan);
- vote membutuhkan minimal 2 suara, dengan ambang yang dapat lebih tinggi
  tergantung jumlah anggota room;
- satu room hanya boleh memiliki satu vote aktif;
- user yang sama tidak boleh memberikan suara dua kali;
- target yang dikick memiliki cooldown sebelum dapat join kembali.

Error yang mungkin diterima:

| Error | Arti |
|---|---|
| `KICK_TARGET_NOT_IN_ROOM` | Target tidak ada di room |
| `KICK_TARGET_IMMUNE` | Target dilindungi: owner/moderator room, atau role global yang tidak boleh dikick oleh role pelaku (lihat tabel otoritas di atas) |
| `KICK_VOTE_IN_PROGRESS` | Sudah ada vote aktif untuk target lain, atau vote yang ambangnya tercapai sedang dieksekusi |
| `KICK_ALREADY_VOTED` | User sudah memberikan suara |
| `INVALID_PAYLOAD` | Format command tidak valid |

### 9.3 Hasil kick

Setelah kick berhasil:

1. target dikeluarkan dari membership room;
2. target menerima removal notice `ROOM_REMOVED`;
3. anggota room menerima event `kicked`;
4. target masuk masa cooldown sebelum dapat join lagi.

Klien target harus:

- menutup sesi room;
- menghapus target dari daftar participant;
- menampilkan opsi untuk join kembali setelah cooldown.

Klien tidak perlu menunggu balasan langsung dari `OP_SLASH_COMMAND`. Hasil
akhir ditentukan oleh event server.

### 9.4 Pengecualian role global

Edge UDP hanya meneruskan paket; keputusan tetap di Gateway Go. Untuk role
global `ADMINISTRATOR`, `ADMIN`, dan `CS` berlaku:

- tidak dapat dikick (langsung maupun vote) dan tidak dapat diban;
- tetap diterima `JOIN` saat room sudah penuh (`ROOM_FULL` tidak berlaku);
- tidak dikenai jeda 6 detik setelah `LEAVE`, sehingga `JOIN` berikutnya
  langsung diterima tanpa `ROOM_JOIN_COOLDOWN`.

Role tersebut tidak otomatis mendapat hak kick/ban; hak itu tetap milik owner,
moderator, administrator, dan admin.

---

## 10. Urutan lengkap

```text
1. Login
   Client -> POST /v1/login
   Server -> { token, refreshToken, expiresIn, username }

2. Buka sesi UDP
   Client -> HELLO
   Server -> CHALLENGE
   Client -> HELLO_PROOF
   Server -> HELLO_OK

3. Autentikasi aplikasi
   Server -> event system auth_ok
   Client -> siap mengirim frame chat

4. Keep alive
   setiap 30 dtk: {"type":"ping"} lewat OP_APP_FRAME
   setiap 30 dtk: OP_HEARTBEAT + OP_PING
   watchdog 10 dtk / timeout 90 dtk -> reconnect

5. Join room
   Client -> {message:"room", data:{to, type:"command",
              content:{cmd:"join_room"}}}
   Server -> event room action "joined" + users/metadata
   timeout 10 dtk

6. Kirim teks
   Client -> {message:"room", data:{to, content, type:"text"}}
   Server -> event room action "message"

7. Kick
   Client -> OP_SLASH_COMMAND {room_id, command:"kick", args:"<username>"}
   Server -> event room "kicked"
   Server -> ROOM_REMOVED ke target

8. Leave room
   Client -> {message:"room", data:{to, type:"command",
              content:{cmd:"leave_room"}}}
```

---

## 11. Tabel opcode

| Opcode | Nama | Digunakan untuk |
|---:|---|---|
| `0x01` | `HELLO` | Handshake |
| `0x02` | `HELLO_PROOF` | Handshake |
| `0x03` | `OP_PING` | Heartbeat transport |
| `0x05` | `OP_JOIN` | Tidak dipakai untuk alur join saat ini |
| `0x06` | `OP_LEAVE` | Tidak dipakai untuk alur leave saat ini |
| `0x07` | `OP_ROOM_MESSAGE` | Tidak dipakai untuk teks room saat ini |
| `0x0C` | `OP_APP_FRAME` | Join, leave, teks, ping aplikasi |
| `0x0E` | `OP_SLASH_COMMAND` | Kick dan slash command lain |
| `0x0F` | `OP_KICK` | Tidak dipakai untuk kick saat ini |
| `0x10` | `OP_HEARTBEAT` | Heartbeat transport |
| `0x81` | `CHALLENGE` | Handshake |
| `0x82` | `HELLO_OK` | Handshake |
| `0x83` | `OP_PONG` | Balasan `OP_PING` |
| `0x8A` | `OP_APP_EVENT` | `auth_ok`, event room, error |

---

## 12. Tambahan
1. **Login bukan lewat UDP.** UDP hanya menerima access token hasil login REST.
2. **`HELLO_OK` bukan akhir autentikasi.** Sesi chat siap setelah `auth_ok`.
3. **Join/leave bukan `OP_JOIN`/`OP_LEAVE`.** Keduanya adalah command JSON di
   dalam `OP_APP_FRAME`.
4. **Teks room bukan `OP_ROOM_MESSAGE`.** Teks dikirim sebagai JSON di dalam
   `OP_APP_FRAME`.
5. **Kick bukan `OP_KICK`.** Kick memakai `OP_SLASH_COMMAND`.
6. **Ada dua heartbeat.** Ping JSON 30 detik dan `OP_HEARTBEAT`/`OP_PING` 30
   detik harus berjalan bersama.
7. **Leave tidak menunggu ACK.** Klien menutup sesi room secara lokal, tetapi
   tetap mengirim `leave_room` agar server membersihkan membership.
8. **Input yang diawali `/` bukan teks.** Semua input seperti itu masuk jalur
   slash command, termasuk kick.

---
