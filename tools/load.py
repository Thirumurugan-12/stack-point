#!/usr/bin/env python3
"""A steady write stream: one unit of work per request, until the time is up."""
import sys
import time
import urllib.request
import json

import os
url = sys.argv[1]
try:
    TOKEN = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '.sp-token')).read().strip()
except OSError:
    TOKEN = ''
seconds = float(sys.argv[2]) if len(sys.argv) > 2 else 10
pause = float(sys.argv[3]) if len(sys.argv) > 3 else 0.01
deadline = time.time() + seconds
sent = 0
errors = 0
start = time.time()
while time.time() < deadline:
    try:
        req = urllib.request.Request(url + '/work', method='POST', data=b'',
                                     headers={'X-SP-Token': TOKEN})
        with urllib.request.urlopen(req, timeout=5) as r:
            r.read()
        sent += 1
    except Exception:
        errors += 1
    time.sleep(pause)
el = time.time() - start
print(json.dumps({'sent': sent, 'errors': errors, 'seconds': round(el, 2),
                  'per_second': round(sent / el, 1)}))
