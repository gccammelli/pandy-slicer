#!/bin/sh
# Home Assistant writes /data/options.json as root, readable by root only: hand a copy to the unprivileged user,
# then run the server as that user (it parses untrusted projects through Bambu Studio).
if [ -r /data/options.json ]; then
    install -d -o pandy -m 700 /run/pandy
    install -o pandy -m 600 /data/options.json /run/pandy/options.json
    export PANDY_OPTIONS=/run/pandy/options.json
fi
export HOME=/home/pandy
exec setpriv --reuid=pandy --regid=pandy --init-groups python3 -u /server.py
