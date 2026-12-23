# BSH

**BSH** es el motor backend de una plataforma de streaming musical comunitaria, multidispositivo y de catalogo emergente. A diferencia de los servicios tradicionales basados en catalogos precontratados o transcodificacion continua en tiempo de lectura, BSH parte de un estado vacio que crece organicamente a traves de las decisiones de escucha de sus miembros y de las obras subidas directamente por bandas y artistas independientes.

Su arquitectura parte de una premisa simple: **calcular cada transformacion una sola vez en segundo plano, transmitir el minimo absoluto de bytes por la red y delegar la memoria y el dibujo al dispositivo del usuario**.

---

## Capitulo I. Tesis del Sistema

Un sistema comunitario de audio enfrenta tres tensiones habituales: el costo de almacenar y servir archivos pesados, la latencia de preparar medios provenientes de fuentes heterogeneas y la carga computacional de sostener visualizaciones reactivas y recomendaciones sociales.

BSH resuelve estas tensiones separando de forma estricta la **escritura pesada** de la **lectura inmediata**:

- Toda adquisicion, verificacion acustica, codificacion de audio, analisis espectral y agrupamiento comunitario ocurre fuera del hilo HTTP, dentro de procesos *worker* aislados.
- Las rutas de lectura entregan archivos listos para acceso aleatorio por rangos de bytes (`HTTP 206 Partial Content`) o instantaneas precalculadas en base de datos, manteniendo tiempos de respuesta de pocos milisegundos incluso en hardware modesto o capas gratuitas de nube.
- La creacion local tiene prioridad estructural: las subidas independientes (`indie_upload`) no consumen cuota diaria, encabezan las busquedas y conservan su archivo maestro en almacenamiento frio.

![Arquitectura de dos planos de BSH](docs-assets/BSH-DOC1.jpeg)

---

## Capitulo II. Principios que Dieron Origen a los Modulos

Cada paquete del repositorio responde a una decision concreta de ingenieria:

1. **Separacion entre bytes fisicos y pertenencia logica:** Guardar un archivo por usuario multiplica el disco; compartir una sola fila de pista entre todos filtra quien posee archivos privados. De esta tension nacieron dos entidades distintas: `AudioBlob` (direccionado por hash `SHA-256`, dueno de los bytes derivados) y `CatalogEntry` (duena del titulo, la visibilidad, el grupo y el conteo de escuchas).
2. **Una sola version de entrega sin recompresion innecesaria:** Transcodificar audio al vuelo impide adelantar o retroceder con precision en redes moviles y satura la CPU. El sistema inspecciona la fuente real con `ffprobe`: si el flujo entrante ya es `Opus` o un formato con perdida moderada (`MP3` o `AAC` hasta `192 kbps`), solo limpia metadatos y reempaqueta el contenedor sin tocar las muestras; solo cuando recibe fuentes sin perdida o tasas altas codifica una unica copia en `Opus VBR`.
3. **Lo visual viaja como numeros, no como video ni curvas extensas:** Para sincronizar una interfaz generativa con la musica sin usar `Web Audio API` en el cliente (lo que interrumpiria la reproduccion con pantalla bloqueada en moviles), el servidor destila el espectro en cuadernos binarios de 4 bits por cuadro y sintetiza la identidad grafica de cada obra en un entero de 32 bits.
4. **Escasez deliberada en la ingesta externa:** Para proteger credenciales compartidas, ancho de banda y curaduria colectiva, cada cuenta dispone de tres fichas diarias para traer musica externa (`deezer` o `youtube_audio`), reservadas de manera atomica y reembolsadas si la descarga falla. Si la pieza ya existe o esta en proceso, se reutiliza sin costo.
5. **Lecturas sociales sobre instantaneas:** Los algoritmos de afinidad musical no se ejecutan cuando alguien abre la aplicacion. El *worker* calcula comunidades y recomendaciones por lotes en precision `float32` y deposita el resultado en `SystemSnapshot`, convirtiendo las consultas sociales en lecturas directas por clave primaria.

---

## Capitulo III. Anatomia del Repositorio

El proyecto se organiza en capas concentricas sobre Python 3.12, FastAPI, SQLAlchemy 2.0 sincrono y Alembic:

| Capa | Ubicacion | Responsabilidad dentro del sistema |
| :--- | :--- | :--- |
| **Nucleo (`core`)** | `app/core/` | Configuracion tipada (`config.py`), criptografia Argon2id, JWT versionados y HMAC-OTP (`security.py`), catalogo de 64 paletas OLED (`palettes.py`), bitacora JSON con `X-Request-ID` (`logging_obs.py`) y utilidades de saneamiento (`utils.py`). |
| **Persistencia (`db` y `models`)** | `app/db/`, `app/models.py`, `alembic/` | Sesiones SQLAlchemy sobre SQLite WAL o PostgreSQL 16 (`session.py`), doce tablas relacionales (`models.py`) y migraciones versionadas con indices de texto completo `FTS5` y `pg_trgm` (`alembic/versions/`). |
| **Contratos (`schemas`)** | `app/schemas.py` | Modelos Pydantic v2 que fijan la frontera exacta de entrada y salida HTTP. |
| **Servicios de Dominio (`services`)** | `app/services/` | Contencion de archivos (`storage.py`), motor FFmpeg (`media.py`), sintesis visual y movimiento binario (`analysis.py`), proveedores de ingesta (`providers.py`, `deezer_client.py`), tuberia CAS (`pipeline.py`), cuotas (`quota.py`), clustering (`clustering.py`), despacho OTP (`otp_dispatcher.py`) y reglas de acceso (`access.py`). |
| **Ejecucion Asincrona (`worker` y `cli`)** | `app/worker.py`, `app/cli.py` | Reclamacion concurrente de trabajos en `ingest_jobs`, monitoreo de salud de cola, refresco diario de comunidades y herramientas administrativas por consola. |
| **Interfaz HTTP (`api` y `main`)** | `app/api/`, `app/main.py` | Dependencias de autenticacion, limitadores de tasa con recoleccion de basura (`deps.py`), compresion GZip selectiva para JSON y rutas agrupadas por dominio (`routes/`). |
| **Infraestructura (`deploy` y `scripts`)** | `Dockerfile`, `docker-compose.yml`, `apprunner.yaml`, `deploy/nginx/` | Despliegue reproducible sin privilegios root (`UID 10001`), descarga de medios delegada a Nginx mediante `X-Accel-Redirect` y ejecucion local directa. |

---

## Capitulo IV. Adquisicion, Cuotas y Tuberia de Audio

![Flujo de adquisicion, cuota diaria y deduplicacion CAS](docs-assets/BSH-DOC2.jpeg)

Cuando una pista entra al sistema, atraviesa cuatro etapas aisladas:

### 1. Deduplicacion temprana y reserva de ficha
Antes de crear un trabajo externo en `/api/deezer/ingest` o `/api/youtube/ingest`, el backend consulta si el par `(provider, external_id)` ya cuenta con un `CatalogEntry` listo o un `IngestJob` activo. Si existe, vincula o devuelve el recurso sin descontar ficha. Solo ante una pista inedita abre una transaccion que registra el trabajo y bloquea una de las tres fichas diarias del usuario en la zona horaria `America/Mexico_City` (`quota.py`).

### 2. Adquisicion en espacio efimero
El *worker* reclama el trabajo pendiente y crea un directorio exclusivo en `/tmp/bns_jobs/{job_id}/`. Cada proveedor (`providers.py`) aplica su propio semaforo y enfriamiento entre descargas para no saturar servicios externos, ya sea comunicandose con `deezer-downloader`, invocando `yt-dlp` sin listas de reproduccion ni ganchos de ejecucion, o tomando un archivo previamente puesto en cuarentena desde `/api/tracks/upload`. Al terminar —con exito o con error— el directorio temporal se destruye por completo.

### 3. Validacion binaria y regla de duracion
Ningun metadato declarado por el cliente se da por cierto. `storage.py` verifica la firma binaria real del contenedor (incluidos contenedores `WebM/EBML`, `Ogg`, `FLAC`, `WAV`, `MP3` y `M4A`) y ejecuta ClamAV cuando esta habilitado. Acto seguido, `media.py` mide la duracion y tasa de bits reales con `ffprobe`, exigiendo pistas de entre `60` y `600` segundos salvo obras independientes de largo aliento aprobadas por administracion.

### 4. Promocion CAS y archivo frio
Si el `SHA-256` del audio fuente ya existe en `audio_blobs`, el sistema enlaza el nuevo `CatalogEntry` de inmediato. Si es nuevo, genera la unica copia de entrega (`Opus 96k`, `Opus 128k` o copia directa de flujo `MP3`/`M4A +faststart`), archiva el original en `BNS_COLD_STORAGE_ROOT` cuando proviene de `indie_upload` y promueve los artefactos de forma atomica con permisos `0640`.

---

## Capitulo V. Motor de Ilusiones y Primitivas Visuales

![Primitivas numericas del Motor de Ilusiones](docs-assets/BSH-DOC3.jpeg)

Para que telefonos de gama media dibujen una interfaz viva a 30 o 60 cuadros por segundo sin decodificar audio en JavaScript, `analysis.py` produce cuatro artefactos compactos durante la ingesta:

- **Tabla de 64 paletas (`palettes.py`):** Sesenta y cuatro cuartetos `(background, surface, primary, accent)` pensados para pantallas OLED con contraste verificado segun WCAG 2.1. La tabla entera pesa `768 bytes` (`/api/palettes.bin`), por lo que cada usuario, pista o comunidad solo almacena y transmite un indice `palette_id` de 0 a 63.
- **Genoma visual de 32 bits (`visual_genome`):** Un entero sin signo de 4 bytes derivado deterministicamente del hash y del perfil ritmico de la cancion. Empaqueta forma base (2 bits), ejes de simetria (2 bits), textura (2 bits), modo de movimiento (2 bits), paleta (6 bits) y una semilla geometrica de 18 bits. Permite reconstruir la misma esfera y portada procedural en cualquier dispositivo sin transferir imagenes.
- **Flujo binario de movimiento (`.bshm`):** A partir de PCM mono a `11,025 Hz` con ventana de Hann a `20 fps`, el servidor normaliza graves (`20–250 Hz`), medios (`250–2000 Hz`) y agudos (`2000–5500 Hz`) contra su propio percentil 95 para evitar que los graves dominen siempre. Cada cuadro ocupa apenas **4 bits** (golpe en graves, bandera de energia alta y banda dominante), reservando las dos combinaciones fisicamente imposibles de reposo con energia alta (`0100` y `1100`) para marcar inicios de seccion y el climax de la obra. Tres minutos de musica viajan en `1.8 KB` con encabezado `BSHM` e inmutabilidad HTTP de un ano.
- **Portadas WebP direccionadas por contenido:** Cuando la obra incluye arte, se sanea con Pillow, se recorta en proporcion cuadrada y se exporta en `96 px` y `512 px` bajo `/api/covers/{cover_hash}/{size}.webp`.

---

## Capitulo VI. Descubrimiento, Comunidad e Identidad

![Descubrimiento, telemetria de escucha y clustering por snapshots](docs-assets/BSH-DOC4.jpeg)

### Busqueda y pantalla de inicio
`search_home.py` concentra la experiencia cotidiana en dos puntos de entrada:
- `GET /api/search` combina en una sola llamada las obras independientes exclusivas de BSH, el catalogo comunitario listo (consultados mediante `FTS5` en SQLite o indices `GIN pg_trgm` en PostgreSQL con escape estricto de comodines) y, al final, metadatos filtrados por duracion de la API publica de Deezer cacheados brevemente en memoria.
- `GET /api/home` entrega en un unico viaje de red el estado de fichas con su marca `resets_at` (para que el telefono calcule la cuenta regresiva sin *polling*), los exclusivos locales, la tarjeta del cluster acustico del usuario, las tendencias de su nodo y las pistas `next_recommended` para precarga inteligente en almacenamiento local del navegador (`OPFS` / `Cache Storage` usando `audio_sha256` como clave). Soporta validacion condicional `ETag` (`304 Not Modified`).

### Conteo de escuchas y afinidad
Las peticiones `GET /api/tracks/{id}/stream` nunca incrementan contadores, ya que un solo archivo reproducido por rangos genera multiples lecturas parciales. En su lugar, el cliente acumula reproducciones validas (al menos 30 segundos o la mitad de la duracion) y las reporta en lote a `POST /api/plays/batch` con un `event_id` idempotente, actualizando contadores precalculados en `CatalogEntry` y `UserTrackStat`.

Una vez al dia, el *worker* construye una matriz dispersa ponderada (TF-IDF de artistas, distribucion de BPM, grupos compartidos y afinidad cromatica), ejecuta **K-Means++** en `float32` con *silhouette* muestreado por bloques para acotar el uso de RAM, y actualiza las instantaneas que alimentan `/api/phase2/*` y la procedencia agregada de `/api/tracks/{id}/provenance` (donde solo se expone el alias del primer ingestor y el Top 5 de oyentes, sin nombres de archivo originales ni bitacoras individuales).

### Identidad `+52` y Project Lazarus
Toda cuenta requiere correo electronico y numero telefonico mexicano en formato `E.164` (`+52`). La verificacion por codigo de un solo uso (`OTPChallenge`, almacenado como `HMAC-SHA256` con caducidad de 10 minutos, tope de 5 intentos y limites de 1 envio por minuto y 3 cada 24 horas) se despacha a traves de `otp_dispatcher.py`, integrado con el puente HTTP y transporte SMTP de **Project Lazarus (`lazzarus-dispatch`)**. Cada cambio de contrasena incrementa `User.token_version`, revocando al instante cualquier token de acceso o de medios emitido con anterioridad.

---

## Capitulo VII. Operacion y Despliegue

El esquema de base de datos nunca se autogenera durante el arranque del servidor HTTP; toda evolucion pasa explicitamente por `alembic upgrade head`.

### Ejecucion local provisional
En una estacion de trabajo con Python 3.12 y `ffmpeg` (sin requerir Docker ni PostgreSQL), el script local inicializa `.env`, aplica migraciones sobre SQLite WAL + FTS5 y arranca la API con el *worker* embebido:

```bash
./scripts/run_local.sh
```

### Despliegue en AWS (Capa Gratuita)
El repositorio contempla dos topologias listas para produccion:
- **Contenedor unico administrado (`apprunner.yaml` y `scripts/docker_entrypoint.sh`):** Ejecuta migraciones al iniciar (`BNS_AUTO_MIGRATE=true`) y corre API + *worker* liviano en un solo servicio conectado a **Amazon RDS for PostgreSQL 16**.
- **Instancia EC2 con offload de medios (`docker-compose.yml` y `deploy/nginx/bsh.conf`):** Separa `bsh-migrate`, `postgres`, `bsh-api`, `bsh-worker` (con *healthcheck* propio y alerta a `lazzarus-dispatch` si la cola supera 10 minutos sin drenar) y `bsh-nginx`. FastAPI solo valida permisos y devuelve `X-Accel-Redirect`, dejando que Nginx transfiera los rangos de audio, portadas WebP y archivos `.bshm` directamente desde el kernel con `sendfile`.

### Administracion y verificacion
```bash
# Ejecutar la suite completa de pruebas unitarias e integracion (0 skips)
.venv/bin/pytest -v -rs

# Promover una cuenta existente a administrador global
.venv/bin/python -m app.cli promote-admin correo_o_alias

# Forzar el recalculo inmediato de snapshots comunitarios
.venv/bin/python -m app.cli refresh-snapshots

# Consultar estado de salud del worker y drenaje de cola
.venv/bin/python -m app.cli worker-health
```

---

## Documentacion Complementaria

- [Guia de Arquitectura Hibrida Android, Boveda Offline Cifrada e Integracion Frontend-Backend](docs/FRONTEND_ANDROID_INTEGRATION.md)
