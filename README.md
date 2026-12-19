# Compute Offload Framework for Cloud/Edge Media Rendering in Object-Based Media

Third-year project, supervised by Barry Porter (October 2026 – March 2027).

**Object-Based Media (OBM)** keeps the parts of a video (camera feeds, graphics, captions, a presenter) separate
until delivery, so each viewer can pick their own combination. Rendering that combination in the browser needs a
lot of computing power, so an **offload framework** moves the work to servers: an offload site decodes the layers,
composes them and encodes the chosen combination as a 10-second H.264 segment.

Render cost is uneven: it depends on the site's hardware (GPU, software renderer or CPU, near or far) and on the
chosen layers (milliseconds for a 2D overlay on a GPU, seconds for chroma keying on a CPU). The project asks how
to keep **viewer latency low** with two levers:

1. **Load balancing**: which offload site should render each request?
2. **Computational optimisations**: avoid repeated work with caching, request coalescing and prefetching.

Both are measured on a real cluster, then scaled up with a simulator.

## System overview

**Experiment (real system).** A Rust main server acts as the load balancer in front of 4–6 offload sites. Each site
is a container running the unmodified Dana OBM engine with a GPU, software (llvmpipe) or CPU render backend. The
sites run on two laptops with emulated network delay (30 and 60 ms). There are two cluster setups: **mixed**
(GPU, llvmpipe and CPU sites) and **all-GPU** (identical sites). A workload generator turns a viewer model (Zipf
popularity, a user state machine for surfing and leaving, Poisson arrivals) into 10-minute request sequences at
80 % of cluster capacity. Each sequence is replayed against the cluster, and the time of every request is logged.

**Simulator.** A deterministic discrete-event simulator in Rust. It runs the **same load-balancing and caching
code** as the real main server; only time is simulated. Work time comes from a linear cost model (per render
stage and backend, from generic metadata), and asset and network time from models fitted to the real runs.
Queueing is not given: it emerges from the simulation. This lets the study go from 6 sites to 512.

## Results from the real experiment

### Load balancing

![Mean and p99 latency of the key policies on the mixed and all-GPU clusters](highlight/headline.png)

- **MCT + cost model is the best policy when sites differ.** Minimum Completion Time sends each request to the site
  predicted to finish it first, using a learned cost model of the render work. On the mixed cluster it had the best
  mean and p99 in 10 / 10 runs, and the cost model beat MCT without it in 10 / 10.
- **On identical sites every reasonable policy is within about 1 s** (mean); their order is noise. The advantage of a
  smart policy grows with how different the sites are.
- **Round robin** has about the best p50 but by far the worst tail (p99 5–8× the others).
- **Least connections (ESCE)** has a shorter middle and a longer tail; **throttled (limit 2)** the opposite.
- **Ant colony optimisation** does worse than MCT: its random exploration adds noise, and there is little for the
  pheromone to learn.
- Recommended order: **MCT + cost model > MCT without model ≥ throttled 2 > ESCE > round robin**.

### Caching and other features

Tested with MCT as the load balancer on 8 sequences, all 16 combinations of segment cache (S), asset cache (A),
reactive coalescing (C) and prefetching (P), plus a partial segment cache (PSC) of my own design.

![Adding one feature at a time: mean and p99 latency relative to no features](highlight/features_addone.png)

- **Segment + asset cache (SA) gives most of the gain**: latency 0.23× no cache. After SA, each extra feature adds at
  most 23 % (all four: 0.17×). LFU beats LRU for both caches.
- **Spare capacity decides coalescing vs prefetching.** Prefetching cuts the mean (−23 % at load 0.8) but lengthens the
  tail and hurts under overload (+14 % at load 1.6). Coalescing costs almost nothing and holds latency under overload
  (−30 %).
- **Caches make the load balancer matter more** on mixed sites: throttled 2 goes from 1.14× to 1.62× MCT. Round robin
  with caches is no faster than MCT without them.
- **Longer runs amplify caching**: SA is 0.12× no cache over 1 hour vs 0.27× in 10 minutes.
- **The workload decides a feature's value**: PSC adds nothing on top of SA for the BBC shows, but takes SA from 0.17× to
  0.07× on a show with a heavy shared prefix.
- Recommended default: **MCT + segment cache + asset cache**, plus coalescing for overloaded systems, prefetching only
  when there is spare capacity, and PSC only for prefix-heavy shows.

## Results from the simulator

### Validation against the real system

The simulator was run on the same inputs as 600 real runs (186 load-balancing, 414 feature runs) and compared.
It keeps the real ranking in 227 / 229 policy pairs and 2402 / 2413 feature pairs (99.5 %). Mean latency error
is within 10 % for 176 of 182 low-load runs and within 30 % for 226 of 227 high-load runs; throughput at
saturation is within 2 %. Most widely used cloud simulators publish no accuracy against real hardware.

### Scaling the number of sites

N = 1 to 512 identical sites at the same load (80 %), 10-hour runs, 3 seeds, 11 policies.

![Mean and p99 latency vs number of sites, 10-hour runs](highlight/sim_site_axis.png)

- **More sites help until most requests find an idle site** (pooling): MCT mean latency drops from about 104 s at
  N = 1 to 4.2 s at N = 512 (p99 from about 450 s to 7.9 s), and the curve is flat from N = 128.
- **The load-balancing choice matters most at medium scale**: the gap between policies opens at N = 8–16 and is largest
  at N = 32–64 (round robin 1.33× mean, 1.97× p99 at N = 64).
- **Policies that ignore the current load keep a fixed penalty** that more sites do not remove: at N = 512 MCT, ESCE and
  throttled are within 1 %, while round robin, ACO and throttled 2 are 18–39 % slower (up to 1.9× p99).
- On identical sites the cost model adds at most 7 %: **a smarter policy needs heterogeneous sites to pay off**.

### Realistic settings

Three settings added one at a time and together (N up to 128): **client** latency and bandwidth (C),
**data-centre distance** (D, 7 / 20 / 100 ms) and **machine speed differences** (M).

- **Client distance adds a constant ~1 s** at every N: it happens outside the server queue, so more sites cannot hide it.
- **Data-centre distance is the largest cost**: +6.9 s at N = 8, falling to +1.3 s at N = 128. Asset fetches happen
  while a site is busy, so queueing multiplies the delay when sites are scarce.
- **Machine speed differences are almost free for MCT** (≤ 0.2 s); only load-blind round robin pays (up to 2.3× MCT).
- **The costs add up almost independently**: all three together cost 2.29 s vs 2.24 s for the sum of each alone.
- First look at features at scale: segment + asset cache still halves latency (0.4–0.5× at N = 32–128).

Limitation: the simulator is validated on the 6-site testbed only, so results for N > 6 are predictions.

---

Full operating manual (architecture, cluster setup, configuration): [breakdown.md](breakdown.md)
