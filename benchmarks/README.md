# HTTP/1.1 keep-alive benchmark

Measure how much work a Hypercorn worker can serve while a separate connection sends small GETs.
The client and server run in separate processes on loopback.
The client uses asyncio with either server backend.

Run from a source checkout with Hypercorn's dependencies installed.
Install the Trio extra to benchmark the Trio backend.

```sh
PYTHONPATH=src python benchmarks/http_workloads.py --backend trio --workload mixed
PYTHONPATH=src python benchmarks/http_workloads.py --backend asyncio --workload get --connections 32 --warmup 1 --seconds 5 --rounds 5
```

| Workload | Requests |
| --- | --- |
| get | GET returning 16 bytes |
| head | HEAD for a 1 MiB representation |
| post | Parse 512 JSON integers and return their sum as JSON |
| download | GET returning 1 MiB in sixteen 64 KiB ASGI body messages |
| upload | PUT of 1 MiB with a streaming SHA-256 response |
| mixed | Three small GETs, two JSON POSTs, one HEAD, one download and one upload per cycle |

Each client has one request in flight.
The probe waits 5 ms after each response before sending its next GET.
The server raises the keep-alive request limit to avoid reconnects.
The client checks response status, declared length and bytes, including the upload digest.
Each client connection reuses a receive buffer sized for the largest response in its workload plus 64 KiB for headers.
This keeps large downloads from repeatedly allocating and copying a 1 MiB body in the load generator.
All payloads are generated locally.
The benchmark excludes TLS, disk access and external services.

## Comparing revisions

Use the same script for both checkouts and alternate the order across runs.
For example, from a checkout containing the benchmark, compare two sibling source trees.

```sh
for tree in ../baseline ../candidate ../candidate ../baseline; do
    PYTHONPATH="$tree/src" python benchmarks/http_workloads.py --backend trio --workload mixed --rounds 1
done
```

The server uses the client interpreter by default.
Pass `--server-python` to change the server interpreter independently.
Use the same client, dependencies and connection count for both revisions.
Check CPU usage on both processes, particularly for downloads where the client can limit throughput.

Each line of output is one JSON object with the server Python version, GIL state and separate `warmup` and `measurement` results.
Each round opens fresh connections to the same server and reuses them across both phases.
A client finishes its current cycle before the phase ends.
The reported elapsed time includes completion of those outstanding requests.
The probe has its own samples and does not contribute to the request count or latency percentiles.
Use the following fields under `measurement`.

- `requests_per_s` uses actual elapsed time and excludes the probe.
- `p99_ms` covers the start of the request write through the last response byte, using nearest-rank percentiles.
- `get_p99_ms`, `upload_p99_ms` and the other per-operation fields distinguish changes in individual requests from changes in the mix.
- `check_p99_ms` measures the separate GET probe under load.

Compare multiple rounds and check sample counts before interpreting tail latency.
A faster server receives more requests in this closed-loop test.
Use a fixed-rate load generator to compare latency at the same arrival rate.
