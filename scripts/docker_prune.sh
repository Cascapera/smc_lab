#!/usr/bin/env bash
# =============================================================================
# Limpa imagens e containers parados do Docker - só os deste projeto
# =============================================================================
# Execute via cron semanal: 0 3 * * 0 /path/to/docker_prune.sh
#
# O servidor de produção (Contabo) roda outras aplicações além do smclab, então
# nada aqui é global: `docker system prune` apagaria containers parados, redes e
# imagens dos outros projetos, e `docker builder prune` não tem filtro por
# projeto (apagaria o cache de build deles). Tudo é filtrado pelo rótulo
# `com.docker.compose.project`, que o compose põe nos containers e nas imagens
# que ele mesmo builda.
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
LOG_DIR="${PROJECT_DIR}/logs"
LOG_FILE="${LOG_DIR}/docker_prune.log"

mkdir -p "$LOG_DIR"

log() {
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG_FILE"
}

cd "$PROJECT_DIR"

# O nome do projeto sai do container em execução, e não do nome da pasta: o
# compose normaliza o nome e o `.env` pode fixar outro (COMPOSE_PROJECT_NAME).
cid="$(docker compose ps -q web 2>/dev/null | head -n 1 || true)"
if [ -z "$cid" ]; then
  log "Container web não encontrado; sem saber o projeto, nada é apagado."
  exit 0
fi
PROJETO="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$cid")"
if [ -z "$PROJETO" ]; then
  log "Container web sem rótulo de projeto; nada é apagado."
  exit 0
fi
FILTRO="label=com.docker.compose.project=${PROJETO}"

log "Iniciando limpeza Docker do projeto ${PROJETO}..."

docker container prune -f --filter "$FILTRO" 2>&1 | tee -a "$LOG_FILE"

# Sem `-a`, de propósito: com `-a` sairia toda imagem sem container em
# execução, inclusive a base do Playwright (~2 GB), e o deploy seguinte
# baixaria tudo de novo. Sem `-a`, saem só as órfãs (dangling) que os builds
# deste projeto deixam para trás, que é o que enche o disco.
docker image prune -f --filter "$FILTRO" 2>&1 | tee -a "$LOG_FILE"

docker system df 2>&1 | tee -a "$LOG_FILE"
log "Limpeza Docker concluída."
