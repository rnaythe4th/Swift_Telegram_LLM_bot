#!/bin/sh
# Split an existing phone deployment into independently supervised releases.
set -eu
umask 077
prepare_only=false
if [ "${1:-}" = --prepare-only ]; then
    prepare_only=true
    shift
fi
[ "$#" -eq 0 ]
root=/opt/llmchat
web=/opt/ai-web
scripts=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
[ "$(id -u)" = 0 ]
[ -L "$root/current" ]
[ ! -e "$web" ]
[ ! -e /etc/init.d/ai-web ]
[ ! -e /etc/bots.d/38-ai-web ]
release=$(readlink -f "$root/current")
revision=$(basename "$release")
# Keep data paths and the existing UID so clients and the encrypted mount remain valid.
install -d -m 0750 -o root -g llmchat "$web" "$web/releases" "$web/service" "$web/log"
install -d -m 0750 -o root -g llmchat "$web/releases/$revision"
cp -a "$release/deepseek-web" "$web/releases/$revision/"
cp -aL "$release/.venv" "$web/releases/$revision/.venv"
if [ -d "$release/free-deepseek-api" ]; then
    cp -a "$release/free-deepseek-api" "$web/releases/$revision/"
fi
ln -s "releases/$revision" "$web/current"
# Export only worker configuration, leaving Telegram and database credentials in llmchat.
python3.12 - "$scripts" "$root" "$web" <<'PY'
import sys, pathlib, shlex, os
sys.path.insert(0, sys.argv[1])
from runtime import read_environment, worker_environment
source = pathlib.Path(sys.argv[2]) / '.env'
output = pathlib.Path(sys.argv[3]) / '.env'
values = worker_environment(read_environment(source))
output.write_text(''.join(f'{key}={shlex.quote(value)}\n' for key, value in values.items()))
os.chmod(output, 0o600)
PY
chown llmchat:llmchat "$web/.env"
install -m 0640 -o root -g llmchat "$scripts/runtime.py" "$web/runtime.py"
runuser -u llmchat -- "$web/current/.venv/bin/python" -B -c 'import selenium'
# No live browser profile is copied. Stop the old supervisor only for the handover.
if [ "$prepare_only" = false ]; then
    /etc/init.d/llmchat stop
fi
mv "$root/service/web" "$web/service/web"
# The service has its own release, configuration and supervisor; logs stay on disk.
cat > "$web/service/web/run" <<'RUN'
#!/bin/sh
exec 2>&1
cd /opt/ai-web
exec chpst -P python3.12 -B /opt/ai-web/runtime.py web
RUN
chmod 0750 "$web/service/web/run"
install -m 0640 -o root -g llmchat "$scripts/runtime.py" "$root/runtime.py"
install -m 0755 -o root -g root "$scripts/llmchat.init" /etc/init.d/llmchat
install -m 0755 -o root -g root "$scripts/ai-web.init" /etc/init.d/ai-web
ln -s /etc/init.d/ai-web /etc/bots.d/38-ai-web
# Keep the existing worker identity and Android network permission.
inet_group=$(getent group 3003 | cut -d: -f1)
[ -n "$inet_group" ]
usermod --append --groups "$inet_group" llmchat
if [ "$prepare_only" = true ]; then
    exit 0
fi
cd /opt
/etc/init.d/ai-web start
/etc/init.d/llmchat start
runuser -u llmchat -- sv -w 45 up "$web/service/web"
runuser -u llmchat -- sv -w 45 up "$root/service/bot"
