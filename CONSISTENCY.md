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

How far apart are three machines really? Measured properly (`tools/probe3.py`):
each machine writes a heartbeat every ~10 ms, each machine's clock is measured
against the host first, the three are captured back to back, and each point is
forked to read the last beat it carries.

| | |
| --- | --- |
| clock offset of the three machines against the host | -9.3 ms, -5.7 ms, -20.2 ms |
| freeze instants, on the host's clock | 0 ms, +10.9 ms, +15.6 ms |
| **spread between the first and the last freeze** | **15.6 ms** |

An earlier version of this document claimed 949 ms, and it was wrong. That
measurement compared the machines' own clocks without correcting for their
offsets, and read the last heartbeat after the fork had already resumed and
written a new one. The corrected number is the one above: **15.6 ms**, not a
second.

That is a good number, and it is still not zero, and it is still not a
consistent set:

- It is 15.6 ms of *machine* time, not of workload time. At the ~57 units a
  second this demo runs at, a unit lands inside that window in most captures.
- A unit of work spans two machines: the commit in Postgres, then the counter in
  Redis, then the answer to the client. A 15.6 ms window cuts through the middle
  of that sequence whenever a unit is in flight, and nothing in the platform
  knows where the boundary is.
- The window is not bounded. It was 16 ms for three idle 1 GiB machines on this
  cluster. A machine with more memory to freeze, or a worker under load, takes
  longer, and the docs' own recipe (capture, wait for the point to be ready,
  copy the disks, then the next machine) puts a full capture between members.
  The control test does exactly that and leaves a **360–550 ms** window.

So the fence is not there because 16 ms is a long time. It is there because the
platform cannot tell you where the boundary falls, and because a fork that is
*torn* is silent. The fence turns an approximate boundary into an exact one that
can be checked: the three counters must agree at the barrier, or the capture is
refused.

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

## Pause and capture, the other answer

There is a second way to take a point of a running stack: pause every machine
where it stands, capture the paused machines, then resume. It is what another
entry in this hackathon does, and it was measured here against the fence on the
same stack under the same write stream (`tools/pause_vs_fence.py`):

| | pause and capture | fence and capture |
| --- | --- | --- |
| spread between the three machines | 51.3 ms | not applicable |
| drained before the capture | nothing | 9.47 ms, 0 units in flight |
| checked before the capture | nothing | 0 open transactions, counters agree |
| the capture took | 468 ms | 768 ms |
| the copy holds (acked / Postgres / Redis) | 614,607 / 614,607 / 614,607 | 619,230 / 619,230 / 619,230 |

Both copies agreed with themselves in that run. So this document does not claim
a paused capture is torn. It claims something narrower, and it is the reason the
fence exists:

- A pause is consistent only while it stops the writer first. The app is the only
  writer here, so freezing it stops every write at that instant. With a second
  writer, or with Postgres paused before the app, the same method tears.
- A pause checks nothing. Nothing drains, nothing is read from outside the app,
  and the copy is examined only after it exists. The fence refuses the capture
  unless the drain is empty, Postgres has no open transaction, and the three
  counters agree.
- A pause stops the whole stack, reads included, for the length of the capture.
  The fence keeps Postgres and Redis answering and refuses writes with a counted
  `503`.
- A paused app is frozen mid-request, so a waiting client waits until the resume.
  Under the fence nothing is in flight when the capture happens.

Six runs on this cluster, with the write stream going, came back consistent every time:
copies of 623,820, 626,988, 630,175, 633,355, 636,511 and 636,513 units, pause spreads
of 51.3 ms to 75.0 ms, captures of 469 ms to 532 ms. That is the honest state of it: at
this write rate a paused capture did not tear in six tries, and it still cannot say
beforehand that it will not, which is what the fence does.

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

| What | Value | Where |
| --- | --- | --- |
| Spread of three back-to-back freezes | 15.6 ms | `tools/probe3.py` |
| One capture call, from the cluster host | 6–12 ms | `tools/probe3.py` |
| Fence: drain, close sockets, check Postgres | 140–250 ms | tests |
| Capture of all three members, until ready | 350–520 ms | tests |
| Fence held, end to end | 540–770 ms | tests |
| Fork: three machines up and answering | 480–550 ms | tests |
| Naive capture window, the documented way | 360–550 ms | `test_naive_loses_rows` |
| Rows the naive capture lost, one run | 7–10 | `test_naive_loses_rows` |

The fence is the only part the running stack feels, and it is a few hundred
milliseconds. The capture after it can take as long as it likes without costing
anything, because the stack is not moving.
