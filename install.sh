#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
trap 'printf "Ошибка на строке %s. Проверьте вывод выше; данные сохранены.\n" "$LINENO" >&2' ERR
# git pull may replace this very file. Execute a stable copy throughout the upgrade.
if [[ "${SHOPBOT_INSTALLER_SNAPSHOT:-0}" != 1 && -f "${BASH_SOURCE[0]}" ]]; then
    installer_copy=$(mktemp /tmp/vless-shopbot-install.XXXXXXXX)
    cp -- "${BASH_SOURCE[0]}" "$installer_copy"
    trap 'rm -f -- "$installer_copy"' EXIT
    SHOPBOT_INSTALLER_SNAPSHOT=1 bash "$installer_copy" "$@"
    exit $?
fi

REPO_URL="https://github.com/evansvl/vless-shopbot.git"
if [[ -z "${PROJECT_DIR:-}" ]]; then
    if [[ -d .git && -f pyproject.toml && -d src/shop_bot ]]; then
        PROJECT_DIR="$PWD"
    elif [[ -d "$PWD/vless-shopbot/.git" ]]; then
        PROJECT_DIR="$PWD/vless-shopbot"
    else
        PROJECT_DIR=/opt/vless-shopbot
    fi
fi
[[ "$PROJECT_DIR" = /* && "$PROJECT_DIR" != / ]] || { echo 'PROJECT_DIR должен быть абсолютным путём проекта.' >&2; exit 1; }
# v3.0.0 is a new project on Remnawave: 2.x (3x-ui) is never upgraded or imported. This check only
# reads PROJECT_DIR and runs before anything is installed, pulled, written or stopped.
# Every 3.0.0 install has .stores-initialized; 2.x never wrote it. 2.x keeps its database in
# users.db at the project root (3.0.0 uses data/users.db) and has code 3.0.0 does not have.
# A 2.x database copied into data/ still names its tables in sqlite_master.
# A 3.0.0 install whose only database is a 2.x users.db at the root is refused too: nothing
# imports it (plan 10.15).
legacy_2x_found() {
    if [[ -e "$PROJECT_DIR/.stores-initialized" ]]; then
        [[ -e "$PROJECT_DIR/users.db" && ! -e "$PROJECT_DIR/data/users.db" ]]
        return
    fi
    [[ -e "$PROJECT_DIR/users.db" ]] && return 0
    [[ -e "$PROJECT_DIR/src/shop_bot/data_manager/database.py" ]] && return 0
    [[ -e "$PROJECT_DIR/src/shop_bot/modules/xui_api.py" ]] && return 0
    [[ -f "$PROJECT_DIR/data/users.db" ]] && grep -aqE 'CREATE TABLE (xui_hosts|vpn_keys)\b' "$PROJECT_DIR/data/users.db"
}
if legacy_2x_found; then
    echo 'v3.0.0 — новая версия на Remnawave, обновление с 2.x (3x-ui) не поддерживается. Поставьте 3.0.0 в новую папку с новой базой. 2.x продолжит работать как есть.' >&2
    exit 1
fi
# A fresh install writes its own Nginx site. One without our marker belongs to another install,
# such as 2.x on the same server: stop now, before apt, git clone or .env. Read-only.
NGINX_DIR=${NGINX_DIR:-/etc/nginx}
nginx_conf="$NGINX_DIR/sites-available/vless-shopbot.conf"
nginx_foreign="Конфигурация Nginx $nginx_conf принадлежит другой установке и требует ручной проверки."
if [[ ! -d "$PROJECT_DIR/.git" || -e "$PROJECT_DIR/.proxy-setup-pending" ]] \
    && [[ -f "$nginx_conf" && -r "$nginx_conf" ]] \
    && ! grep -qF '# Managed by VLESS Shop Bot installer' "$nginx_conf"; then
    echo "$nginx_foreign" >&2
    exit 1
fi
if (( EUID != 0 )); then
    echo 'Запустите установщик через sudo; PROJECT_DIR указывает существующий каталог при обновлении.' >&2
    exit 1
fi
command -v apt-get >/dev/null || { echo 'Поддерживаются Ubuntu/Debian.' >&2; exit 1; }
command -v flock >/dev/null || { echo 'Требуется flock из util-linux.' >&2; exit 1; }
install -d -m 700 /run/vless-shopbot-installer
exec 9>/run/vless-shopbot-installer/lock
flock -n 9 || { echo 'Установка/обновление уже выполняется.' >&2; exit 1; }
missing=()
for item in git curl openssl; do command -v "$item" >/dev/null || missing+=("$item"); done
if ((${#missing[@]})); then apt-get update; apt-get install -y "${missing[@]}"; fi
setup_docker_repository() {
    # Docker's signed repository also supplies Compose on Debian releases without a distro package.
    # shellcheck disable=SC1091
    . /etc/os-release
    [[ "$ID" == ubuntu || "$ID" == debian ]] || { echo 'Поддерживаются Ubuntu/Debian.' >&2; exit 1; }
    apt-get update
    apt-get install -y ca-certificates curl
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL "https://download.docker.com/linux/$ID/gpg" -o /etc/apt/keyrings/vless-shopbot-docker.asc
    chmod a+r /etc/apt/keyrings/vless-shopbot-docker.asc
    cat >/etc/apt/sources.list.d/vless-shopbot-docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/$ID
Suites: ${UBUNTU_CODENAME:-$VERSION_CODENAME}
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/vless-shopbot-docker.asc
EOF
    apt-get update
}
if ! command -v docker >/dev/null; then
    setup_docker_repository
    apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
if ! docker compose version >/dev/null 2>&1; then
    apt-get update
    if apt-cache show docker-compose-plugin >/dev/null 2>&1; then
        apt-get install -y docker-compose-plugin
    elif apt-cache show docker-compose-v2 >/dev/null 2>&1; then
        apt-get install -y docker-compose-v2
    else
        setup_docker_repository
        apt-get install -y docker-compose-plugin docker-buildx-plugin
    fi
fi
systemctl enable --now docker

if [[ -d "$PROJECT_DIR/.git" ]]; then
    cd "$PROJECT_DIR"
    [[ -z "$(git status --porcelain --untracked-files=no)" ]] || { echo 'Есть локальные изменения. Сохраните их перед обновлением.' >&2; exit 1; }
    git pull --ff-only
else
    [[ ! -e "$PROJECT_DIR" ]] || { echo 'Каталог существует и не является checkout проекта.' >&2; exit 1; }
    git clone "$REPO_URL" "$PROJECT_DIR"
    cd "$PROJECT_DIR"
    touch .proxy-setup-pending
fi

[[ ! -L .env ]] || { echo '.env не должен быть symlink.' >&2; exit 1; }

if [[ ! -f .env ]]; then
    read -rp 'Домен магазина (без https://): ' shop_domain </dev/tty
    [[ "$shop_domain" =~ ^[a-zA-Z0-9]([a-zA-Z0-9.-]*[a-zA-Z0-9])?$ && "$shop_domain" == *.* ]] || { echo 'Неверный домен.' >&2; exit 1; }
    read -rp 'URL панели Remnawave (https://panel.example.com): ' remna_url </dev/tty
    [[ "$remna_url" =~ ^https://[a-zA-Z0-9.:/-]+$ ]] || { echo 'Неверный URL Remnawave.' >&2; exit 1; }
    read -rsp 'API токен Remnawave: ' remna_token </dev/tty; echo
    [[ "$remna_token" =~ ^[a-zA-Z0-9._~-]+$ ]] || { echo 'Неверный токен.' >&2; exit 1; }
    panel_password=$(openssl rand -hex 20)
    session_secret=$(openssl rand -hex 48)
    env_temp=$(mktemp "$PROJECT_DIR/.env.XXXXXXXX")
    cat >"$env_temp" <<EOF
SESSION_SECRET=$session_secret
PANEL_LOGIN=admin
PANEL_PASSWORD=$panel_password
APPLICATION_URL=https://$shop_domain
WEB_PORT=3002
COOKIE_SECURE=true
BOT_AUTOSTART=true
CUSTOMER_RUNTIME=true
REMNAWAVE_BASE_URL=$remna_url
REMNAWAVE_API_TOKEN=$remna_token
EOF
    mv -- "$env_temp" .env
    echo 'Первый вход: admin. Случайный пароль хранится в .env (PANEL_PASSWORD).'
fi

web_port_count=$(grep -c '^WEB_PORT=' .env || true)
if (( web_port_count > 1 )); then echo 'Дублирован параметр WEB_PORT в .env.' >&2; exit 1; fi
if (( web_port_count == 0 )); then
    env_temp=$(mktemp "$PROJECT_DIR/.env.XXXXXXXX")
    cat .env >"$env_temp"
    printf '\nWEB_PORT=3002\n' >>"$env_temp"
    chmod 600 "$env_temp"
    mv -- "$env_temp" .env
fi
web_port=$(sed -n 's/^WEB_PORT=//p' .env)
if [[ "$web_port" == 1488 ]]; then
    env_temp=$(mktemp "$PROJECT_DIR/.env.XXXXXXXX")
    sed 's/^WEB_PORT=1488$/WEB_PORT=3002/' .env >"$env_temp"
    chmod 600 "$env_temp"
    mv -- "$env_temp" .env
    web_port=3002
fi
if ! [[ "$web_port" =~ ^[0-9]{1,5}$ ]] || (( 10#$web_port < 1 || 10#$web_port > 65535 )); then
    echo 'WEB_PORT должен быть числом от 1 до 65535.' >&2
    exit 1
fi

if [[ -f .proxy-setup-pending ]]; then
    shop_domain=$(sed -n 's|^APPLICATION_URL=https://||p' .env)
    [[ "$shop_domain" =~ ^[a-zA-Z0-9]([a-zA-Z0-9.-]*[a-zA-Z0-9])?$ && "$shop_domain" == *.* ]] || { echo 'Проверьте APPLICATION_URL в .env.' >&2; exit 1; }
        apt-get update
        apt-get install -y nginx certbot python3-certbot-nginx
        read -rp "Email для Let's Encrypt: " cert_email </dev/tty
        [[ "$cert_email" =~ ^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+$ ]] || { echo 'Неверный email.' >&2; exit 1; }
        if [[ ! -e "$nginx_conf" ]]; then
        cat >"$nginx_conf" <<EOF
# Managed by VLESS Shop Bot installer
server {
    listen 80;
    server_name $shop_domain;
    location / {
        proxy_pass http://127.0.0.1:$web_port;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
}
EOF
        else
            grep -q '# Managed by VLESS Shop Bot installer' "$nginx_conf" || { echo "$nginx_foreign" >&2; exit 1; }
        fi
        if [[ ! -e "$NGINX_DIR/sites-enabled/vless-shopbot.conf" ]]; then
            ln -s "$nginx_conf" "$NGINX_DIR/sites-enabled/vless-shopbot.conf"
        fi
        nginx -t
        systemctl enable --now nginx
        systemctl reload nginx
        certbot --nginx -d "$shop_domain" --email "$cert_email" --agree-tos --non-interactive --redirect
        rm -f -- .proxy-setup-pending
fi
chmod 600 .env
# An actual legacy installation may have no environment file, or only old keys.
# Never source user-controlled environment files as shell scripts.
if ! grep -q '^SESSION_SECRET=' .env || ! grep -q '^PANEL_PASSWORD=' .env; then
    env_temp=$(mktemp "$PROJECT_DIR/.env.XXXXXXXX")
    cp -- .env "$env_temp"
    if ! grep -q '^SESSION_SECRET=' .env; then printf '\nSESSION_SECRET=%s\n' "$(openssl rand -hex 48)" >>"$env_temp"; fi
    if ! grep -q '^PANEL_PASSWORD=' .env; then printf '\nPANEL_PASSWORD=%s\n' "$(openssl rand -hex 20)" >>"$env_temp"; fi
    chmod 600 "$env_temp"
    mv -- "$env_temp" .env
fi
# Add store credentials once. Never silently rotate a password for initialized stores.
for store_key in POSTGRES_ADMIN_PASSWORD POSTGRES_PASSWORD REDIS_PASSWORD; do
    store_count=$(grep -c "^$store_key=" .env || true)
    if (( store_count > 1 )); then echo "Дублирован параметр $store_key в .env." >&2; exit 1; fi
    store_value=$(sed -n "s/^$store_key=//p" .env)
    if [[ -n "$store_value" && ${#store_value} -lt 32 ]]; then echo "Слишком короткий $store_key в .env." >&2; exit 1; fi
    if [[ -z "$store_value" ]]; then
        [[ ! -e .stores-initialized ]] || { echo "Восстановите $store_key из резервной копии .env; пароль хранилища не изменён." >&2; exit 1; }
        env_temp=$(mktemp "$PROJECT_DIR/.env.XXXXXXXX")
        sed "/^$store_key=/d" .env >"$env_temp"
        printf '\n%s=%s\n' "$store_key" "$(openssl rand -hex 32)" >>"$env_temp"
        chmod 600 "$env_temp"
        mv -- "$env_temp" .env
    fi
done
[[ ! -L data && ! -L backups ]] || { echo 'data/backups не должны быть symlink.' >&2; exit 1; }
mkdir -p data backups
chmod 700 data backups
env_backup_temp=$(mktemp "$PROJECT_DIR/backups/.environment.XXXXXXXX")
cp -- .env "$env_backup_temp"
chmod 600 "$env_backup_temp"
mv -- "$env_backup_temp" "backups/environment-$(date -u +%Y%m%dT%H%M%S%NZ)-$(openssl rand -hex 4).env"
# Build before stopping the running service; build errors leave the old service online.
docker compose config --quiet
docker compose build
docker compose run --rm --no-deps bot python -c "from shop_bot.core.config import get_settings; s=get_settings(); s.validate_startup(); from shop_bot.port.stores import StoreSettings; StoreSettings(); assert str(s.database_path)=='/app/data/users.db', 'Installer requires DATABASE_PATH=/app/data/users.db'"
docker compose run --rm --no-deps bot python -m shop_bot.port.preflight
# A logical PostgreSQL backup stays consistent while the running app is online.
if [[ -n "$(docker compose ps --status running -q postgres)" ]]; then
    pg_backup=$(mktemp "$PROJECT_DIR/backups/.postgres.XXXXXXXX")
    docker compose exec -T postgres sh -c 'pg_dump -Fc -U "$SHOPBOT_DB_USER" "$SHOPBOT_DB_NAME"' >"$pg_backup"
    docker compose exec -T postgres pg_restore --list <"$pg_backup" >/dev/null
    mv -- "$pg_backup" "backups/postgres-$(date -u +%Y%m%dT%H%M%S%NZ)-$(openssl rand -hex 4).dump"
fi
docker compose stop
# Preserve the old root-level database using SQLite backup, never a live-file cp.
# Dead since plan 10.15 (no import from 2.x): a folder with a root users.db and no
# .stores-initialized is refused at the start, and with the marker this copy is skipped.
# Kept until the owner decides to remove it.
if [[ -f users.db && ! -f data/users.db && ! -e .stores-initialized ]]; then
    docker compose run --rm --no-deps --user 0 -v "$PROJECT_DIR:/legacy:ro" bot python -m shop_bot.db.backup /legacy/users.db /app/data/users.db
fi
chown -R 10001:10001 data
if [[ -f data/users.db ]]; then
    backup_file="backups/users-$(date -u +%Y%m%dT%H%M%S%NZ)-$(openssl rand -hex 4).db"
    # cap_drop: ALL also removes root's DAC override; read app-owned data as the app UID.
    chown 10001:10001 backups
    docker compose run --rm --no-deps -v "$PROJECT_DIR/backups:/backup" bot python -m shop_bot.db.backup /app/data/users.db "/backup/${backup_file##*/}"
    chown 0:0 backups
fi
docker compose run --rm --no-deps bot python -c 'from shop_bot.core.config import get_settings; from shop_bot.core.instance import single_instance; from shop_bot.db.migrations import initialize_db; from shop_bot.services.settings import initialize_credentials; s=get_settings(); s.validate_startup(); lock=single_instance(s.database_path); lock.__enter__(); initialize_db(); initialize_credentials()'
# Protect issued credentials BEFORE stores can initialize, even if startup is interrupted.
touch .stores-initialized
docker compose up -d --wait --wait-timeout 120
if [[ -f "$nginx_conf" ]] && grep -q '# Managed by VLESS Shop Bot installer' "$nginx_conf"; then
    proxy_count=$(grep -Ec '^[[:space:]]*proxy_pass http://127\.0\.0\.1:[0-9]+;' "$nginx_conf" || true)
    if (( proxy_count == 1 )) && ! grep -Eq "^[[:space:]]*proxy_pass http://127\\.0\\.0\\.1:${web_port};" "$nginx_conf"; then
        proxy_backup="backups/nginx-$(date -u +%Y%m%dT%H%M%S%NZ)-$(openssl rand -hex 4).conf"
        cp -- "$nginx_conf" "$proxy_backup"
        chmod 600 "$proxy_backup"
        sed -E -i "s|proxy_pass http://127\\.0\\.0\\.1:[0-9]+;|proxy_pass http://127.0.0.1:${web_port};|" "$nginx_conf"
        if ! nginx -t; then
            cp -- "$proxy_backup" "$nginx_conf"
            nginx -t
            exit 1
        fi
        systemctl reload nginx
    fi
fi
echo 'VLESS Shop Bot запущен. Войдите в /login и проверьте Telegram, тарифы и платежные настройки. Старые ключи требуют ручной привязки.'
