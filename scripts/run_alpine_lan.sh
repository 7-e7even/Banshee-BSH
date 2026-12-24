#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

LAN_IP="${BNS_LAN_IP:-192.168.1.72}"
PORT="${BNS_PORT:-8000}"
CONTAINER_NAME="bsh-alpine"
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
    mkdir -p "${DATA_DIR}/storage" "${DATA_DIR}/cold-masters" "${DATA_DIR}/quarantine" "${DATA_DIR}/deezer"
    sudo chown -R 10001:10001 "${DATA_DIR}"
}

build_and_start_container() {
    echo "[4/5] Compilando imagen multi-stage Python 3.12 Alpine (${IMAGE_TAG})..."
    "${DOCKER[@]}" build -t "${IMAGE_TAG}" .

    if "${DOCKER[@]}" ps -a --format '{{.Names}}' | grep -qx "${CONTAINER_NAME}"; then
        echo "      Deteniendo contenedor previo ${CONTAINER_NAME}..."
        "${DOCKER[@]}" rm -f "${CONTAINER_NAME}" >/dev/null
    fi

    APK_CORS="http://localhost,https://localhost,capacitor://localhost,http://tauri.localhost,https://tauri.localhost,http://${LAN_IP}:${PORT},http://localhost:5173,http://localhost:8080"

    echo "[5/5] Iniciando ${CONTAINER_NAME} en http://${LAN_IP}:${PORT} ..."
    "${DOCKER[@]}" run -d \
        --name "${CONTAINER_NAME}" \
        --restart unless-stopped \
        -p "0.0.0.0:${PORT}:8000" \
        -v "${DATA_DIR}:/var/lib/banshee" \
        -e BNS_ENVIRONMENT=development \
        -e BNS_AUTO_MIGRATE=true \
        -e BNS_RUN_WORKER_IN_API=true \
        -e BNS_LOG_JSON=false \
        -e BNS_DATABASE_URL="sqlite:////var/lib/banshee/bsh.db" \
        -e BNS_BOOTSTRAP_ADMIN_EMAIL="${BNS_BOOTSTRAP_ADMIN_EMAIL:-yoshimura.hayao@gmail.com}" \
        -e BNS_CORS_ORIGINS="${APK_CORS}" \
        "${IMAGE_TAG}" >/dev/null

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
    echo "------------------------------------------------------------------------"
    echo " Ver logs en vivo             : ./scripts/run_alpine_lan.sh logs"
    echo " Ver codigos OTP locales      : ./scripts/run_alpine_lan.sh otp"
    echo " Detener contenedor           : ./scripts/run_alpine_lan.sh stop"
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
    stop|down)
        resolve_docker_cmd
        "${DOCKER[@]}" rm -f "${CONTAINER_NAME}" 2>/dev/null || true
        echo "Contenedor ${CONTAINER_NAME} detenido."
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
        echo "Uso: $0 {up|stop|logs|otp}"
        exit 1
        ;;
esac
