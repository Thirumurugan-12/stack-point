#!/bin/sh
# Copy the repo to the cluster host, where long runs can outlive a single call.
set -e
cd /workspace/stack-point
tar czf - --exclude='.git' --exclude='demo/*.mp4' --exclude='__pycache__' . | ssh virtax 'mkdir -p ~/stack-point && tar xzf - -C ~/stack-point'
echo synced
