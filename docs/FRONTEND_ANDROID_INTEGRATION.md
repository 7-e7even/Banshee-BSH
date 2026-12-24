# Guia de Arquitectura Hibrida Android e Integracion Frontend-Backend — BSH

Este documento especifica como construir el cliente movil de **BSH** especializado para **Android** y como conectarlo con cada subsistema del backend (`v2.0+`). El objetivo es alcanzar rendimiento nativo de bajo nivel —reproduccion ininterrumpida con pantalla apagada, salto instantaneo sobre archivos cifrados, animacion fluida a 30/60 fps en gama media y consumo minimo de bateria y datos— conservando la agilidad visual de una interfaz web moderna para las pantallas disenadas por Antonio.

---

## Capitulo I. Arquitectura Hibrida de Tres Planos (PWA + Kotlin Media3 + Lenguaje C)

Una PWA pura ejecutada dentro del navegador sufre tres limitaciones severas en Android: el sistema operativo suspende o recorta procesos del WebView cuando la pantalla lleva minutos bloqueada, el recolector de basura de JavaScript introduce microcortes en animaciones continuas y el almacenamiento del navegador (`OPFS` / `Cache Storage`) no ofrece vinculo criptografico directo con el chip de seguridad del telefono.

Para eliminar esas barreras sin renunciar a `HTML/CSS/TypeScript` en la interfaz, el cliente Android de BSH adopta una **hibridacion de tres planos** empaquetada en un APK ligero (mediante **Capacitor** o **Tauri v2 Mobile** con un puente JNI propio):

| Plano | Tecnologia | Responsabilidad exacta |
| :--- | :--- | :--- |
| **1. Plano de Interfaz (UI)** | WebView del sistema con `background: transparent`, TypeScript + CSS puro (sin frameworks pesados ni librerias 3D) | Dibuja tipografia, tarjetas, buscador, contador de fichas, listas, modales de grupo y controles tactiles. No decodifica audio ni ejecuta bucles de fisica pesados. |
| **2. Plano de Audio del Sistema** | **Kotlin + AndroidX Media3 (`ExoPlayer`)** dentro de un `MediaSessionService` en *Foreground Service* (`mediaPlayback`) | Administra la cola de reproduccion, notificaciones nativas, controles en pantalla bloqueada, Bluetooth AVRCP, foco de audio ante llamadas, streaming `HTTP 206` y transicion continua (*gapless*) entre pistas aunque el WebView pase a reposo. |
| **3. Nucleo Nativo de Alto Rendimiento** | **Lenguaje C (`C17`, Android NDK `arm64-v8a` compilado con Clang `-O3 -flto`)** + OpenGL ES 3.0 (`GLSurfaceView` situado detras del WebView) | Ejecuta en microsegundos el descifrado `AES-256-CTR` con acceso aleatorio $O(1)$ para `ExoPlayer`, decodifica los *nibbles* de 4 bits (`.bshm`), integra la fisica de resortes y alimenta el *fragment shader* de la esfera sincronizado al reloj real de `ExoPlayer`. |

> **Portabilidad del nucleo en C:** El mismo archivo `bsh_core.c` (sin dependencias de plataforma) puede compilarse con `clang --target=wasm32` a un modulo WebAssembly de menos de `16 KB` cuando se requiera abrir BSH en un navegador de escritorio o en la prueba preliminar de iOS.

---

## Capitulo II. Boveda Offline Cifrada e Indetectable (`BSH Vault`)

Todas las descargas locales —tanto las pistas guardadas explicitamente por el usuario en modo *Sin conexion* como las pistas precargadas por la cache *Inteligente*— viajan y residen cifradas de extremo a almacenamiento privado. El usuario puede escucharlas sin red y adelantar a cualquier segundo al instante, pero **ningun explorador de archivos, escaner multimedia ni extraccion externa puede identificar que canciones son ni reproducirlas fuera de la app**.

### 1. Como se ocultan los archivos en el telefono
- **Ruta privada del paquete:** Los bloques se escriben exclusivamente bajo `context.filesDir/vlt/<2_hex>/<opaque_filename>` (por ejemplo, `/data/user/0/mx.lazzarus.bsh/files/vlt/9a/9a4f0c18e2b77103d5a9f20188c31b4e`), con permisos POSIX `0600`, archivo `.nomedia` en la raiz y exclusion de respaldos en la nube (`android:allowBackup="false"` / `dataExtractionRules`).
- **Nombres opacos sin extension:** `opaque_filename` es un `HMAC-SHA256` truncado a 32 caracteres hexadecimales calculado con la llave propia del dispositivo. No contiene `.opus`, `.m4a`, `.mp3`, `.bshm`, ni fragmentos del titulo o del artista.
- **Cero cabeceras magicas (*Headerless Ciphertext*):** El endpoint `/api/tracks/{id}/offline-package` entrega flujo `AES-256-CTR` puro desde el byte `0`. El archivo en disco no empieza con `OggS`, `ID3`, `fLaC`, `ftyp` ni `BSHM`; herramientas como `file`, `strings` o `ffprobe` solo observan entropia uniforme indistinguible de ruido aleatorio.
- **Indice local sellado:** La tabla que asocia `track_id` con su `opaque_filename`, metadatos de pantalla y material criptografico envuelto se guarda en una base SQLite privada cifrada (SQLCipher o blob `AES-256-GCM`) cuya llave reside en el **Android Keystore respaldado por hardware (TEE / StrongBox)**.

### 2. Protocolo Criptografico con el Backend BSH

El backend implementa el modo de boveda offline en `app/services/crypto_vault.py` y `app/api/routes/offline.py`:

1. **Registro unico del dispositivo (`POST /api/offline/devices/register`):**
   - Al iniciar sesion por primera vez en el APK, el cliente registra el telefono (`{"device_name": "Android BSH", "platform": "android"}`).
   - El servidor registra la fila en `user_devices` (maximo 5 dispositivos activos por cuenta) y devuelve **una sola vez** `device_id` junto con `device_wrapping_key_b64` (`DWK`, 32 bytes).
   - El APK genera una llave maestra no exportable `BSH_HARDWARE_KEK` dentro de `AndroidKeyStore` (`KeyProperties.KEY_ALGORITHM_AES`, modo `GCM`, `setIsStrongBoxBacked(true)` cuando exista chip dedicado), cifra la `DWK` con ella, guarda solo el blob sellado en almacenamiento privado y limpia la `DWK` en claro de la memoria.
2. **Emision de licencia por pista (`POST /api/tracks/{track_id}/offline-license`):**
   - El cliente envia `{"device_id": "dev_..."}`.
   - El servidor deriva la llave de contenido `CEK` (32 bytes), el prefijo de vector de inicializacion de audio `audio_iv` (8 bytes) y el de movimiento `motion_iv` (8 bytes), y empaqueta esos **48 bytes** con `AES-256-GCM` bajo la `DWK` del dispositivo usando `aad_context = "{user_id}:{device_id}:{track_id}:{plaintext_sha256}"`.
   - Devuelve `wrapped_key_material_b64`, `aad_context`, `opaque_filename`, `opaque_motion_filename`, `encrypted_audio_url`, `encrypted_motion_url` y `license_expires_at` (30 dias, renovables en lote mediante `POST /api/offline/licenses/renew`).
3. **Descarga cifrada reanudable (`GET /api/tracks/{track_id}/offline-package?t=...&asset=audio|motion`):**
   - Acepta cabeceras `Range: bytes=INICIO-FIN` (`HTTP 206 Partial Content`), permitiendo pausar y continuar descargas en redes moviles inestables escribiendo directamente los bytes cifrados al archivo opaco en `filesDir/vlt/`.
4. **Revocacion:** Si el usuario cierra sesiones (`POST /api/auth/logout-all`), cambia su contrasena o da de baja un telefono robado (`DELETE /api/offline/devices/{device_id}`), el servidor bloquea con `401` o `403` cualquier descarga o renovacion posterior para ese dispositivo.

### 3. Nucleo en Lenguaje C (`bsh_core.c`) para Descifrado $O(1)$ y Lectura `.bshm`

En `AES-256-CTR`, el bloque de 16 bytes en la posicion $q = \lfloor \text{offset} / 16 \rfloor$ utiliza el contador de 128 bits `iv_prefix_8 || uint64_be(q)`, descartando $r = \text{offset} \bmod 16$ bytes iniciales del *keystream*. Esto permite que `ExoPlayer` salte al minuto `02:45` de una pista cifrada leyendo **unicamente** los KiB necesarios desde el descriptor de archivo, sin descifrar el resto de la cancion:

```c
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <openssl/evp.h>

static void bsh_build_ctr_iv(const uint8_t iv_prefix[8], uint64_t block_idx, uint8_t out_iv[16]) {
    memcpy(out_iv, iv_prefix, 8);
    out_iv[8]  = (uint8_t)(block_idx >> 56);
    out_iv[9]  = (uint8_t)(block_idx >> 48);
    out_iv[10] = (uint8_t)(block_idx >> 40);
    out_iv[11] = (uint8_t)(block_idx >> 32);
    out_iv[12] = (uint8_t)(block_idx >> 24);
    out_iv[13] = (uint8_t)(block_idx >> 16);
    out_iv[14] = (uint8_t)(block_idx >> 8);
    out_iv[15] = (uint8_t)(block_idx);
}

int bsh_ctr_decrypt_at_offset(
    const uint8_t cek[32],
    const uint8_t iv_prefix[8],
    uint64_t byte_offset,
    const uint8_t *cipher_in,
    uint8_t *plain_out,
    size_t len
) {
    if (len == 0) return 0;
    uint8_t iv[16];
    uint64_t block_idx = byte_offset / 16ULL;
    size_t skip = (size_t)(byte_offset % 16ULL);
    bsh_build_ctr_iv(iv_prefix, block_idx, iv);

    EVP_CIPHER_CTX *ctx = EVP_CIPHER_CTX_new();
    if (!ctx) return -1;

    int out_len = 0;
    if (EVP_CipherInit_ex(ctx, EVP_aes_256_ctr(), NULL, cek, iv, 0) != 1) {
        EVP_CIPHER_CTX_free(ctx);
        return -2;
    }
    if (skip > 0) {
        uint8_t zero_pad[16] = {0};
        uint8_t discard[16];
        if (EVP_CipherUpdate(ctx, discard, &out_len, zero_pad, (int)skip) != 1) {
            EVP_CIPHER_CTX_free(ctx);
            return -3;
        }
    }
    if (EVP_CipherUpdate(ctx, plain_out, &out_len, cipher_in, (int)len) != 1) {
        EVP_CIPHER_CTX_free(ctx);
        return -4;
    }
    EVP_CIPHER_CTX_free(ctx);
    return out_len;
}

typedef struct {
    uint8_t beat;
    uint8_t high_energy;
    uint8_t band;
    uint8_t marker;
} bsh_motion_frame_t;

int bsh_read_motion_nibble(const uint8_t *bshm_buf, size_t buf_len, uint32_t frame_k, bsh_motion_frame_t *out) {
    if (buf_len < 12) return -1;
    if (memcmp(bshm_buf, "BSHM", 4) != 0) return -2;
    uint32_t total_frames = 0;
    memcpy(&total_frames, bshm_buf + 8, sizeof(uint32_t));
    if (total_frames == 0) return -3;
    if (frame_k >= total_frames) frame_k = total_frames - 1;

    size_t byte_idx = 12 + (frame_k >> 1);
    if (byte_idx >= buf_len) return -4;
    uint8_t packed = bshm_buf[byte_idx];
    uint8_t nib = (frame_k & 1U) ? (packed & 0x0FU) : ((packed >> 4) & 0x0FU);

    if (nib == 0x04U || nib == 0x0CU) {
        out->beat = (nib == 0x0CU) ? 1U : 0U;
        out->high_energy = 1U;
        out->band = 0U;
        out->marker = nib;
        return 0;
    }
    out->marker = 0U;
    out->beat = (nib >> 3) & 0x01U;
    out->high_energy = (nib >> 2) & 0x01U;
    out->band = nib & 0x03U;
    return 0;
}
```

### 4. Integracion con `ExoPlayer` en Kotlin (`DataSource` en Memoria)

El servicio `Media3` en Kotlin desenvuelve los 48 bytes de la licencia en RAM usando la `DWK` custodiada por `AndroidKeyStore`, abre el archivo opaco con `RandomAccessFile(vaultFile, "r")` y en cada llamada `read(buffer, offset, length)` de `ExoPlayer` invoca por JNI a `bsh_ctr_decrypt_at_offset(cek, audioIv, currentPosition, cipherChunk, plainChunk, length)`. **En ningun instante existe un archivo de audio descifrado en el sistema de archivos.**

---

## Capitulo III. Integracion Funcional con los Endpoints del Backend

### 1. Identidad `+52`, Sesiones Revocables y OTP (`Project Lazarus`)
- **Registro (`POST /api/auth/register`):** Envia `username`, `email`, `phone_e164` (`^\+52[2-9]\d{9}$`), `password` (`>= 10` caracteres) y `palette_id` (`0..63`). Devuelve `access_token`, `user_id`, `otp_challenge_id` y `otp_channel`.
- **Verificacion OTP (`POST /api/auth/otp/verify` y `POST /api/auth/otp/request`):** Envia `{"challenge_id": "...", "code": "123456"}`. Respetar en la UI el bloqueo de boton de reenvio durante `60 segundos` y el tope de `3 envios por 24 horas`.
- **Login y revocacion (`POST /api/auth/login`, `POST /api/auth/logout-all`, `PATCH /api/users/me`):** Toda peticion autenticada lleva `Authorization: Bearer <access_token>`. Si cualquier endpoint responde `401` (por expiracion o incremento de `token_version` tras cambio de contrasena), el cliente debe limpiar credenciales en memoria y redirigir a inicio de sesion sin borrar los bloques cifrados de la boveda (que podran revalidarse con `POST /api/offline/licenses/renew` tras volver a autenticarse).

### 2. Arranque Instantaneo y Pantalla de Inicio (`GET /api/home` y `/api/palettes.bin`)
- **Tabla de color:** En la primera instalacion (o compilada dentro del APK), obtener `GET /api/palettes.bin` (`768 bytes` exactos: 64 paletas $\times$ 4 roles `[background, surface, primary, accent]` $\times$ 3 bytes RGB). La paleta del usuario (`user.palette_id`) tine la interfaz global; la paleta de cada pista (`track.palette_id`) tine su tarjeta y su esfera.
- **Carga unica de Inicio:** Llamar `GET /api/home` enviando `If-None-Match: <ultimo_etag>` y `Accept-Encoding: gzip`. Si el servidor responde `304 Not Modified`, renderizar instantaneamente la instantanea guardada en memoria local.
- **Reloj de fichas sin *polling*:** Con `quota.used`, `quota.remaining` y `quota.resets_at` (marca UTC exacta de la medianoche en `America/Mexico_City`), el cliente dibuja los 3 puntos superiores y calcula el cronometro `RECARGA EN HH:MM:SS` localmente con un temporizador de `1 Hz` solo mientras la cabecera es visible. Al llegar a cero, refresca `/api/home` una sola vez.
- **Secciones de Inicio:**
  - `exclusives_indie`: Tarjeta destacada *Exclusivos BSH / Bandas Locales* con insignia `INDIE`, `play_count_display` (`"12.4k"`), portada `cover_512_url` (o arte procedural derivado de `visual_genome` si no tiene portada).
  - `acoustic_cluster`: Tarjeta *Tu Cluster Acustico* con `node_label` (`"Nodo 01"`), `archetype` (`"Sintetico"`), `subtitle`, los 3 puntos `accent_palette_ids`, `summary` y su `cluster_genome` (`uint32`).
  - `node_trending`: Lista *Que se escucha en tu nodo* usando miniaturas `cover_96_url`.
  - `next_recommended`: Lista de precarga automatica para el modo de cache *Inteligente*.

### 3. Buscador Unificado y Filtro de Duracion (`GET /api/search`)
- Invocar `GET /api/search?q=<texto>&min_s=60&max_s=600` (con *debounce* de `280 ms` en el campo de texto).
- Renderizar respetando el orden estricto que entrega el servidor:
  1. `exclusives_indie` (prioridad maxima, reproduccion inmediata).
  2. `catalog_ready` (catalogo comunitario ya disponible en BSH).
  3. `external_deezer`: Mostrar `title`, `artist`, `duration_s`, boton de muestra de 30 s (`preview_url` efimera: reproducir directo sin guardar nunca en cache), enlace externo `deezer_link` (*Abrir en Deezer*) y etiqueta `quota_notice` (`"Requiere 1/3 ficha diaria"`, o `"Disponible sin gastar ficha"` cuando `requires_quota_chip == false`).

### 4. Ingesta Externa, Subida Indie y Seguimiento de Jobs
- **Deezer y YouTube Audio:** `POST /api/deezer/ingest` o `POST /api/youtube/ingest` con `{"url_or_id": "...", "group_id": "...", "visibility": "group"}`.
  - Si devuelve `status: "exists"`, la pista (`track_id`) ya suena de inmediato y `quota_spent` es `false`.
  - Si devuelve `status: "queued"` o `"in_progress"`, consultar `GET /api/jobs/{job.id}` con *backoff* escalonado (`2 s`, `3 s`, `5 s`) mostrando la barra `progress` (`0..100`) y el texto `stage` (`"Descargando audio"`, `"Verificando integridad"`, `"Preparando audio"`, `"Calculando movimiento 4-bit y genoma"`, `"Listo"`). Si el job termina en `"failed"`, refrescar `/api/quota` o `/api/home`: la ficha reservada ya fue reembolsada en el servidor.
- **Portal Indie (`POST /api/tracks/upload`):** `multipart/form-data` con `file`, `cover` opcional, `title`, `artist`, `album`, `visibility`. No gasta fichas diarias. Recordar al artista en la UI que el servidor mide la duracion real con `ffprobe` (`60–600 s`, salvo aprobacion administrativa para obras largas).

### 5. Reproduccion Online, Offline y Telemetria de Escuchas en Lote
1. **Resolucion de fuente antes de reproducir `track_id`:**
   - Primero consultar el indice de la **Boveda Offline Cifrada**: si el archivo opaco para `track_id` (o su `audio_sha256`) ya esta completo en `filesDir/vlt/` y su licencia esta vigente, `ExoPlayer` abre `BshVaultDataSource` localmente (**0 bytes de red, salto instantaneo**).
   - Si no esta en boveda local, llamar `POST /api/tracks/{track_id}/media-token` -> pasar `stream_url` a `ExoPlayer` (que usara `HTTP 206 Range` nativo) y descargar `motion_url` (`~1.8 KB`) a RAM para el shader. Renovar el `media-token` en segundo plano si una sesion en pausa supera 15 minutos antes del siguiente cambio o salto.
2. **Sincronizacion del Motor de Ilusiones (Esfera y Arte Procedural):**
   - Leer la posicion real del reproductor en milisegundos (`pos_ms = exoPlayer.currentPosition`), calcular el cuadro $k = \lfloor (\text{pos\_ms} / 1000) \times 20 \rfloor$, extraer el nibble en C con `bsh_read_motion_nibble` y suavizar la amplitud con un resorte asimetrico (ataque rapido $\alpha_{\text{up}} \approx 0.45$, caida suave $\alpha_{\text{down}} \approx 0.08$).
   - Desempaquetar `visual_genome` (`uint32`):
     - `shape = g & 3`, `symmetry = (g >> 2) & 3`, `texture = (g >> 4) & 3`, `motion = (g >> 6) & 3`, `palette_id = (g >> 8) & 63`, `seed = (g >> 14) & 0x3FFFF`.
   - Pasar unicamente esos escalares como `uniform` al *fragment shader* sobre un solo rectangulo de pantalla completa (textura de grano `64x64` generada una vez).
3. **Reporte diferido de escuchas (`POST /api/plays/batch`):**
   - **Nunca** asumir que `/stream` registra reproducciones.
   - Cuando el oyente acumula `>= 30,000 ms` reales de escucha en una pista (o `>= 50%` de `duration_ms`), generar un `event_id` unico (`UUIDv4`) y encolar `{event_id, track_id, listened_ms, completed_at}` en una tabla SQLite local de eventos pendientes.
   - Enviar lotes de hasta 100 eventos a `POST /api/plays/batch` cada pocos minutos o al recuperar conectividad, borrando de la cola local los confirmados (`accepted` + `duplicates`).

### 6. Grupos con Consentimiento, Procedencia y Comunidad
- **Invitaciones de grupo:** `POST /api/groups/{group_id}/invites` envia invitacion sin forzar el ingreso. La campana o seccion de perfil consulta `GET /api/groups/invites/pending` y permite aceptar o rechazar en `POST /api/groups/invites/{invite_id}/respond` (`{"decision": "accept" | "decline"}`).
- **Procedencia de pista (`GET /api/tracks/{track_id}/provenance`):** Muestra en la hoja de detalle de la cancion quien la trajo primero a BSH (`first_ingestor_alias` + su punto de color `first_ingestor_palette_id`), el total `play_count_display` y el Top 5 agregado de oyentes (`alias`, `palette_id`, `plays`).
- **Afinidad y recomendaciones (`/api/phase2/clusters`, `/affinity/me`, `/recommendations/me`):** Respuestas instantaneas desde snapshots para la vista expandida del nodo acustico.

---

## Capitulo IV. Politicas de Cache, Red y Energia en Android

| Modo | Politica en `filesDir/vlt/` (Boveda Cifrada) | Presupuesto por defecto |
| :--- | :--- | :--- |
| **Ahorro** | No persiste archivos cifrados en disco; reproduce solo por `HTTP 206` en el bufer volatil de `ExoPlayer`. | `0 MB` |
| **Inteligente (por defecto)** | Descarga y guarda cifradas la pista en curso y las **2 siguientes** de la cola (o **1 sola** en red movil / ahorro de datos de Android `ConnectivityManager.isActiveNetworkMetered`), rotando las recientes por politica **LRU**. | `300 MB` (~130 canciones a 96 kbps) |
| **Sin conexion** | Pistas fijadas explicitamente con *Guardar en este telefono*; exentas del desalojo LRU y renovadas en lote con `POST /api/offline/licenses/renew` cada vez que hay conexion. | Definido por el usuario segun espacio libre del dispositivo |

### Reglas estrictas de GPU y bateria
1. **Pausa total en segundo plano:** Al dispararse `Activity.onStop()` o `Lifecycle.Event.ON_STOP` (pantalla bloqueada o app minimizada), pausar por completo el `GLSurfaceView` (`RENDERMODE_WHEN_DIRTY` / detener el bucle de cuadros). El `MediaSessionService` sigue reproduciendo el audio con consumo minimo de CPU y `0%` de GPU.
2. **Presupuesto de cuadros y densidad:** Fijar `30 fps` por defecto en el shader y limitar el *device pixel ratio* del buffer OpenGL a un maximo de `2.0`; habilitar `60 fps` solo si el tiempo medio de cuadro en GPU es inferior a `8 ms` sin caidas.
3. **Accesibilidad:** Si el sistema reporta animaciones reducidas (`Settings.Global.ANIMATOR_DURATION_SCALE == 0` o `prefers-reduced-motion: reduce`), renderizar un unico cuadro estatico del genoma visual al cambiar de cancion.

---

## Capitulo V. Conexion Local desde el APK Android hacia la Laptop (`http://192.168.1.72:8000`)

Durante las pruebas en red local con el contenedor Alpine corriendo en la laptop (`./scripts/run_alpine_lan.sh`):

1. **URL Base de API en el APK:** Configurar el cliente HTTP y `ExoPlayer` hacia `http://192.168.1.72:8000`.
2. **Permiso de trafico HTTP en red privada (`res/xml/network_security_config.xml`):** Android 9+ bloquea trafico HTTP sin TLS por defecto. En lugar de abrir trafico en texto plano hacia todo Internet, declarar explicitamente la IP de desarrollo en `android/app/src/main/res/xml/network_security_config.xml` y referenciarlo en `AndroidManifest.xml` (`android:networkSecurityConfig="@xml/network_security_config"`):

```xml
<?xml version="1.0" encoding="utf-8"?>
<network-security-config>
    <domain-config cleartextTrafficPermitted="true">
        <domain includeSubdomains="false">192.168.1.72</domain>
        <domain includeSubdomains="false">10.0.2.2</domain>
        <domain includeSubdomains="false">localhost</domain>
    </domain-config>
</network-security-config>
```

3. **Lectura de codigos OTP locales:** Mientras `lazzarus-dispatch` opera en modo desarrollo sin salida SMTP activa, consultar los codigos OTP enviados al registrarse desde el celular ejecutando `./scripts/run_alpine_lan.sh otp` en la laptop.
