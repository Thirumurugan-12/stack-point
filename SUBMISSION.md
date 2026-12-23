# Stack Point

### A consistent point of a whole running stack, forked in under a second

virtax takes a point of one machine: memory, devices and disks frozen at one
instant. It has no way to take a point of *several* machines together, and for
anything that is more than one machine, that is the whole problem. A stack whose
app, database and cache are captured one after another is captured at three
different moments. The copy disagrees with itself, and the disagreement is
silent until someone trusts it.

We measured how far apart three machines really are on this cluster: a heartbeat
each machine writes every 10 ms, read back out of a fork of its point.

| How three machines were captured | Spread between their freeze instants |
| --- | --- |
| one after another | 933 ms |
| all three at once, three threads | 949 ms |
| paused first, then captured | 844 ms |

Parallel calls do not help: the worker freezes machines one at a time, about
400 ms each. There is no instant to be had. So Stack Point stops looking for one.

**Stack Point makes the stack quiescent, captures that, and forks it.** A fence
stops the app admitting work, drains what is in flight, closes its connections,
and checks Postgres from outside the app for open transactions. The three
counters must agree or the capture is refused. Then the members are captured in a
fixed order, the fence is released, and the whole set becomes a fork: one disk
copy and one machine per member, on a network of their own, resuming from memory.

The guarantee is a boundary in the workload instead of a moment in the clock:
every unit of work the app had acknowledged when the fence closed is in the fork
exactly once, no unit is half-applied, and the fork cannot reach the stack it
came from.

### What it looks like

```
$ sp capture --name before-migration
269 units acknowledged, 269 rows in Postgres, 269 in Redis
fence 140 ms, captured in 379 ms, fence held 558 ms

$ sp fork before-migration --name try-the-migration
three machines up and answering in 549 ms at http://34.180.37.205:31417
```

### The control that makes it mean something

The same capture with the fence off, in the worst order, produces a fork whose
app has acknowledged rows its own database does not have. `sp` prints the number
and the test fails if it is zero. That is the bug this exists to prevent, shown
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
