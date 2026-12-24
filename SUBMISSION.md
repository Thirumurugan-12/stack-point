# Stack Point

### A consistent point of a whole running stack, forked in under a second

virtax takes a point of one machine: memory, devices and disks frozen at one
instant. It has no way to take a point of *several* machines together, and for
anything that is more than one machine, that is the whole problem. A stack whose
app, database and cache are captured one after another is captured at three
different moments. The copy disagrees with itself, and the disagreement is
silent until someone trusts it.

We measured how far apart three machines really are on this cluster: a heartbeat
each machine writes every 10 ms, each machine's clock measured against the host,
three captures back to back, each point forked to read the last beat it carries.
**15.6 ms apart.**

Small, and still not a consistent set. A unit of work here spans two machines:
the commit in Postgres, the counter in Redis, the answer to the client. At the
~57 units a second this demo runs at, a unit lands inside that window in most
captures, nothing in the platform knows where the boundary falls, and a torn fork
is silent. The window is not bounded either: the docs' own fork recipe waits for
each point to be ready before starting the next machine, which leaves a 360–550 ms
window between the first and the last capture. The control test does that, and in
one run it lost 7 to 10 acknowledged rows.

So Stack Point does not try to make the window smaller. It removes it.

### What it looks like

```
$ sp capture --name before-migration
4943 units acknowledged, 4943 rows in Postgres, 4943 in Redis
fence 248 ms, captured in 520 ms, fence held 768 ms

$ sp fork before-migration --name try-the-migration
three machines up and answering in 511 ms at http://34.180.37.205:31296
```

A narrated 2 minute 54 second recording of the whole thing, recorded on the
cluster and not rehearsed: `demo/stack-point-demo-voiced.mp4`. The 41-second
silent clip is `demo/stack-point-demo.mp4`.

### The control that makes it mean something

The same capture with the fence off, done the way the virtax docs say to fork a
machine and in the worst order, produces a fork whose app has acknowledged rows
its own database does not have: 7 to 10 rows in a run, with the three counters
disagreeing. The test prints the number and fails if it is zero. That is the bug this exists to prevent, shown
failing, not asserted.

### Why this is a virtax project and not a wrapper

The fence is possible because a point carries memory. The fork's app resumes with
the count it had, Postgres resumes with its buffers warm, and nothing restarts.
The isolation is possible because a virtax network gives its machines names of
their own: `pg` and `redis` resolve to the fork's members inside the fork and to
the original's outside it. And the honest boundary is set by what the primitive
actually does, which we measured before building anything on top of it.

What it does not do is in `CONSISTENCY.md`: no single instant, nothing that
already left the stack, nothing for writers that skip the fence.

### Built with

virtax 0.1.19 on one GCP VM (single node: control, worker and ingress), the
virtax Python SDK, and about 900 lines of Python for the fence, the capture, the
fork and the demo workload. Four tests run against the real cluster; every number
in this page comes from them.
