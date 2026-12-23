# BSH — Backend Plan Maestro v2 (Eficiencia Extrema)

**BSH** (repositorio `banshee`) es un backend de streaming de musica comunitario, multidispositivo y de alta eficiencia construido sobre **Python 3.12, FastAPI, SQLAlchemy 2.0 sincrono, Alembic, SQLite WAL + FTS5 / PostgreSQL 16 + pg_trgm, FFmpeg, yt-dlp, NumPy, Pillow y disco POSIX**.

El codigo fuente mantiene el estandar de *docstrings* completos por modulo, clase y funcion, con **cero comentarios en linea** y sin emojis.

---

## 1. Invariantes de Arquitectura Implementados

1. **Una sola version de audio por cancion (cero transcodificacion al vuelo):**
   - Fuentes sin perdida (`FLAC`, `WAV`, `ALAC`) -> codificadas una sola vez en el worker a **Opus 96 kbps VBR**.
   - Fuentes `Opus` (p. ej. `YouTube` en `WebM`) -> cambio de contenedor a `Ogg` (`-c:a copy`, calidad identica).
   - `AAC` o `MP3` hasta `192 kbps` -> conservacion directa sin recomprimir (`MP3` por copia de flujo; `AAC` a `M4A` con `+faststart`).
   - `MP3` o `AAC` mayores a `192 kbps` -> codificadas una sola vez a **Opus 128 kbps VBR**.
   - Todo stream admite `HTTP 206 Partial Content` (`Range`) o descarga directa desde **Nginx `X-Accel-Redirect`**. El middleware GZip comprime JSON pero **jamas vuelve a comprimir audio, portadas ni binarios**.
2. **Separacion CAS (`audio_blobs` vs `catalog_entries`):**
   - Los bytes fisicos y artefactos derivados viven deduplicados por `SHA-256` en `audio_blobs`; la propiedad, visibilidad (`private`, `group`, `public`) y contadores viven en `catalog_entries`. Nunca se revela si otra persona posee un archivo privado.
   - El master original de `indie_upload` se archiva en almacenamiento frio (`BNS_COLD_STORAGE_ROOT`), y `/api/tracks/{id}/download` queda restringido al artista propietario o administradores.
3. **Motor de Ilusiones (numeros binarios, no curvas JSON pesadas):**
   - **Movimiento 4-bit (`.bshm`, 20 fps):** Encabezado binario `BSHM` (12 bytes) + nibbles empacados (`~1.8 KB` por 3 minutos). Normalizacion independiente al percentil 95 por banda (`20-250 Hz`, `250-2000 Hz`, `2000-5500 Hz`), bit de golpe en graves, bit de energia alta y marcas estructurales en nibbles fisicamente imposibles (`0100` inicio de seccion, `1100` climax).
   - **Genoma visual de 32 bits (`uint32`):** `forma (2b) | simetria (2b) | textura (2b) | movimiento (2b) | palette_id (6b) | semilla (18b)`.
   - **64 Paletas OLED (`768 bytes`):** Definidas en `app/core/palettes.py` siguiendo el sistema visual de Antonio; la API solo viaja `palette_id` (`0..63`) y expone `/api/palettes.bin`.
   - **Portadas WebP inmutables (`96px` y `512px`):** Direccionadas por hash en `/api/covers/{hash}/{96|512}.webp` con `Cache-Control: public, max-age=31536000, immutable`.
4. **Cuota diaria atomica e ingesta aislada:**
   - `indie_upload`: sin cuota diaria y con prioridad en busqueda y `/api/home`.
   - `deezer` y `youtube_audio`: maximo **3 pistas nuevas por usuario al dia** (`America/Mexico_City`), reservadas atomicamente al encolar y **devueltas automaticamente si el job falla**. Si `proveedor + external_id` ya existe o esta en proceso, se reutiliza sin gastar ficha.
   - Cada job trabaja aislado en `/tmp/bns_jobs/{job_id}/` (1 descarga activa por credencial + enfriamiento entre pistas) y limpia temporales siempre.
5. **Identidad `+52`, OTP via `lazzarus-dispatch` y privacidad:**
   - Telefono mexicano `^\+52[2-9]\d{9}$` y correo unicos obligatorios; desafios OTP con `HMAC-SHA256` (TTL 10 min, 5 intentos, limite 1/60s y 3/24h) despachados mediante **Project Lazarus (`lazzarus-dispatch` puente HTTP o SMTP directo `LAZZARUS_SMTP_*`)**.
   - Revocacion inmediata de JWT mediante `token_version` al cambiar contrasena o llamar `/api/auth/logout-all`.
   - Admin inicial exclusivamente por `BNS_BOOTSTRAP_ADMIN_EMAIL` o `python -m app.cli promote-admin <login>`.
   - Invitaciones de grupo con aceptacion explicita (`/api/groups/{id}/invites` -> `/api/groups/invites/{id}/respond`).
   - `/provenance` muestra unicamente alias del primer ingestor y Top 5 agregado (`plays`, `alias`, `palette_id`).

---

## 2. Ejecucion Provisional en Computadora Local (Sin Docker)

Ideal para desarrollo diario y para ejecutar la **Fase 0 (prueba en iPhone real en la misma red Wi-Fi)** usando SQLite WAL + FTS5 y el worker integrado:

```bash
chmod +x scripts/run_local.sh
./scripts/run_local.sh
```

El script crea `.env` si no existe, corre `alembic upgrade head` sobre `./bns-data/bsh.db` y levanta BSH en `http://0.0.0.0:8000`. En modo `development` sin credenciales SMTP activas, los codigos OTP se escriben localmente en `./bns-data/otp_outbox.jsonl`.

Para promover un usuario a administrador manualmente:

```bash
.venv/bin/python -m app.cli promote-admin tu_correo@dominio.com
```

---

## 3. Despliegue en AWS (Modo Gratuito / Free Tier)

El repositorio incluye dos rutas listas para **AWS Free Tier**:

### Opcion A: Contenedor unico con Run (AWS App Runner / ECS Fargate single-task)
Configurado mediante `apprunner.yaml` y `scripts/docker_entrypoint.sh` (`BNS_AUTO_MIGRATE=true`, `BNS_RUN_WORKER_IN_API=true`):
1. Crea una base **Amazon RDS for PostgreSQL 16 Free Tier** (`db.t3.micro` o `db.t4g.micro`, 20 GB).
2. Sube el repo o la imagen Docker a **Amazon ECR** y despliega el servicio definiendo:
   - `BNS_ENVIRONMENT=production`
   - `BNS_AUTO_MIGRATE=true`
   - `BNS_RUN_WORKER_IN_API=true`
   - `BNS_SECRET_KEY=<cadena aleatoria de >=48 caracteres>`
   - `BNS_DATABASE_URL=postgresql+psycopg://USUARIO:CLAVE@ENDPOINT_RDS:5432/bsh`
   - `BNS_BOOTSTRAP_ADMIN_EMAIL=tu_correo@dominio.com`
   - Variables `LAZZARUS_SMTP_*` (o `BNS_LAZZARUS_DISPATCH_URL` + `BNS_LAZZARUS_DISPATCH_API_KEY`).

### Opcion B: Instancia AWS EC2 Free Tier (`t3.micro` / `t4g.small`) con Nginx `X-Accel-Redirect`
1. En la instancia EC2 con Docker Compose, copia `.env.example` a `.env` y define `BNS_SECRET_KEY`, `POSTGRES_PASSWORD`, `BNS_BOOTSTRAP_ADMIN_EMAIL` y `LAZZARUS_SMTP_*`.
2. Levanta todo el stack (migracion Alembic separada + Postgres 16 + API + Worker con healthcheck propio + Nginx sirviendo rangos con `sendfile`):

```bash
docker compose up --build -d
```

---

## 4. Pruebas Automatizadas (0 Skips)

```bash
.venv/bin/pytest -v -rs
```
