# What Stack Point guarantees, and what it does not

This is the honest version, written before the code that has to meet it. Every
number here was measured on the cluster the demo runs on, and every claim is
checked by a test in `tests/test_guarantee.py`. Where something is not covered,
it says so.

## The primitive virtax gives

A point is one machine at one instant: its memory, its devices and its disks,
frozen together. That is atomic **per machine**, and it is fast.

There is no coordinated capture of several machines. virtax 0.1.19 has no
group, batch or multi-machine operation in the CLI, the Python SDK or the docs,
and nothing that pauses two machines at the same moment. Each `capture` pauses
its own machine briefly and returns; the next one starts after that.

So three machines captured one after another are three different instants.
Measured on this cluster, with a heartbeat each machine writes every ~10 ms and
read back out of a fork of its point:

| How the three were captured | Spread between the three machines' freeze instants |
| --- | --- |
| one after another | 933 ms |
| all three at once, three threads | 949 ms |
| paused first, then captured | 844 ms |

Asking in parallel does not help: the worker freezes machines one at a time at
roughly 400 ms each. **A set of points is not an instant.** Any product that
says "a consistent point of a whole stack" and means a physical instant is
either lying or has a primitive this cluster does not have.

## So: a fence, not a freeze

Stack Point makes the stack *quiescent* and then captures it. Quiescent means
nothing is moving, so three captures at three different times describe one
state of the workload. The order stops mattering; what matters is the barrier.

The fence, in this order:

1. **The app stops admitting work** and waits for what is in flight. It answers
   `503` to anything that arrives while the fence is held, and counts it.
2. **The app closes its connections** to Postgres and Redis. A fork lives on a
   network of its own, where the original addresses are a black hole; a socket
   carried across the capture would hang the first request that touched it. The
   fork's app connects again and resolves `pg` and `redis` by name on its own
   network.
3. **Postgres is checked from outside the app**: no backend is `idle in
   transaction` and no query is running. This check is what caught the first
   real bug in this build, an app that had been writing into one long
   uncommitted transaction for 281 units while its own `/stats` cheerfully
   reported them as present.
4. **The counters are read** from the app, from Postgres and from Redis, and
   must agree. If they do not, the capture is refused.

Then the members are captured in a fixed order, and the fence is released.

The order is **consumer, then derived state, then the source of truth**: the
app, then Redis, then Postgres. While the fence holds, the order does not change
the result. It changes how bad things are if the fence is ever wrong: a fork can
then only be *behind* the source of truth, never ahead of it. A fork that thinks
it wrote a row Postgres does not have is data loss; a fork whose cache is behind
its database is a cache miss.

## The guarantee

**G1 — the point set is the workload's boundary.** For a capture taken with the
fence held, the fork contains exactly the units of work the app had
acknowledged when the fence closed, and nothing else:

    fork.acked == fork.pg_count == fork.redis_count == barrier.acked

No unit is half-applied (no row without its counter, no counter without its
row), none is lost, none is duplicated. Checked by `test_fenced`.

**G2 — the fork is a copy, not a restart.** The fork's app resumes with the
memory it had at the barrier: its in-memory count is the barrier value, not
zero. Checked by `test_memory_carried`.

**G3 — the fork is isolated.** Writing to the fork changes the fork and not the
stack it came from. The fork is on its own network, its members find each other
by name there, and the original's names resolve to the original's machines.
Checked by `test_fork_is_isolated`.

## What is explicitly not covered

- **A single instant.** The machines are frozen up to about a second apart. The
  guarantee is a boundary in the workload, not a moment in time. Anything that
  reads a clock rather than the workload can see the skew.
- **Effects that already left the stack.** A webhook, a mail, a payment, a push
  notification sent before the fence is in the outside world and is not undone
  by a fork. If the fork is run in a way that replays that code path, it will
  send it again. Stack Point does not deduplicate external effects, and the
  fork's network has no way out, which stops new ones but does not undo old
  ones.
- **Writers that do not participate in the fence.** Only the app writes, and it
  is fenced. If something else wrote to Postgres or Redis directly, it would
  cross the barrier and break G1. The fence has no way to stop a writer it does
  not know about.
- **Work in flight at the barrier.** It is drained, not queued: requests that
  arrive while the fence is held are refused with `503` and counted
  (`units_refused`). A client that retries sees them succeed after the fence.
- **Disk state that was never flushed.** A *disk copy* of a running machine
  carries only what the guest had written out; a *point* carries the memory too,
  so a fork from a point is unaffected. This build hit it for real: a package
  installed in the template machine came back as a zero-byte file in the copies,
  because it was still in the page cache. The template is now `sync`ed before it
  is captured, and forks are made from points, not from disk copies.
- **Identity, time and anything cached.** A fork gets new addresses, new
  hostnames and a reset clock. `machine-id` is not regenerated by virtax and the
  app must not rely on it. Anything the app resolved or cached before the
  capture is stale in the fork, which is why the fence closes sockets.
- **Postgres crash consistency.** It is not needed here and not claimed: the
  fence leaves no uncommitted transaction, so the fork's Postgres resumes with a
  clean database rather than recovering from a crash.
- **The fork's own external world.** The fork's network has no route out, so it
  cannot reach the internet, the original stack, or anything else. That is
  deliberate, and it is also a limitation: a stack that needs a third-party API
  to start will not start in a fork.

## The negative control

The same capture with the fence turned off, in the order that loses the most:
Postgres first, Redis next, the app last. Every unit that finished between the
first and last capture is acknowledged in the fork's app and missing from the
fork's database. That is the row a naive multi-machine capture loses, and it is
why this project exists. `test_naive_loses_rows` measures it and fails if the
number is zero.

## Measured on this cluster

The cluster is one GCP VM, `n2-standard-4`, four vCPUs, 15 GiB, nested
virtualisation, one worker, one control node and one ingress node on the same
host. These are the numbers from the run recorded in `results/tests.json`:

| What | Value |
| --- | --- |
| One capture, API call returns | 239 ms |
| One capture, until the point is ready | +235 ms (474 ms end to end) |
| Three captures, spread of the API calls | 14 ms |
| Three captures, spread of the actual freezes | 949 ms |
| Fence: drain and checks | 179 ms |
| Capture of all three members, until ready | 379 ms |
| Fence held, end to end | 558 ms |
| Fork: three machines up and answering | 479 ms |
| Rows lost by the naive capture | see `results/tests.json` |

The point of the table: the freeze cannot be made to look like an instant
(949 ms), and it does not need to be, because the fence closes in 179 ms and the
whole capture takes 379 ms on top of it.
