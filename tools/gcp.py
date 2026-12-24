#!/usr/bin/env python3
"""Minimal GCE control helper: mint an access token from the vaulted service
account key and add an SSH key to an instance's metadata. No gcloud needed."""
import json, sys, time, urllib.request, urllib.parse

KEY = '/home/sandbox/.vault/google-cloud-service-account-key-compute-admin-service-accou-3a5a8b/password'
PROJECT = 'build-for-gemini'
ZONE = 'asia-south1-a'
INSTANCE = 'virtax-hackathon'


def token():
    import jwt  # pyjwt
    sa = json.load(open(KEY))
    now = int(time.time())
    claims = {
        'iss': sa['client_email'],
        'scope': 'https://www.googleapis.com/auth/cloud-platform',
        'aud': 'https://oauth2.googleapis.com/token',
        'iat': now,
        'exp': now + 3600,
    }
    assertion = jwt.encode(claims, sa['private_key'], algorithm='RS256')
    data = urllib.parse.urlencode({
        'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer',
        'assertion': assertion,
    }).encode()
    req = urllib.request.Request('https://oauth2.googleapis.com/token', data=data)
    with urllib.request.urlopen(req) as r:
        return json.load(r)['access_token']


def api(method, path, body=None, tok=None):
    tok = tok or token()
    url = 'https://compute.googleapis.com/compute/v1/projects/%s' % path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={'Authorization': 'Bearer ' + tok,
                                          'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {'error': e.read().decode()[:2000], 'status': e.code}


def add_ssh_key(pubkey, user='ubuntu'):
    base = '%s/zones/%s/instances/%s' % (PROJECT, ZONE, INSTANCE)
    inst = api('GET', base)
    if 'error' in inst:
        return inst
    md = inst.get('metadata', {})
    items = [i for i in md.get('items', []) if i['key'] != 'ssh-keys']
    items.append({'key': 'ssh-keys', 'value': '%s:%s' % (user, pubkey.strip())})
    md['items'] = items
    md['fingerprint'] = md.get('fingerprint')
    return api('POST', base + '/setMetadata', {'items': items, 'fingerprint': md['fingerprint']})


if __name__ == '__main__':
    cmd = sys.argv[1]
    if cmd == 'token':
        print(token())
    elif cmd == 'ssh-key':
        print(json.dumps(add_ssh_key(open('/workspace/.ssh/gcp.pub').read())))
    elif cmd == 'describe':
        base = '%s/zones/%s/instances/%s' % (PROJECT, ZONE, INSTANCE)
        i = api('GET', base)
        print(json.dumps({k: i.get(k) for k in ('name', 'status', 'machineType', 'networkInterfaces')} if 'error' not in i else i)[:1500])
    else:
        print(json.dumps(api(sys.argv[1], sys.argv[2], json.loads(sys.argv[3]) if len(sys.argv) > 3 else None)))
