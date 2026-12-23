"""The bit that talks to virtax: one client, a few helpers, nothing clever."""
import datetime
import os

import virtax


def api_key():
    key = os.environ.get('VIRTAX_API_KEY')
    if key:
        return key.strip()
    path = os.path.expanduser('~/virtax-cluster/.virtax-state/api-key')
    return open(path).read().strip()


class Cluster:
    def __init__(self, api=None):
        self.api = api or os.environ.get('VIRTAX_API') or '10.160.0.4'
        self.c = virtax.Client(self.api, proof=api_key())

    def close(self):
        self.c.close()

    def machine(self, name):
        found = self.c.machine.list(name=name)
        if not found:
            raise LookupError('no machine called %s' % name)
        return found[0]

    def machine_list(self, name):
        found = self.c.machine.list(name=name)
        if not found:
            raise LookupError('no machine called %s' % name)
        return found[0]

    def machines(self, **labels):
        return self.c.machine.list(labels=labels)

    def run(self, machine, cmd, timeout=60, env=None):
        """Run a command inside a machine and collect its output."""
        out = b''
        with self.c.inside.exec(machine, cmd, timeout=datetime.timedelta(seconds=timeout), env=env) as k:
            k.end()
            code = None
            for w in k:
                if isinstance(w, virtax.Output):
                    out += w.bytes
                elif isinstance(w, virtax.Exited):
                    code = w.code
        return out.decode(errors='replace'), code

    def put(self, machine, path, data, mode=0o755):
        self.c.fs.write(machine, path, data, mode=mode)

    def unwrap(self, arrival):
        if isinstance(arrival, virtax.CalledOff):
            raise RuntimeError('the cluster called it off: %s' % arrival.why)
        return getattr(arrival, 'machine', arrival)

    def allocate_port(self, machine, net, port, name):
        target = virtax.Target(machine=machine.id, net=net, port=port)
        return self.c.port.allocate('ports', 'tcp', to=target, name=name)

    def address_of(self, machine, net='eth0'):
        for d in machine.shape.devices:
            if getattr(d, 'name', None) == net:
                return str(getattr(d, 'address', ''))
        return None
