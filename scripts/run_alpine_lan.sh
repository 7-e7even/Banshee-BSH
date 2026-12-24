#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [ ! -f ".env" ]; then
    cp .env.example .env
fi

set -a
source ./.env
set +a

LAN_IP="${BNS_LAN_IP:-192.168.1.72}"
PORT="${BNS_PORT:-8000}"
NETWORK_NAME="bsh-lan-net"
CONTAINER_NAME="bsh-alpine"
DEEZER_CONTAINER="bsh-deezer"
IMAGE_TAG="bsh-backend:alpine"
DATA_DIR="${ROOT_DIR}/bns-data"

ACTION="${1:-up}"

resolve_docker_cmd() {
    if docker info >/dev/null 2>&1; then
        DOCKER=(docker)
    else
        DOCKER=(sudo docker)
    fi
}

discover_and_import_local_arl() {
    if [ -n "${DEEZER_COOKIE_ARL:-}" ]; then
        local masked="${DEEZER_COOKIE_ARL:0:6}...${DEEZER_COOKIE_ARL: -6}"
        echo "DEEZER_COOKIE_ARL ya esta presente en .env (${masked}, ${#DEEZER_COOKIE_ARL} chars)."
        return 0
    fi

    echo "Buscando cookie_arl en configuraciones locales de deezer-downloader..."
    local found_file=""
    local candidate_paths=(
        "$HOME/.config/deezer-downloader.ini"
        "$HOME/.config/deezer-downloader/deezer-downloader.ini"
        "$HOME/.config/deezer-downloader/settings.ini"
        "$HOME/deezer-downloader.ini"
        "/etc/deezer-downloader.ini"
        "/etc/deezer-downloader/settings.ini"
    )

    for p in "${candidate_paths[@]}"; do
        if [ -f "$p" ] && grep -qiE "^[[:space:]]*cookie_arl[[:space:]]*=" "$p" 2>/dev/null; then
            found_file="$p"
            break
        fi
    done

    if [ -z "$found_file" ]; then
        found_file="$(grep -rilE "^[[:space:]]*cookie_arl[[:space:]]*=[[:space:]]*[a-f0-9]{64,}" "$HOME" /etc /opt 2>/dev/null | head -n 1 || true)"
    fi

    if [ -z "$found_file" ]; then
        echo "No se encontro un archivo .ini con cookie_arl rellenada automaticamente."
        echo "Si lo tienes en tu navegador (deezer.com -> F12 -> Application -> Cookies -> arl), pegalo en .env:"
        echo "  DEEZER_COOKIE_ARL=tu_valor_de_192_caracteres"
        return 1
    fi

    local extracted_arl
    extracted_arl="$(grep -iE "^[[:space:]]*cookie_arl[[:space:]]*=" "$found_file" | head -n 1 | cut -d'=' -f2- | tr -d '[:space:]"'\''')"
    if [ -z "$extracted_arl" ]; then
        echo "Se encontro $found_file pero cookie_arl esta vacio."
        return 1
    fi

    if grep -q "^DEEZER_COOKIE_ARL=" .env; then
        sed -i "s|^DEEZER_COOKIE_ARL=.*|DEEZER_COOKIE_ARL=${extracted_arl}|" .env
    else
        echo "DEEZER_COOKIE_ARL=${extracted_arl}" >> .env
    fi
    export DEEZER_COOKIE_ARL="${extracted_arl}"
    local masked="${extracted_arl:0:6}...${extracted_arl: -6}"
    echo "ARL recuperada desde ${found_file} y guardada en .env (${masked}, ${#extracted_arl} chars)."
    return 0
}

install_docker_if_missing() {
    if command -v docker >/dev/null 2>&1; then
        echo "[1/5] Docker ya esta instalado: $(docker --version)"
    else
        echo "[1/5] Instalando Docker Engine y Compose v2 desde repositorios oficiales Ubuntu/Mint..."
        if [ -f /etc/apt/sources.list.d/official-package-repositories.list ]; then
            sudo apt-get update \
                -o Dir::Etc::sourcelist="/etc/apt/sources.list.d/official-package-repositories.list" \
                -o Dir::Etc::sourceparts="-" \
                -o APT::Get::List-Cleanup="0" || true
        else
            sudo apt-get update || true
        fi
        sudo apt-get install -y ca-certificates curl docker.io docker-compose-v2
    fi

    sudo systemctl enable --now docker
    if ! id -nG "$USER" | grep -qw docker; then
        echo "      Agregando usuario '$USER' al grupo docker..."
        sudo usermod -aG docker "$USER"
    fi
    resolve_docker_cmd
}

configure_firewall_if_active() {
    if command -v ufw >/dev/null 2>&1; then
        if sudo ufw status | grep -qi "Status: active"; then
            echo "[2/5] UFW activo: abriendo puerto TCP ${PORT} para acceso desde el celular..."
            sudo ufw allow "${PORT}/tcp" >/dev/null
        else
            echo "[2/5] UFW inactivo: no se requieren reglas adicionales de firewall."
        fi
    else
        echo "[2/5] Sin UFW detectado."
    fi
}

prepare_persistent_volume() {
    echo "[3/5] Preparando volumen local persistente en ${DATA_DIR} (UID 10001)..."
    mkdir -p "${DATA_DIR}/storage" "${DATA_DIR}/cold-masters" "${DATA_DIR}/quarantine" "${DATA_DIR}/deezer/songs"
    sudo chown -R 10001:10001 "${DATA_DIR}"
    sudo chmod -R 0777 "${DATA_DIR}/deezer"
}

build_and_start_container() {
    discover_and_import_local_arl || true

    echo "[4/5] Compilando imagen multi-stage Python 3.12 Alpine (${IMAGE_TAG})..."
    "${DOCKER[@]}" build -t "${IMAGE_TAG}" .

    if ! "${DOCKER[@]}" network inspect "${NETWORK_NAME}" >/dev/null 2>&1; then
        "${DOCKER[@]}" network create "${NETWORK_NAME}" >/dev/null
    fi

    for cname in "${CONTAINER_NAME}" "${DEEZER_CONTAINER}"; do
        if "${DOCKER[@]}" ps -a --format '{{.Names}}' | grep -qx "${cname}"; then
            "${DOCKER[@]}" rm -f "${cname}" >/dev/null
        fi
    done

    DEEZER_URL_ENV="http://127.0.0.1:5000"
    if [ -n "${DEEZER_COOKIE_ARL:-}" ]; then
        echo "      Iniciando contenedor companero deezer-downloader con tu ARL..."
        sudo chmod 0777 "${DATA_DIR}/deezer"
        "${DOCKER[@]}" run -d \
            --name "${DEEZER_CONTAINER}" \
            --network "${NETWORK_NAME}" \
            --restart unless-stopped \
            -v "${DATA_DIR}/deezer:/mnt/deezer-downloader" \
            -e DEEZER_COOKIE_ARL="${DEEZER_COOKIE_ARL}" \
            kmille2/deezer-downloader:latest >/dev/null
        DEEZER_URL_ENV="http://${DEEZER_CONTAINER}:5000"
    fi

    APK_CORS="http://localhost,https://localhost,capacitor://localhost,http://tauri.localhost,https://tauri.localhost,http://${LAN_IP}:${PORT},http://localhost:5173,http://localhost:8080"

    echo "[5/5] Iniciando ${CONTAINER_NAME} en http://${LAN_IP}:${PORT} ..."
    "${DOCKER[@]}" run -d \
        --name "${CONTAINER_NAME}" \
        --network "${NETWORK_NAME}" \
        --restart unless-stopped \
        -p "0.0.0.0:${PORT}:8000" \
        -v "${DATA_DIR}:/var/lib/banshee" \
        -e BNS_ENVIRONMENT=development \
        -e BNS_AUTO_MIGRATE=true \
        -e BNS_RUN_WORKER_IN_API=true \
        -e BNS_LOG_JSON=false \
        -e BNS_DATABASE_URL="sqlite:////var/lib/banshee/bsh.db" \
        -e BNS_DEEZER_DOWNLOADER_URL="${DEEZER_URL_ENV}" \
        -e BNS_DEEZER_DOWNLOAD_DIR="/var/lib/banshee/deezer" \
        -e BNS_DEEZER_REMOTE_DIR="/mnt/deezer-downloader" \
        -e BNS_SEED_ON_EMPTY_CATALOG="${BNS_SEED_ON_EMPTY_CATALOG:-true}" \
        -e BNS_SEED_QUERY="${BNS_SEED_QUERY:-Peso Pluma}" \
        -e BNS_SEED_LIMIT="${BNS_SEED_LIMIT:-15}" \
        -e BNS_BOOTSTRAP_ADMIN_EMAIL="${BNS_BOOTSTRAP_ADMIN_EMAIL:-yoshimura.hayao@gmail.com}" \
        -e BNS_CORS_ORIGINS="${APK_CORS}" \
        "${IMAGE_TAG}" \
        uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --proxy-headers >/dev/null

    echo -n "      Esperando healthcheck en http://${LAN_IP}:${PORT}/healthz "
    for _ in $(seq 1 25); do
        if curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then
            echo "OK"
            break
        fi
        echo -n "."
        sleep 1
    done

    echo ""
    echo "========================================================================"
    echo " BSH Alpine Backend corriendo y accesible desde tu red Wi-Fi"
    echo "========================================================================"
    echo " URL Base para tu APK Android : http://${LAN_IP}:${PORT}"
    echo " Prueba desde navegador movil : http://${LAN_IP}:${PORT}/healthz"
    echo " Documentacion Swagger / API  : http://${LAN_IP}:${PORT}/docs"
    if [ -n "${DEEZER_COOKIE_ARL:-}" ]; then
        echo " Ingesta Deezer               : ACTIVA (${DEEZER_CONTAINER} conectado)"
    else
        echo " Ingesta Deezer               : INACTIVA (sin ARL en .env; YouTube + Indie activos)"
    fi
    echo "------------------------------------------------------------------------"
    echo " Recuperar ARL local a .env   : ./scripts/run_alpine_lan.sh import-arl"
    echo " Ver logs en vivo             : ./scripts/run_alpine_lan.sh logs"
    echo " Ver codigos OTP locales      : ./scripts/run_alpine_lan.sh otp"
    echo " Detener contenedores         : ./scripts/run_alpine_lan.sh stop"
    echo "========================================================================"
    curl -fsS "http://${LAN_IP}:${PORT}/healthz" || curl -fsS "http://127.0.0.1:${PORT}/healthz"
    echo ""
}

case "${ACTION}" in
    up|start)
        install_docker_if_missing
        configure_firewall_if_active
        prepare_persistent_volume
        build_and_start_container
        ;;
    import-arl)
        discover_and_import_local_arl
        ;;
    stop|down)
        resolve_docker_cmd
        "${DOCKER[@]}" rm -f "${CONTAINER_NAME}" "${DEEZER_CONTAINER}" 2>/dev/null || true
        echo "Contenedores BSH detenidos."
        ;;
    logs)
        resolve_docker_cmd
        exec "${DOCKER[@]}" logs -f "${CONTAINER_NAME}"
        ;;
    otp)
        sudo touch "${DATA_DIR}/otp_outbox.jsonl"
        sudo chmod 0644 "${DATA_DIR}/otp_outbox.jsonl"
        exec tail -f "${DATA_DIR}/otp_outbox.jsonl"
        ;;
    *)
        echo "Uso: $0 {up|import-arl|stop|logs|otp}"
        exit 1
        ;;
esac
