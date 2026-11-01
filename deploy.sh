#!/bin/sh
# Package the tracker for the phone and serve it over the local network.
#
#   sh deploy.sh            # package + serve on port 8000
#   sh deploy.sh 9000       # serve on another port
#
# On the phone (Termux):
#   pkg install python tmux
#   mkdir -p ~/huurtracker && cd ~/huurtracker
#   curl -O http://<this-ip>:<port>/huurtracker.tar.gz
#   tar xzf huurtracker.tar.gz --strip-components=1
#   python3 huurtracker.py setup --token-file token.secret
#
# token.secret is included when it exists, config.json is not: the phone
# makes its own config (with its own chat id).

set -e
cd "$(dirname "$0")"

PORT="${1:-8000}"
OUT="${TMPDIR:-/tmp}/huurtracker-deploy"
STAGE="$OUT/huurtracker"

rm -rf "$OUT"
mkdir -p "$STAGE"

cp huurtracker.py run.sh config.example.json termux-boot-start.sh README.md "$STAGE/"
cp -r tests "$STAGE/tests"
if [ -f token.secret ]; then
    cp token.secret "$STAGE/token.secret"
    chmod 600 "$STAGE/token.secret"
    echo "token.secret is included in the package"
else
    echo "no token.secret found - the phone will ask for the token during setup"
fi

tar czf "$OUT/huurtracker.tar.gz" -C "$OUT" huurtracker
echo "package: $OUT/huurtracker.tar.gz ($(du -h "$OUT/huurtracker.tar.gz" | cut -f1))"

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
[ -z "$IP" ] && IP="$(ip -4 addr show scope global | awk '/inet /{print $2}' | cut -d/ -f1 | head -1)"

cat <<EOF

Serving on port $PORT. On the phone, in Termux:

    mkdir -p ~/huurtracker && cd ~/huurtracker
    curl -O http://${IP:-<this-ip>}:${PORT}/huurtracker.tar.gz
    tar xzf huurtracker.tar.gz --strip-components=1
    chmod +x run.sh

Then follow the setup in README.md.
Press ctrl+c here when the phone has the files.

EOF

python3 -m http.server "$PORT" --directory "$OUT"
