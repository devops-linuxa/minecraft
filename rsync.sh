#!/bin/bash

rsync -avz --delete \
    --exclude='cache/' \
    --exclude='logs/' \
    --exclude='crash-reports/' \
    --exclude='*.log' \
    --exclude='servers/*/world/' \
    --exclude='session.lock' \
    --exclude='usercache.json' \
    --exclude='usernamecache.json' \
    --exclude='.sable/' \
    --exclude='.pg-native/' \
    ../minecraft/ \
    debian@srv-0.linuxa.org:/home/debian/minecraft/ \
    ${@}

