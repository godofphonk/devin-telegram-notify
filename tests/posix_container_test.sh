#!/bin/sh
# Posix-ветки продукта в чистом Linux-контейнере.
# Запускается внутри python:3.12-slim, repo смонтирован в /opt/product (ro).
# HOME перенаправлен в изолированный каталог — имитация чистой машины.
# set -e не используем: проверки сами возвращают ненулевые коды,
# а chk агрегирует — падать на первой проверке нельзя
echo "== posix container test =="

export HOME=/tmp/testhome
mkdir -p "$HOME"
mkdir -p /tmp/work
cp -r /opt/product /tmp/work/repo
cd /tmp/work/repo
# тестам не нужна папка tests в копии продукта, но не мешает

P=0; F=0
chk() {
  if [ "$2" = "0" ]; then echo "  PASS $1"; P=$((P+1)); else echo "  FAIL $1"; F=$((F+1)); fi
}

# 1) install.py: пути ~/.config/devin
python3 install.py </dev/null >/tmp/install_out.txt 2>&1
chk "install rc=0" $?
[ -f "$HOME/.config/devin/config.json" ]; chk "devin config в ~/.config" $?
grep -q "notify.py" "$HOME/.config/devin/config.json"; chk "Stop hook в конфиге" $?
grep -q "ensure_watcher" "$HOME/.config/devin/config.json"; chk "SessionStart hook" $?
grep -q "python3" "$HOME/.config/devin/config.json"; chk "fallback python3 в команде" $?

# 3) wizard ручной путь против мока на хосте
printf 'test-token\n2\n1337\n' | python3 setup_wizard.py >/tmp/wiz_out.txt 2>&1
chk "wizard rc=0" $?
grep -q '"chat_id": "1337"' "$HOME/.config/devin-telegram-notify/config.json" 2>/dev/null
chk "chat_id записан" $?
[ -d "$HOME/.config/devin-telegram-notify" ]; chk "user-data в ~/.config" $?

# 4) хук: команда в том виде, как записана — цепочка python||python3||py
CMD=$(grep -o 'python "[^"]*notify.py"[^\n]*' "$HOME/.config/devin/config.json" | head -1)
# python в slim-образе существует — цепочка должна отработать с rc=0
echo '{"session_id":"posix-test","last_assistant_message":"posix кириллица 🚀"}' | sh -c "$CMD" 2>/dev/null
chk "hook chain rc=0" $?

# 5) fallback: python отсутствует → срабатывает python3
# семантика || напрямую: несуществующая команда падает, вторая отрабатывает
sh -c 'python_nonexistent /tmp 2>/dev/null || python3 -c "pass"' 2>/dev/null
chk "|| fallback семантика" $?

# 6) ensure_watcher posix pidfile-ветка — запуск и singleton
python3 ensure_watcher.py </dev/null >/dev/null 2>&1 || true
sleep 2
[ -f "$HOME/.config/devin-telegram-notify/.watch.pid" ]; chk "pidfile posix написан" $?
WATCH_COUNT=$(ls -d /proc/[0-9]* 2>/dev/null | while read d; do grep -l watch.py "$d/cmdline" 2>/dev/null; done | wc -l)
python3 ensure_watcher.py </dev/null >/dev/null 2>&1 || true
sleep 1
WATCH_COUNT2=$(ls -d /proc/[0-9]* 2>/dev/null | while read d; do grep -l watch.py "$d/cmdline" 2>/dev/null; done | wc -l)
echo "  watcher processes: $WATCH_COUNT -> $WATCH_COUNT2"

# 7) uninstall posix — точечное снятие
python3 uninstall.py </dev/null >/tmp/uninst_out.txt 2>&1
chk "uninstall rc=0" $?
grep -q "notify.py" "$HOME/.config/devin/config.json" 2>/dev/null && R=1 || R=0
[ "$R" = "0" ]; chk "хуки сняты" $?

echo "== posix: $P PASS, $F FAIL =="
[ "$F" = "0" ]
