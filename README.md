# Stack Point

**One command takes a consistent point of a whole running stack and forks it into
an isolated copy in seconds.** Three machines, one app, Postgres and Redis on
three separate virtax VMs, captured as one, forked as one.

```console
$ sp capture --name before-migration
4943 units acknowledged, 4943 rows in Postgres, 4943 counted in Redis
fence 248 ms, captured in 520 ms, fence held 768 ms

$ sp fork before-migration --name try-the-migration
fork try-the-migration is up at http://34.180.37.205:31296 in 511 ms
```

The fork is a real copy: the app resumes with the memory it had, Postgres and
Redis resume mid-flight, and the three of them find each other on a network of
their own. Nothing restarts, nothing replays, and the stack it came from does not
notice.

What that costs is small and it is visible. While the fence is closed the app
refuses writes: a request that arrives in those few hundred milliseconds gets a
`503` and is counted, not queued. Across the runs recorded in this repo 465
writes were refused that way, the fence held the stack for 0.56 s to 1.04 s
(3.18 s in one that waited for each point before starting the next), and reads
keep working throughout. The live counter is on the dashboard.

## The problem it solves

virtax can take a point of **one** machine: memory, devices and disks frozen at
the same instant. It cannot take a point of several machines together, and the
difference matters more than it sounds.

Measured on the cluster this runs on (`tools/probe3.py`): each machine writes a
heartbeat every ~10 ms, each machine's clock is measured against the host, the
three are captured back to back, and each point is forked to read the last beat
it carries. The three machines froze **15.6 ms apart**.

That is small, and it is still not a consistent set. It is 15.6 ms of machine
time, not of workload time: at the ~57 units a second this demo runs at, a unit
lands inside the window in most captures, and a unit spans two machines (the
commit in Postgres, then the counter in Redis, then the answer to the client).
Nothing in the platform knows where the boundary falls, and a fork that is torn
is silent about it. The window is not bounded either: the docs' own fork recipe
waits for each point to be ready before starting the next machine, which puts a
**360–550 ms** window between the first and last capture. The control test does that
and loses **7–10 rows** in a single run.

## How it works

Stack Point does not try to freeze the stack into one instant. It makes the stack
**quiescent** and captures that:

1. **Fence.** The app stops admitting work, drains what is in flight, and closes
   its connections. Postgres is checked from outside the app for open
   transactions. The three counters must agree, or the capture is refused.
2. **Capture.** Each member is captured in a fixed order: the app, then Redis,
   then Postgres. With the fence holding, the order does not change the result;
   it bounds the damage if the fence is ever wrong, so a fork can only be behind
   its source of truth, never ahead of it.
3. **Release.** The app takes work again. The whole thing holds the stack for
   well under a second.
4. **Fork.** Each point becomes a disk copy and a machine on a new network, with
   the members' names (pg, redis, app) resolving inside it. The fork's app
   reconnects to the fork's Postgres and Redis, not to yours.

What that buys is a guarantee in the workload instead of in the clock: every
unit of work the app had acknowledged when the fence closed is in the fork
exactly once, no unit is half-applied, and the fork is isolated. What it does
not buy is in `CONSISTENCY.md`, which is worth reading before believing any of
this: no single instant, no undoing of effects that already left the stack, and
nothing for writers that do not take part in the fence.

## Why a fence, and not a pause

The other way to take a point of a running stack is to pause every machine where
it stands, capture the paused machines, then resume. It is a real answer, and
another entry in this hackathon takes it, so it was measured here rather than
argued about: `tools/pause_vs_fence.py` runs both on the same stack, under the
same write stream, forks each result, and asks the copy what it holds.

|  | pause and capture | fence and capture |
|---|---|---|
| what it does | pause app, Redis, Postgres in turn, capture each where it stands, resume | close the fence, drain, check Postgres from outside, capture, release |
| spread between the three machines | 51.3 ms | not applicable |
| drained before the capture | nothing is drained | 9.47 ms, 0 units in flight |
| checked before the capture | nothing | 0 open transactions, and the three counters agree |
| the capture took | 468 ms | 768 ms |
| the copy holds | 614,607 / 614,607 / 614,607 | 619,230 / 619,230 / 619,230 |
| the copy agrees with itself | yes | yes |

So pausing can produce a consistent copy, and in that run it did. The honest
difference is not "a pause is always torn". It is four things:

- **A pause is consistent only if it stops the writer first.** The app is the
  only thing that writes, so freezing it stops every write at that instant, and
  Postgres and Redis are left holding what the app already did. Freeze Postgres
  first, or have a writer that is not paused, and the same method tears. The
  fence does not depend on that: it drains, then checks.
- **A pause cannot check anything.** The fence waits for in-flight work to
  finish, reads Postgres from outside the app for open transactions, and refuses
  the capture unless the three counters agree. A pause captures first and finds
  out afterwards, from a fork.
- **A pause stops the stack answering, reads included,** for as long as the
  capture takes. The fence keeps Postgres and Redis up and answers refused writes
  with a counted `503`.
- **A paused app is frozen mid-request.** A client that was waiting keeps waiting
  until the stack resumes. Under the fence nothing is in flight when the capture
  happens, so no client is left holding a request across it.

`tools/pause_repeat.py` runs the paused capture again and again and asks each
copy what it holds. Six runs of it on this cluster, with the write stream going,
came back consistent every time: copies of 623,820, 626,988, 630,175, 633,355,
636,511 and 636,513 units, pause spreads of 51.3 ms to 75.0 ms, captures of
469 ms to 532 ms. So the difference above is not about how often a pause tears at
this write rate. It is about what each method can promise before it captures,
and what it costs the stack while it does.

## Try it

The cluster is a single virtax node on one GCP VM. `vx` and the Python SDK talk
to it over its control API; `sp` is this repo's CLI.

```console
$ pip install virtax
$ export VIRTAX_API=10.160.0.4            # the cluster's control API
$ export VIRTAX_API_KEY=$(cat ~/virtax-cluster/.virtax-state/api-key)

$ ./sp up                                  # build the stack (first time: a few minutes)
$ ./sp status                              # what it is doing, and the live counters
$ ./sp capture --name before-migration     # fence, capture, release
$ ./sp list                                # every snapshot, with its numbers
$ ./sp fork before-migration --name try    # fork it, print the URL
$ curl http://34.180.37.205:31417/stats    # the fork's own counters
$ ./sp rm try                              # and remove it
```

To see the problem this fixes, from a clean clone:

```console
$ ./reproduce.sh
```

It builds the stack if it is not there, runs a write stream, takes the capture
the virtax docs describe (no fence, Postgres first, waiting for each point),
forks it, and prints how many writes the app had acknowledged that the copy does
not have.

`./sp up` builds everything from one template machine: Postgres, Redis and the
demo app installed once, captured into a template point, then the three members
made from copies of that disk. It takes a couple of minutes the first time and
seconds after that.

## The demo workload

`workload/app.py` is deliberately boring. One unit of work is: insert a row into
Postgres and commit, increment a counter in Redis, then answer `200`. So at rest
`acked == rows == counter`, and that equality is the invariant a capture has to
preserve. `POST /work` does one unit, `GET /stats` reports the three numbers,
`POST /fence` and `POST /unfence` are the hooks Stack Point uses.

## The tests

```console
$ python3 tests/test_guarantee.py
```

Four tests, all against the real cluster, nothing mocked:

- `fenced` — a fenced capture forks into a stack that agrees with itself and with
  the barrier.
- `naive` — the control: capture without the fence, source of truth first, and
  count the rows the fork loses.
- `isolation` — writing to the fork does not touch the original, and the fork's
  numbers move by exactly the writes made.
- `memory` — the fork's app carries the barrier's count in memory, so it is a
  copy and not a restart.

## The dashboard

There is a dashboard, and it reads the same code the CLI does: one
implementation of the fence, the capture and the fork, two front ends.

```console
$ ./sp serve --port 30100
Stack Point dashboard on http://127.0.0.1:30100 (mutations: loopback, or internal + token)
```

The dashboard's port is on the public internet, so the page is read-only there:
anyone can look at the numbers, and a request that tries to capture, fork, write
or remove is refused, whatever it carries. Anything arriving on loopback came
through an ssh tunnel, which means someone with an account on the box, and is
allowed. Anything from the VM's own internal network needs the token as well,
which lives in `.sp-dash-token` and never leaves the machine.

To use the buttons from a laptop:

```console
$ ssh -N -L 8080:127.0.0.1:30100 <you>@34.180.37.205
```

then open **http://127.0.0.1:8080/** and leave the tunnel up while you use the
page. The public URL stays readable for judges.

The members carry the same idea one step further: every write to a member's app
needs the stack token, which lives in `.sp-token`, is written into the template
disk so forks inherit it, and is sent by the CLI, the dashboard and the load
generator. Reads (`/stats`, `/health`) stay open.

What is on it, in the order a judge would look:

1. **The stack right now.** The three members with their phase and address, and
   the three counters ticking as the write stream runs. The badge underneath
   says whether they agree at that instant; while units are in flight they do
   not, which is the whole reason the fence exists.
2. **Capture**, with the fence shown as it happens: the app stopping work, the
   drain, the check on Postgres from outside, the three captures in order with
   their offsets, the release and how long the stack was held. The steps are the
   CLI's own progress lines, streamed.
3. **Points**, each with its numbers and a Fork button. A fork appears with the
   counters it was captured at, and a "Write 5 units" button shows it moving on
   its own while the original does not.
4. **The control**, next to it: the same capture with no fence, then its fork,
   with the window and the rows the copy is missing. That is the argument, on
   screen: a fenced copy that agrees with itself beside an unfenced one that
   does not.
5. **The guarantee**, one sentence, with a link to `CONSISTENCY.md`.

![the dashboard, with the control beside a fenced fork](web/screenshot-control.png)

Nothing on the page is a mock. The counters come from the app, from Postgres
and from Redis on the cluster; the fork's numbers are read from inside the
fork's own members, not through its app, because a fork's app can be sitting on
a socket to the stack it came from.

## The recording

`demo/stack-point-demo-voiced.mp4` is the narrated walkthrough, 2 minutes 54
seconds: the stack, a capture, the fork, five writes that land only in the fork,
then the control losing acknowledged rows. It plays in the browser at
**https://thirumurugan-12.github.io/stack-point/**, because GitHub will not play
a file this size on the file's own page.

`demo/stack-point-demo.mp4` is the 41-second silent clip. `demo/demo.cast` is
the terminal session that clip was made from (`asciinema play demo/demo.cast`),
and `tools/render_cast.py` is what draws it, so no frame in it is invented.

## Layout

```
sp                    the CLI
stackpoint/           the product: cluster, stack, fence, capture, fork, build
workload/             the demo app and the in-machine setup it needs
stack.toml            what the stack is made of, and the capture order
tests/                the guarantee, checked against the cluster
tools/probe1.py       what one capture costs
tools/probe2.py       how far apart three freezes really are
tools/load.py         a steady write stream
tools/probe3.py       how far apart three freezes really are
tools/cleanup.py      put the cluster back to just the stack
tools/pause_vs_fence.py  pause-and-capture against fence-and-capture, measured
tools/pause_repeat.py  how often a paused capture comes back torn
tools/render_cast.py  draw a recorded session as an mp4
reproduce.sh          reproduce the naive loss from a clean clone
demo/                 the recorded demo and the script that produced it
CONSISTENCY.md        what is guaranteed, what is not, and the numbers
```

## Numbers from this cluster

One GCP VM, `n2-standard-4`, four vCPUs, 15 GiB, nested virtualisation, one
worker. Every number is in `results/tests.json` with the run that produced it.

| What | Value |
| --- | --- |
| Spread of three back-to-back freezes | 15.6 ms |
| Fence: drain, close sockets, check Postgres | 140–250 ms |
| Capture of all three members, until ready | 350–520 ms |
| Fence held, end to end | 540–770 ms |
| Fork: three machines up and answering | 480–550 ms |
| Naive capture window, the documented way | 360–550 ms |
| Rows the naive capture lost, one run | 7–10 |

The fence is the only part the stack feels, and it is short. The capture after it
can take longer without costing anything, because the stack is not moving.

## Status

Working and measured: `up`, `status`, `capture`, `list`, `fork`, `rm`, the fence,
and the four tests. Not built: a queue for work that arrives during the fence
(it is refused and counted), automatic re-fencing on a failed capture, and any
handling of external side effects.
