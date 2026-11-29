#!/usr/bin/env bash
# Run ONLY inside a disposable root container: this harness mocks package/service commands.
set -Eeuo pipefail
[[ "${SHOPBOT_INSTALLER_TEST_CONTAINER:-}" == 1 ]] || { echo 'Disposable container required.' >&2; exit 1; }
test_root=$(mktemp -d)
export PROJECT_DIR="$test_root/shop" INSTALL_TEST_LOG="$test_root/commands.log"
mkdir -p "$test_root/bin" /etc/nginx/sites-available /etc/nginx/sites-enabled
for command in apt-get systemctl nginx certbot; do
    cat >"$test_root/bin/$command" <<'EOF'
#!/bin/bash
printf '%s %s\n' "${0##*/}" "$*" >>"$INSTALL_TEST_LOG"
EOF
done
cat >"$test_root/bin/curl" <<'EOF'
#!/bin/bash
printf 'curl %s\n' "$*" >>"$INSTALL_TEST_LOG"
while (($#)); do
    if [[ "$1" == -o ]]; then printf 'mock-test-key' >"$2"; break; fi
    shift
done
EOF
cat >"$test_root/bin/apt-cache" <<'EOF'
#!/bin/bash
exit 1
EOF
cat >"$test_root/bin/git" <<'EOF'
#!/bin/bash
printf 'git %s\n' "$*" >>"$INSTALL_TEST_LOG"
if [[ "$1" == clone ]]; then mkdir -p "$3/.git"; fi
if [[ "$1" == pull && "${INSTALL_REPLACE_SCRIPT:-}" == 1 ]]; then printf 'exit 99\n' >"$PROJECT_DIR/install.sh"; fi
EOF
cat >"$test_root/bin/docker" <<'EOF'
#!/bin/bash
printf 'docker %s\n' "$*" >>"$INSTALL_TEST_LOG"
if [[ "$*" == 'compose up '* && ! -f "$PROJECT_DIR/.stores-initialized" ]]; then exit 92; fi
if [[ "$*" == 'compose version' && ! -f "$PROJECT_DIR-compose-ready" ]]; then
    touch "$PROJECT_DIR-compose-ready"
    exit 1
fi
if [[ "$*" == *"compose run "* ]]; then
    python - "$@" <<'PYRUN'
import os, pathlib, subprocess, sys
from dotenv import dotenv_values
root=pathlib.Path(os.environ['PROJECT_DIR'])
for location,target in [('/app/data',root/'data'),('/legacy',root),('/backup',root/'backups')]:
    path=pathlib.Path(location)
    if path.is_symlink(): path.unlink()
    elif path.is_dir(): path.rmdir()
    path.symlink_to(target, target_is_directory=True)
args=sys.argv[1:]
command=args[args.index('bot')+1:]
env=os.environ | {k:v for k,v in dotenv_values(root/'.env').items() if v is not None}
if os.environ.get('INSTALL_FAIL_COPY') and '/legacy/users.db' in command:
    from shop_bot.db import backup
    def fail(*args): raise OSError('simulated interrupted import')
    backup.os.replace=fail
    backup.atomic_backup('/legacy/users.db','/app/data/users.db')
sys.exit(subprocess.run(command, env=env).returncode)
PYRUN
fi
EOF
cat >"$test_root/bin/mv" <<'EOF'
#!/bin/bash
if [[ "${INSTALL_FAIL_ENV:-}" == 1 && "${*: -1}" == .env ]]; then exit 71; fi
exec /bin/mv "$@"
EOF
cat >"$test_root/bin/openssl" <<'EOF'
#!/bin/bash
python -c 'import secrets,sys; print(secrets.token_hex(int(sys.argv[1])))' "$3"
EOF
chmod +x "$test_root/bin/"*
export PATH="$test_root/bin:$PATH"
python - <<'PY'
import os,pty,select,time
pid,fd=pty.fork()
if pid==0:
    os.execvp('bash',['bash','/source/install.sh'])
answers=[('Домен магазина','shop.example.com'),('URL панели','https://panel.example.com'),('API токен','fake-test-token'),('Email','test@example.com')]
buffer=''
deadline=time.monotonic()+30
child_status=None
while time.monotonic()<deadline:
    readable,_,_=select.select([fd],[],[],1)
    if readable:
        try: chunk=os.read(fd,8192)
        except OSError: break
        if not chunk:break
        buffer+=chunk.decode(errors='replace')
        if answers and answers[0][0] in buffer:
            _,answer=answers.pop(0)
            os.write(fd,(answer+'\n').encode())
            buffer=''
    exited,status=os.waitpid(pid,os.WNOHANG)
    if exited:
        child_status=status
        assert os.waitstatus_to_exitcode(status)==0,buffer
        break
else:
    os.kill(pid,9)
    raise AssertionError('Installer timed out')
if child_status is None:
    _,child_status=os.waitpid(pid,0)
assert os.waitstatus_to_exitcode(child_status)==0,buffer
assert not answers,answers
os.close(fd)
PY
# Overlapping installers cannot race credentials, backups or service shutdown.
(
    exec 9>/run/vless-shopbot-installer/lock
    flock -n 9
    if bash /source/install.sh >"$test_root/concurrent-install.log" 2>&1; then exit 1; fi
)
cp "$PROJECT_DIR/.env" "$test_root/env-before"
python - <<'PY'
from shop_bot.db.repositories import register_user_if_not_exists
register_user_if_not_exists(12345,'preserved')
PY
bash /source/install.sh >/dev/null
cmp "$PROJECT_DIR/.env" "$test_root/env-before"
python - <<'PY'
from shop_bot.db.repositories import get_user
assert get_user(12345)['username']=='preserved'
PY
if grep -Eq 'compose down|git reset --hard|rm -rf' "$INSTALL_TEST_LOG"; then exit 1; fi
grep -q 'git pull --ff-only' "$INSTALL_TEST_LOG"
grep -q 'compose up -d --wait' "$INSTALL_TEST_LOG"
grep -q 'apt-get install -y docker-compose-plugin docker-buildx-plugin' "$INSTALL_TEST_LOG"
python - <<'PY'
import os,pathlib
log=pathlib.Path(os.environ['INSTALL_TEST_LOG']).read_text()
assert log.index('compose build')<log.index('compose stop')<log.index('initialize_db')<log.index('compose up')
print('Installer fresh-install and repeated-update harness passed')
PY

# Exercise real legacy SQL, partial .env, interrupted import and repeated upgrades.
export PROJECT_DIR="$test_root/legacy-shop"
mkdir -p "$PROJECT_DIR/.git"
printf 'APPLICATION_URL=https://legacy.example.com\nBOT_AUTOSTART=false\n' >"$PROJECT_DIR/.env"
python - <<'PY'
import os,pathlib,sqlite3
root=pathlib.Path(os.environ['PROJECT_DIR'])
with sqlite3.connect(root/'users.db') as conn:
    conn.executescript(pathlib.Path('/source/tests/fixtures/legacy.sql').read_text())
    conn.execute("INSERT INTO users(telegram_id,username,total_spent) VALUES (999,'legacy',200)")
    conn.execute("INSERT INTO vpn_keys(user_id,host_name,xui_client_uuid,key_email,expiry_date) VALUES (999,'old','uuid','old@mail','2030-01-01 00:00:00')")
    conn.execute("INSERT INTO plans(host_name,plan_name,months,price) VALUES ('old','Month',1,200)")
    conn.execute("INSERT INTO bot_settings VALUES ('panel_password','admin')")
    conn.execute("INSERT INTO support_threads VALUES (999,42)")
PY
cp "$INSTALL_TEST_LOG" "$test_root/log-before-native-upgrade"
if bash /source/install.sh >"$test_root/native-upgrade-refused.log" 2>&1; then exit 1; fi
python - <<'PYREFUSE'
import os,pathlib
root=pathlib.Path(os.environ['PROJECT_DIR'])
log=pathlib.Path(os.environ['INSTALL_TEST_LOG']).read_text()
before=(root.parent/'log-before-native-upgrade').read_text()
assert 'compose stop' not in log[len(before):]
assert not (root/'data/users.db').exists()
print('Unreviewed commerce migration refused before downtime')
PYREFUSE
# Exercise the retained archive/rollback migration independently of commerce activation.
printf 'CUSTOMER_RUNTIME=false\n' >>"$PROJECT_DIR/.env"
# Remove a generated key so the failure hook covers an actual atomic environment update.
sed -i '/^SESSION_SECRET=/d' "$PROJECT_DIR/.env"
cp "$PROJECT_DIR/.env" "$test_root/legacy-env-before"
if INSTALL_FAIL_ENV=1 bash /source/install.sh >"$test_root/env-interrupted.log" 2>&1; then exit 1; fi
cmp "$PROJECT_DIR/.env" "$test_root/legacy-env-before"
if INSTALL_FAIL_COPY=1 bash /source/install.sh >"$test_root/interrupted.log" 2>&1; then
    echo 'Interrupted legacy import unexpectedly succeeded' >&2; exit 1
fi
[[ ! -e "$PROJECT_DIR/data/users.db" ]]
bash /source/install.sh >/dev/null
bash /source/install.sh >/dev/null
python - <<'PY'
import os,pathlib,sqlite3
root=pathlib.Path(os.environ['PROJECT_DIR'])
with sqlite3.connect(root/'data/users.db') as conn:
    assert conn.execute('SELECT username,total_spent FROM users').fetchone()==('legacy',200)
    assert conn.execute('SELECT remnawave_user_id,status FROM subscriptions').fetchone()==(None,'needs_relink')
    assert conn.execute('SELECT * FROM support_threads').fetchone()==(999,42)
    assert conn.execute("SELECT 1 FROM bot_settings WHERE key='panel_password'").fetchone() is None
    assert conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0]==6
with sqlite3.connect(root/'users.db') as conn:
    assert conn.execute('SELECT username FROM users').fetchone()[0]=='legacy'
assert len(list((root/'backups').glob('*.db')))>=2
print('Actual legacy schema, atomic interrupted import, partial environment and repeat upgrade passed')
PY
# A lost store password must never be replaced after initialization.
cp "$PROJECT_DIR/.env" "$test_root/stores-env-before"
sed -i '/^REDIS_PASSWORD=/d' "$PROJECT_DIR/.env"
cp "$INSTALL_TEST_LOG" "$test_root/log-before-missing-store"
if bash /source/install.sh >"$test_root/missing-store.log" 2>&1; then exit 1; fi
if grep -q '^REDIS_PASSWORD=' "$PROJECT_DIR/.env"; then exit 1; fi
python - <<'PYSTORE'
import os,pathlib
root=pathlib.Path(os.environ['PROJECT_DIR'])
log=pathlib.Path(os.environ['INSTALL_TEST_LOG']).read_text()
before=(root.parent/'log-before-missing-store').read_text()
assert 'compose stop' not in log[len(before):]
print('Lost initialized-store credential fails without rotation or downtime')
PYSTORE
cp "$test_root/stores-env-before" "$PROJECT_DIR/.env"
# Corrupted required config fails before stopping the running service.
printf 'SESSION_SECRET=short\nAPPLICATION_URL=https://legacy.example.com\nPANEL_PASSWORD=long-test-password\n' >"$PROJECT_DIR/.env"
cp "$INSTALL_TEST_LOG" "$test_root/log-before-invalid"
if bash /source/install.sh >"$test_root/invalid.log" 2>&1; then exit 1; fi
python - <<'PY'
import os,pathlib
log=pathlib.Path(os.environ['INSTALL_TEST_LOG']).read_text()
before=pathlib.Path(os.environ['PROJECT_DIR']).parent/'log-before-invalid'
assert 'compose stop' not in log[len(before.read_text()):]
print('Invalid configuration rejected before downtime')
PY

cp "$test_root/env-before" "$PROJECT_DIR/.env"
sed -i 's/^CUSTOMER_RUNTIME=.*/CUSTOMER_RUNTIME=false/' "$PROJECT_DIR/.env"
cp /source/install.sh "$PROJECT_DIR/install.sh"
cp "$INSTALL_TEST_LOG" "$test_root/log-before-replace"
INSTALL_REPLACE_SCRIPT=1 bash "$PROJECT_DIR/install.sh" >/dev/null
python - <<'PY'
import os,pathlib
root=pathlib.Path(os.environ['PROJECT_DIR'])
assert (root/'install.sh').read_text()=='exit 99\n'
log=pathlib.Path(os.environ['INSTALL_TEST_LOG']).read_text()
before=(root.parent/'log-before-replace').read_text()
assert 'compose up -d --wait' in log[len(before):]
print('Installer completes from stable snapshot after git replaces its source')
PY
