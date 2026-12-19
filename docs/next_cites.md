
the same two traces, time-scaled to ρ = 0.7 of each cluster's measured capacity, replayed open-loop

"@inproceedings{open_vs_close,
author = {Schroeder, Bianca and Wierman, Adam and Harchol-Balter, Mor},
year = {2006},
month = {05},
pages = {},
title = {Open Versus Closed: A Cautionary Tale.},
volume = {3},
journal = {Proceedings of the 3rd Conference on Networked Systems Design & Implementation}
}"

most cloud load-balancing research is evaluated in simulation (CloudSim / CloudAnalyst); few algorithms are tested in a real environment; review focus is static, dynamic, hybrid and nature-inspired (ACO, PSO) algorithms

"@article{lohumi2023lbreview,
author = {Lohumi, Yogesh and Gangodkar, Durgaprasad and Srivastava, Prakash and Khan, Mohammad Zubair and Alahmadi, Abdulrahman and Alahmadi, Ahmed H.},
year = {2023},
title = {Load Balancing in Cloud Environment: A State-of-the-Art Review},
journal = {IEEE Access},
volume = {11},
pages = {134517--134530},
doi = {10.1109/ACCESS.2023.3337146}
}"

review of static, dynamic and nature-inspired LB (Round Robin, Throttled, ESCE, Min-Min, ACO); of the reviewed articles 22 use CloudSim and 15 CloudAnalyst (Fig. 23); metrics are mainly response time and makespan

"@article{shafiq2022lbreview,
author = {Shafiq, Dalia Abdulkareem and Jhanjhi, N. Z. and Abdullah, Azween},
year = {2022},
title = {Load balancing techniques in cloud computing environment: A review},
journal = {Journal of King Saud University - Computer and Information Sciences},
volume = {34},
number = {7},
pages = {3910--3933},
doi = {10.1016/j.jksuci.2021.02.007}
}"

Throttled and Equally Spread Current Execution (ESCE) are VM load-balancing policies of the CloudAnalyst simulator (CloudSim based) [details from memory: check against the paper]

"@inproceedings{wickremasinghe2010cloudanalyst,
author = {Wickremasinghe, Bhathiya and Calheiros, Rodrigo N. and Buyya, Rajkumar},
year = {2010},
title = {CloudAnalyst: A CloudSim-Based Visual Modeller for Analysing Cloud Computing Environments and Applications},
booktitle = {24th IEEE International Conference on Advanced Information Networking and Applications (AINA)},
pages = {446--452},
doi = {10.1109/AINA.2010.32}
}"

CloudSim: the simulator most cloud LB papers are evaluated in (tasks with a known length in MI, VMs with a known MIPS rating) [details from memory: check]

"@article{calheiros2011cloudsim,
author = {Calheiros, Rodrigo N. and Ranjan, Rajiv and Beloglazov, Anton and De Rose, C{\'e}sar A. F. and Buyya, Rajkumar},
year = {2011},
title = {CloudSim: a toolkit for modeling and simulation of cloud computing environments and evaluation of resource provisioning algorithms},
journal = {Software: Practice and Experience},
volume = {41},
number = {1},
pages = {23--50},
doi = {10.1002/spe.995}
}"

MCT (Minimum Completion Time) and Min-Min as mapping heuristics for independent tasks on heterogeneous machines: the origin of our MCT policy [details from memory: check]

"@article{braun2001eleven,
author = {Braun, Tracy D. and Siegel, Howard Jay and Beck, Noah and B{\"o}l{\"o}ni, Ladislau L. and Maheswaran, Muthucumaru and Reuther, Albert I. and Robertson, James P. and Theys, Mitchell D. and Yao, Bin and Hensgen, Debra and Freund, Richard F.},
year = {2001},
title = {A Comparison of Eleven Static Heuristics for Mapping a Class of Independent Tasks onto Heterogeneous Distributed Computing Systems},
journal = {Journal of Parallel and Distributed Computing},
volume = {61},
number = {6},
pages = {810--837},
doi = {10.1006/jpdc.2000.1714}
}"

power of two choices: sample two servers, send to the less loaded one; the basis of Envoy's least-request balancer and NGINX random two [details from memory: check]

"@article{mitzenmacher2001power,
author = {Mitzenmacher, Michael},
year = {2001},
title = {The Power of Two Choices in Randomized Load Balancing},
journal = {IEEE Transactions on Parallel and Distributed Systems},
volume = {12},
number = {10},
pages = {1094--1104},
doi = {10.1109/71.963420}
}"

in production, balance latency and requests-in-flight, not CPU load: Prequal (probing + power of d choices) runs at YouTube, lowers tail latency and errors at higher utilisation; supports our estimate-of-finish (MCT) over load counts

"@inproceedings{wydrowski2024prequal,
author = {Wydrowski, Bartek and Kleinberg, Robert and Rumble, Stephen M. and Archer, Aaron},
year = {2024},
title = {Load is not what you should balance: Introducing Prequal},
booktitle = {21st USENIX Symposium on Networked Systems Design and Implementation (NSDI 24)},
pages = {1285--1299},
url = {https://www.usenix.org/conference/nsdi24/presentation/wydrowski}
}"

what production load balancers offer (practice): AWS ALB round robin (default), least outstanding requests, weighted random; NGINX round robin, least_conn, least_time, random two; Envoy least request = power of two choices; Kubernetes Gateway API Inference Extension routes on queue depth and KV-cache use

"@misc{aws_alb_algorithms,
author = {{Amazon Web Services}},
title = {Edit target group attributes for your Application Load Balancer: routing algorithm},
howpublished = {\url{https://docs.aws.amazon.com/elasticloadbalancing/latest/application/edit-target-group-attributes.html}},
note = {Accessed 2026-11-01}
}"

"@misc{nginx_lb,
author = {{NGINX}},
title = {HTTP Load Balancing},
howpublished = {\url{https://docs.nginx.com/nginx/admin-guide/load-balancer/http-load-balancer/}},
note = {Accessed 2026-11-01}
}"

"@misc{envoy_lb,
author = {{Envoy Project}},
title = {Supported load balancers},
howpublished = {\url{https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/load_balancing/load_balancers}},
note = {Accessed 2026-11-01}
}"

"@misc{k8s_inference_ext,
author = {{Kubernetes SIG Network}},
title = {Gateway API Inference Extension},
howpublished = {\url{https://gateway-api-inference-extension.sigs.k8s.io/}},
note = {Accessed 2026-11-01}
}"

## Simulation (part 2): time-source models + validation (added 2026-11-14)

validation framework: conceptual model validity, verification, operational validity (sim output vs real system output, graphical comparison), data validity; recommended procedure. Use for "how we validate the simulator against the 2-laptop runs" [details from memory: check]

"@article{sargent2013vv,
author = {Sargent, Robert G.},
year = {2013},
title = {Verification and validation of simulation models},
journal = {Journal of Simulation},
volume = {7},
number = {1},
pages = {12--24},
doi = {10.1057/jos.2012.20}
}"

input modelling: collecting data from the real system is a pivotal first step; fit a distribution, or use an empirical one when no candidate fits (our per-kind x site measured times) [details from memory: check pages]

"@inproceedings{leemis2001input,
author = {Leemis, Lawrence M.},
year = {2001},
title = {Input Modeling Techniques for Discrete-Event Simulations},
booktitle = {Proceedings of the 2001 Winter Simulation Conference},
url = {https://www.informs-sim.org/wsc01papers/009.PDF}
}"

textbook reference for DES, input modelling, output analysis, validation (replications, confidence intervals) [details from memory: check edition]

"@book{law2015simulation,
author = {Law, Averill M.},
year = {2015},
title = {Simulation Modeling and Analysis},
edition = {5th},
publisher = {McGraw-Hill}
}"

profile-then-regress time source: profile operators on real hardware once, predict unprofiled sizes with a regression model (random forest), then large-scale event simulation; under 9% latency error. Same idea as our cost model (stat_predict) + residual noise as the sim's work-time source [author list from memory: check]

"@inproceedings{agrawal2024vidur,
author = {Agrawal, Amey and Kedia, Nitin and Mohan, Jayashree and Panwar, Ashish and Kwatra, Nipun and Gulavani, Bhargav S. and Ramjee, Ramachandran and Tumanov, Alexey},
year = {2024},
title = {Vidur: A Large-Scale Simulation Framework For LLM Inference},
booktitle = {Proceedings of Machine Learning and Systems (MLSys)},
url = {https://arxiv.org/abs/2405.05465}
}"

event-driven queueing simulator of microservices with a central scheduler, validated against a real cluster: reproduces the load-latency curve incl. the saturation point, mean / tail latency within ~0.2-2.3 ms. Model for our validation: compare across load (rho), not one point

"@inproceedings{zhang2019uqsim,
author = {Zhang, Yanqi and Gan, Yu and Delimitrou, Christina},
year = {2019},
title = {$\mu$qSim: Enabling Accurate and Scalable Simulation for Interactive Microservices},
booktitle = {IEEE International Symposium on Performance Analysis of Systems and Software (ISPASS)},
url = {https://arxiv.org/abs/1911.02122}
}"

data-center sim driven by empirical inter-arrival + service-time distributions (queueing theory + stochastic modelling), servers simulated in minutes; limits: single tier, no network [pages / doi not checked]

"@inproceedings{meisner2012bighouse,
author = {Meisner, David and Wu, Junjie and Wenisch, Thomas F.},
year = {2012},
title = {BigHouse: A Simulation Infrastructure for Data Center Systems},
booktitle = {IEEE International Symposium on Performance Analysis of Systems and Software (ISPASS)}
}"

distributed-platform simulator; checking a simulator's accuracy is painstaking and published validations cover only a few scenarios (supports: validate on held-out seqs + mechanism counters, not one case) [details from memory: check]

"@article{casanova2014simgrid,
author = {Casanova, Henri and Giersch, Arnaud and Legrand, Arnaud and Quinson, Martin and Suter, Fr{\'e}d{\'e}ric},
year = {2014},
title = {Versatile, scalable, and accurate simulation of distributed applications and platforms},
journal = {Journal of Parallel and Distributed Computing},
volume = {74},
number = {10},
pages = {2899--2917},
doi = {10.1016/j.jpdc.2014.06.008}
}"

small physical cluster (Raspberry Pi) used as a 'sanity check' cross-validation of CloudSim (benchmark run 30x vs simulated times as nodes grow) = calibrate small, then scale; same plan as ours [authors / venue not checked: read before citing]
- https://core.ac.uk/download/82953053.pdf

service demand in data centers needs at least a 2-D description (one service-time number is not enough) -> supports per-stage (asset / work / net) time sources [not read: check before citing]
- https://iris.unive.it/retrieve/6d2f7353-bdae-49f5-aa4f-f8a1f6a592c9/The_Impact_of_Service_Demand_Variability_on_Data_Center_Performance.pdf

## Simulation inputs: client / site / machine / contention / sweep (added 2026-12-04, decisions D145-D147)
Rule (D147): every sim decision that uses a research point or data gets its source + the exact data point used here. Full research: temp/sim_research/reports/Offload simulator inputs deep dive.md (+ research_notes/). Tags: [V] read in primary source, [S] secondary, [vendor], [derived] our own arithmetic, [check] bib field not verified yet. NOTE: DOIs / pages for reiss2012, delimitrou2013, leitner2016, kleijnen2015, crombecq2011, rfc6928 were filled from Claude's memory, not checked this session: verify each before the paper.

### Our own data (not external cites, but the data points the sim decisions rest on)
- Site body time ~ 6 d + MB x d / W, W ~ 0.3-0.4 MB per delay; om (30 ms) 178 ms + 78 ms/MB, rs (60 ms) 381 ms + 191 ms/MB, R2 0.27 / 0.34; 40 sitefix *_none runs, 11850 site requests -> D143 / D147 Q15 site bytes model. [measured: temp/sim_net/body_fit.py]
- netem delay is on the SITE container's egress only -> main<->site RTT ~ d (not 2d). [measured: servers_container/offload_server/entrypoint.sh:186]
- Co-located contention beta ~0.07-0.09 per other busy site on the same laptop; turnaround gap 80-100 ms (om, 30 ms) / 170-270 ms (rs, 60 ms) -> D147 Q7 / Q10 / Q16 defaults. [measured: sim prototypes 2026-11-21, kb/project/simulation/prototypes.md]
- Sim 13-20 % too fast on the 1 h bursty run (burst block mct 63-67 vs real 80.6 s) -> D147 Q16 sustained-load derate. [measured: prototypes.md]

### Clients (D147 Q18 client classes; numbers configurable)
fixed-access idle RTT to the nearest test server: fibre 7-14 ms, cable 12-24 ms, DSL 23-34 ms [V] -> client class RTT medians C1 10 ms, C2 20 ms, C4 60 ms (slow DSL tier ~61 ms)

"@techreport{fcc2023mba,
author = {{Federal Communications Commission}},
year = {2023},
title = {Measuring Broadband America: Thirteenth Report, Fixed Broadband},
institution = {FCC Office of Engineering and Technology},
url = {https://data.fcc.gov/download/measuring-broadband-america/2023/2023-Fixed-Measuring-Broadband-America-Report.pdf},
note = {Accessed 2026-12-04; data year 2022 [check exact title / edition]}
}"

UK 2025 medians: fixed 147 Mbit/s down / 12 ms, mobile 68 Mbit/s / 32 ms (Ookla, via ISPreview) [S] -> C1 downlink upper reference, C3 mobile RTT 32 ms

"@misc{ispreview2025ookla,
author = {{ISPreview}},
year = {2025},
title = {2025 vs 2024 UK Broadband and Mobile Speeds vs the World (Ookla Speedtest Global Index)},
howpublished = {\url{https://www.ispreview.co.uk/index.php/2025/12/2025-vs-2024-uk-broadband-and-mobile-speeds-vs-the-world.html}},
note = {Accessed 2026-12-04; secondary report of Ookla data}
}"

2 MB download time 5G 0.3 s, 4G 0.7 s, 3G 4.9 s -> ~53 / 23 Mbit/s effective [derived]; UK mobile connections 4G 71 %, 5G 28 % [V] -> C3 mobile downlink 30 Mbit/s (sweep 15-50), replaces first-pass 10 Mbit/s

"@misc{ofcom_mobile_matters,
author = {{Ofcom}},
title = {Mobile Matters: download speeds, connection rates and latency levels revealed},
howpublished = {\url{https://www.ofcom.org.uk/phones-and-broadband/mobile-phones/mobile-matters-download-speeds-connection-rates-and-latency-levels-revealed}},
note = {Accessed 2026-12-04 [check year]}
}"

Puffer (real users, US 2019-20): streams with mean throughput < 6 Mbit/s = 19.8 % of streams but 83 % of stall time [V] -> C4 constrained class 4 Mbit/s (cap 6), share 10 % (sweep 5-20 %); also 'traces mislead: test in situ'

"@inproceedings{yan2020puffer,
author = {Yan, Francis Y. and Ayers, Hudson and Zhu, Chenzhi and Fouladi, Sadjad and Hong, James and Zhang, Keyi and Levis, Philip and Winstein, Keith},
year = {2020},
title = {Learning in situ: a randomized experiment in video streaming},
booktitle = {17th USENIX Symposium on Networked Systems Design and Implementation (NSDI)},
pages = {495--511}
}"

Wi-Fi hop latency long tail (p99 ~250 ms on some samples) [S] -> optional Wi-Fi tail in C2

"@inproceedings{sui2016wifi,
author = {Sui, Kaixin and others},
year = {2016},
title = {Characterizing and Improving WiFi Latency in Large-Scale Operational Networks},
booktitle = {Proceedings of ACM MobiSys},
note = {[check full author list / pages]}
}"

bandwidth trace sets used by ABR studies (context only, not used as numbers): Norway 3G/HSDPA commute traces; Ireland 4G LTE traces (NOT Belgium, first-pass error)

"@inproceedings{riiser2013hsdpa,
author = {Riiser, Haakon and Vigmostad, Paul and Griwodz, Carsten and Halvorsen, P{\aa}l},
year = {2013},
title = {Commute path bandwidth traces from 3G networks: analysis and applications},
booktitle = {Proceedings of the 4th ACM Multimedia Systems Conference (MMSys)}
}"

"@inproceedings{raca2018lte,
author = {Raca, Darijo and Quinlan, Jason J. and Zahran, Ahmed H. and Sreenan, Cormac J.},
year = {2018},
title = {Beyond throughput: a 4G LTE dataset with channel and context metrics},
booktitle = {Proceedings of the 9th ACM Multimedia Systems Conference (MMSys)}
}"

### Offload-site network (D147 Q15 body model, Q19 site tiers)
Azure inter-region P50 RTT (directional, no jitter): UK South-UK West 7 ms, -North Europe 12 ms, -Spain Central 25 ms, -East US 78 ms, -Japan East 229 ms, -Australia East 261 ms [V] -> site tiers near ~7, mid 10-30, far 70-170, very far 200-260 ms

"@misc{azure_latency,
author = {{Microsoft}},
title = {Azure network round-trip latency statistics},
howpublished = {\url{https://learn.microsoft.com/en-us/azure/networking/azure-network-latency}},
note = {Accessed 2026-12-04; data to 2026-07-30}
}"

5G mmWave edge ~3 km away still ~6 ms RTT (wireless floor) [V] -> near tier floor ~6-7 ms

"@inproceedings{narayanan2021variegated,
author = {Narayanan, Arvind and others},
year = {2021},
title = {A Variegated Look at 5G in the Wild: Performance, Power, and QoE Implications},
booktitle = {Proceedings of ACM SIGCOMM},
note = {[check full author list / pages]}
}"

TCP initial window 10 segments (~14.6 KB) [V] -> slow-start rounds log2(1 + S / 14.6 KB) term in the site body model

"@misc{rfc6928,
author = {Chu, Jerry and Dukkipati, Nandita and Cheng, Yuchung and Mathis, Matt},
year = {2013},
title = {Increasing TCP's Initial Window},
howpublished = {RFC 6928, IETF},
doi = {10.17487/RFC6928}
}"

AWS: single flow capped at 5 Gbit/s outside a cluster placement group [V]; GCP: 3 Gbit/s per 5-tuple outside a VPC, ~2 Gbit/s egress per vCPU [V] -> cloud sites: bandwidth term negligible for 1-5 MB bodies (4.7 MB at 3 Gbit/s ~13 ms [derived]); bytes term only for edge / consumer uplinks

"@misc{aws_ec2_bandwidth,
author = {{Amazon Web Services}},
title = {Amazon EC2 instance network bandwidth},
howpublished = {\url{https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-instance-network-bandwidth.html}},
note = {Accessed 2026-12-04}
}"

"@misc{gcp_network_bandwidth,
author = {{Google Cloud}},
title = {Network bandwidth (Compute Engine)},
howpublished = {\url{https://docs.cloud.google.com/compute/docs/network-bandwidth}},
note = {Accessed 2026-12-04}
}"

### Machines (D146 Q12 machine factor x residual)
Google 2011 trace: normalised CPU capacity 0.5 on 92.7 %, 1.0 on 6.3 %, 0.25 on 1.0 % of machines [V] -> few platforms, ~2x steps -> 2 speed classes (ratio sweep 1.3-4); first-pass 20/50/30 split had no source

"@inproceedings{reiss2012heterogeneity,
author = {Reiss, Charles and Tumanov, Alexey and Ganger, Gregory R. and Katz, Randy H. and Kozuch, Michael A.},
year = {2012},
title = {Heterogeneity and dynamicity of clouds at scale: Google trace analysis},
booktitle = {Proceedings of the Third ACM Symposium on Cloud Computing (SoCC)},
doi = {10.1145/2391229.2391236}
}"

3-5 server generations per datacentre; heterogeneity-blind scheduling +22 % mean slowdown; interference-blind +34 % mean, some apps > 2x on 1000 EC2 servers [V] -> heterogeneity + contention matter at scale (motivates beta sweep)

"@inproceedings{delimitrou2013paragon,
author = {Delimitrou, Christina and Kozyrakis, Christos},
year = {2013},
title = {Paragon: QoS-aware scheduling for heterogeneous datacenters},
booktitle = {Proceedings of the 18th International Conference on Architectural Support for Programming Languages and Operating Systems (ASPLOS)},
pages = {77--88},
doi = {10.1145/2451116.2451125}
}"

speed ratio between hardware generations is workload-dependent (ResNet-50 ~10x V100 vs K80, A3C ~2x) [V] -> ratio is a sweep axis, not one number

"@inproceedings{narayanan2020gavel,
author = {Narayanan, Deepak and Santhanam, Keshav and Kazhamiaka, Fiodar and Phanishayee, Amar and Zaharia, Matei},
year = {2020},
title = {Heterogeneity-Aware Cluster Scheduling Policies for Deep Learning Workloads},
booktitle = {14th USENIX Symposium on Operating Systems Design and Implementation (OSDI)}
}"

run-to-run CV of CPU benchmarks: ~0.1-2 % on dedicated instance types (m3.large 0.13 %), 12-20 % on shared / burstable (t1.micro) [V] -> per-job noise sigma 0.03 dedicated, 0.15 shared

"@article{leitner2016patterns,
author = {Leitner, Philipp and Cito, J{\'u}rgen},
year = {2016},
title = {Patterns in the Chaos -- A Study of Performance Variation and Predictability in Public IaaS Clouds},
journal = {ACM Transactions on Internet Technology},
volume = {16},
number = {3},
doi = {10.1145/2885497}
}"

DAG M MIX (12-16 05:4x, user yes; kb/specs/sim-dag/plan.md): host machine factor 1.0 on 70 % / 1.2 on 20 % / 0.9 on 10 % of physical machines, quota order 1.0 first. Slide wording: "range from our testbed + literature, shares = judgement following the literature shape".
- SOURCED range 0.9-1.2: own testbed work factor om 1.01-1.09 vs rs 0.73-0.79 = ~1.35x spread on OUR workload [derived: kb/project/simulation/timing_model.md row 6]; generation speed ratio is workload-dependent, ~2x (A3C) to ~10x (ResNet-50, V100 vs K80) (narayanan2020gavel, above) -> 1.2x / 0.9x is the cautious end.
- SOURCED shape (one dominant class, small minorities, several generations): Google 2011 normalised CPU capacity 0.5 on 92.7 % of machines (reiss2012, above; CAVEAT: capacity includes core count, so use the share SHAPE, not the 2x as a per-job speed); 3-5 server generations per datacentre (delimitrou2013paragon, above); EC2 CPU results fall into bands tied to the physical host, CPU CoV 21 % / 24 % on 2010 EC2 vs 0.2-1.9 % on a physical cluster (schad2010runtime, below) [V by the 12-16 report spot-check]; CPU "rather predictable" on non-bursting types, spread between instances > within one instance, no time-of-day effect (leitner2016patterns, above) [V by the 12-16 report spot-check].
- JUDGEMENT: the exact shares 70 / 20 / 10 and "more old than new hardware". Not in the DAG: per-host lognormal noise (sigma 0.03 dedicated / 0.15 shared, entry above) -> later single-setting study with slow ratio 1.1 / 1.2 / 1.5 / 2.0 and slow share 10 / 20 / 40 %.
- Research report: temp/2026-12-16_cloud_model_research/reports/Cloud latency models in simulators.md (term f).

"@article{schad2010runtime,
author = {Schad, J{\"o}rg and Dittrich, Jens and Quian{\'e}-Ruiz, Jorge-Arnulfo},
year = {2010},
title = {Runtime Measurements in the Cloud: Observing, Analyzing, and Reducing Variance},
journal = {Proceedings of the VLDB Endowment},
volume = {3},
number = {1-2},
pages = {460--471},
doi = {10.14778/1920841.1920902}
}" [check: volume / pages from memory; DOI confirmed 12-16]

GPU vs CPU encode: NO peer-reviewed ratio found; informal NVENC vs x264 medium 720p ~2.7x (forum) [unverified] -> tier ratio = own testbed measurement (D147 Q17); cite only as 'informal reports suggest 2-3x'
- https://forums.developer.nvidia.com/t/nvenc-pascal-vs-x264-medium-preset/70536
- https://www.streamingmedia.com/Articles/Editorial/Featured-Articles/Hardware-Based-Transcoding-Solutions-Roundup-Testing-Performance-134039.aspx [S]

### Contention, setup gap, sustained load (D147 Q7 / Q10 / Q16)
co-located Alibaba trace: CPI and cache misses rise with host utilisation (CPU 40 %+, memory 80 %+), no per-co-runner number [V] -> beta linear for 2-3 co-runners, optional convex term at high utilisation

"@inproceedings{cheng2018alibaba,
author = {Cheng, Yue and Chai, Zheng and Anwar, Ali},
year = {2018},
title = {Characterizing Co-located Datacenter Workloads: An Alibaba Case Study},
booktitle = {Proceedings of the 9th Asia-Pacific Workshop on Systems (APSys)},
url = {https://arxiv.org/abs/1808.02919}
}"

GPU time-slicing vs MIG (vendor): 0.76 vs 1.00 req/s per GPU, no isolation with time-slicing [vendor] -> GPU sharing mode parameter (time-slicing beta ~1, MIG ~0)
- https://developer.nvidia.com/blog/?p=114752 [vendor; check exact title]

consumer GeForce NVENC concurrent session cap raised 3 -> 5 [S] -> consumer-GPU site queues above 5 encodes
- https://www.tomshardware.com/news/nvidia-increases-concurrent-nvenc-sessions-on-consumer-gpus

serverless cold start medians 0.1-2 s across regions, up to ~7 s in one region; LogNormal fit [V] -> cold-start tail p 1-5 %, median 0.2-3 s (sweep)

"@inproceedings{joosen2025coldstart,
author = {Joosen, Artjom and others},
year = {2025},
title = {Serverless Cold Starts and Where to Find Them},
booktitle = {Proceedings of the European Conference on Computer Systems (EuroSys)},
url = {https://arxiv.org/abs/2410.06145},
note = {[check full author list / pages]}
}"

laptop sustained-load loss ~20 % (fan-cooled) to ~40 % (passive) in reviewer tests [S] -> derate default 0.15, sweep 0-0.4; our 13-20 % sim gap sits inside -> confirm with the clock-log run
- https://www.notebookcheck.net/Opinion-It-s-time-we-talked-about-throttling-in-reviews.234232.0.html

### Sweep + replication method (D146 Q13, D147 Q14)
design and analysis of simulation experiments, sequential designs [V publisher page] -> adaptive 1-D sweep framing

"@book{kleijnen2015design,
author = {Kleijnen, Jack P. C.},
year = {2015},
title = {Design and Analysis of Simulation Experiments},
edition = {2nd},
series = {International Series in Operations Research \& Management Science},
volume = {230},
publisher = {Springer},
doi = {10.1007/978-3-319-18087-8}
}"

LOLA-Voronoi sequential design: refine where local nonlinearity (gradient) is high + explore sparse regions [S] -> 'add points where the growth rate changes' rule (supervisor). SIAM 2011 cite from the first pass NOT confirmed: use these

"@article{crombecq2011sequential,
author = {Crombecq, Karel and Laermans, Eric and Dhaene, Tom},
year = {2011},
title = {Efficient space-filling and non-collapsing sequential design strategies for simulation-based modeling},
journal = {European Journal of Operational Research},
volume = {214},
number = {3},
pages = {683--696},
doi = {10.1016/j.ejor.2011.05.032},
note = {[check title vs DOI]}
}"

treed Gaussian-process active learning for adaptive design (option for 2+ axes) [S]

"@article{gramacy2009adaptive,
author = {Gramacy, Robert B. and Lee, Herbert K. H.},
year = {2009},
title = {Adaptive Design and Analysis of Supercomputer Experiments},
journal = {Technometrics},
volume = {51},
number = {2},
pages = {130--145},
doi = {10.1198/tech.2009.0015}
}"

stochastic kriging: metamodel that takes per-point simulation noise variance (points with different replication counts) [S]

"@article{ankenman2010stochastic,
author = {Ankenman, Bruce and Nelson, Barry L. and Staum, Jeremy},
year = {2010},
title = {Stochastic Kriging for Simulation Metamodeling},
journal = {Operations Research},
volume = {58},
number = {2},
pages = {371--382},
doi = {10.1287/opre.1090.0754}
}"

MSER-5 warm-up deletion evaluated as efficient / effective / robust [S] -> warm-up removal per run before CIs (D147 Q14)
- https://link.springer.com/content/pdf/10.1057%2Fjos.2010.19.pdf [Hoad, Robinson et al.; check exact paper]

Vidur accuracy: arXiv abstract < 9 % latency error; MLSys poster says < 5 % (conflict; cite the paper's 9 %) -> D145 accuracy target ~5-10 % + same ranking (agrawal2024vidur above)

DAG feature-set run (launcher H95 F1, 12-16): feature parameters taken from the REAL runs' logs, not memory -> stat/sitefix/seed2037/run_a1.2_c1/mct_SlfuAlfuCP_1_main.log 'Segment cache ON: 100 MiB, lfu', 'Coalescing ON', 'Prefetch ON: window 30 s, hold 30 s'; _site_*.log 'Asset cache ON: 50 MiB, lfu' (6 sites). Segment cache kept FIXED 100 MiB for every N (user 12-16 08:3x; testbed value, CACHE SIZE CHOICE finding).

## LB policy RANK vs literature (added 2026-12-16 15:4x, supervisor question "does the rank match any paper?")
Our rank (temp/2026-12-16_dag/rank_real_vs_sim.txt, a1.2 mean): real c1 = mct_lookup < mct < mct_const < flat < thr2 ~ aco_const ~ esce ~ iwrr < aco < throttled < rr (61.9 s, 2.5x). Sim root (RTT 0): throttled (limit 1) = mct (4.77 vs 4.88 s N32), rr / iwrr last.
- Least-Work-Left (LWL) == Central-Queue (FCFS, = our throttled limit 1) for any job sequence; LWL = M/G/h; Round-Robin ~ Random (each host an E_h/G/1, high service variability dominates). [V] schroeder2000 Sec 3 p.6 + Sec 2 citing harchol1999 [12]. Matches: sim root throttled ties mct (zero dispatch gap); rr worst. Real throttled loses only through the 0.7 s/job idle gap the theory assumes 0 (scaleup.md THROTTLED vs THROTTLED2).
- LWL is beaten by size-based SITA-E 2-4x in slowdown under heavy-tailed sizes (schroeder2000 Sec 3). [V] Not tested by us (possible future policy; our render times are not heavy-tailed: check).
- CloudAnalyst RR / ESCE / Throttled: mean overall response 264.48 / 271.87 / 271.88 ms (Table 13), DC processing 2.18 / 9.65 / 9.65 ms; RR best but within 3 %, network dominates, identical VMs, light load. [V] najafabadi2025 Table 13 (arXiv 2507.11899v2). Opposite of our rr rank: explained by identical VMs + low load (our sites differ in speed, rho 0.8). Other CloudAnalyst papers disagree with each other (some throttled best) [S search summary only].
- Braun 2001 (already above): MCT / Min-min family; PDF fetch 403, ranking of MCT vs OLB NOT verified [check].
- Prequal (already above): latency/in-flight-aware beats load counts in production = same direction as mct > esce / rr.

"@inproceedings{schroeder2000supercomputing,
author = {Schroeder, Bianca and Harchol-Balter, Mor},
year = {2000},
title = {Evaluation of Task Assignment Policies for Supercomputing Servers: The Case for Load Unbalancing and Fairness},
booktitle = {Proceedings of the 9th IEEE International Symposium on High Performance Distributed Computing (HPDC)},
url = {https://www.cs.cmu.edu/~harchol/Papers/hpdc00.pdf}
}" [check pages / doi]

"@article{harchol1999taskassign,
author = {Harchol-Balter, Mor and Crovella, Mark E. and Murta, Cristina D.},
year = {1999},
title = {On Choosing a Task Assignment Policy for a Distributed Server System},
journal = {Journal of Parallel and Distributed Computing},
volume = {59},
number = {2},
pages = {204--228}
}" [check: vol/pages from memory; equivalence proof is here per schroeder2000 ref 12]

"@misc{najafabadi2025cloudanalyst,
author = {Aghasoleymani Najafabadi, Saeid and Nabavi Nia, Elaheh},
year = {2025},
title = {Performance Cost Tradeoffs in Intelligent Load Balancing for Multi Data Center Cloud Systems: From Static Policies to Adaptive Resource Distribution},
note = {arXiv:2507.11899v2 (v1 title: Performance Assessment of Load Balancing Methods in Cloud Computing ... Using Cloud Analyst)},
url = {https://arxiv.org/abs/2507.11899}
}"

## ACO result vs literature (added 2026-12-16 15:5x, supervisor: "does aco (better than rr, still bad) match a sim paper?")
Proposal cites ACO to SHAFIQ20223910 + LB111 (= the two reviews above), no primary ACO paper. Ours: real c1 aco 24.5 s vs rr 61.9 / mct 19.4 (2.6-5.1 s behind mct, findings/lb_policy.md REPEATS); c2 ~1 s behind mct, ~ rr; sim rank 8-10 of 11 (above rr / iwrr on DAG nodes).
- Plain ACO "results in slow Response Time and performance" (Shafiq 2022 Sec 2.3.9 p.3922, citing Aslam and Shah 2015). [V in review; primary not read] = matches "still bad".
- Improved Central Load Balancer (Kaur and Sharma 2018, priority by VM speed / best VM) reduces response time and cost vs ACO (Shafiq 2022 Sec 2.3.x, CloudAnalyst era) [V in review] = same direction as speed-aware mct > aco.
- Shafiq Table: Hybridized ACO & Priority Bee Colony (Kumar and Prashar 2015, CloudAnalyst) -> high DC processing time; HACOBEE (Singh and Vivek 2016) -> unstable performance; Dynamic Novel Approach with ACO -> no performance testing. [V in review]
- Ant colony vs RR in CloudAnalyst: ~11 % better response time, ~38 % better processing time (Ragmani et al., 'A Performed Load Balancing Algorithm for Public Cloud Computing Using Ant Colony Optimization') [S search summary only: read before citing] = matches "better than rr".
- Lohumi 2023 Sec ACO: ACO papers there are VM placement / workflow (ETA-ACO, MrLBA), not per-request dispatch vs MCT. [V]
- Gap: no paper found that runs ACO against MCT / least-connections on per-request dispatch; ACO papers compare mostly with RR / FCFS / GA. Our own explanation (findings/lb_policy.md 'ACO parameters'): pheromone has ~nothing to learn, only beta matters, ACO -> MCT as beta -> inf.
- CHECKED 12-16 15:5x: neither cited review compares ACO with RR. Shafiq 2022: ACO (Sec 2.3.9) and RR (Sec 2.3.3, Table of improved RR: response / processing ms) are separate sections, no head-to-head; only qualitative "ACO slow response". Lohumi 2023 Table 2 (p.134523): ACO advantage "Efficient LB", disadvantage "Limited to only simulation, not yet implemented in real time cloud environment"; Table 4 (p.134525) = tick list of which metrics each work measures, no numbers. A numeric ACO vs RR needs a primary paper (Ragmani et al. [13]/[15] in Lohumi; ~11 % over RR claim [S, unread]).

## Braun 2001 vs our MCT result (added 2026-12-16 15:5x, VERIFIED 16:0x in docs/braun2001_eleven_heuristics.pdf; proposal cites BRAUN2001810 for MCT + Min-min)
- [V] Setting (Sec 2, p.815-816): static mapping, ETC (expected time to compute) known accurately before execution; 512 tasks x 16 machines; 12 cases = consistent / inconsistent / partially-consistent x high / low task x high / low machine heterogeneity; metric = makespan; 100 ETC matrices per case. Consistent = a faster machine is faster for every task.
- [V] Defs (Sec 3.2, p.817): OLB = next machine expected to be available, ignores execution time; MET = best execution time, ignores availability; MCT = min expected completion time, tasks one at a time in arbitrary order ("combine the benefits of OLB and MET"); Min-min = same rule but over all unmapped tasks each step.
- [V] Ranks (best..worst of 11): consistent (Sec 4.3, p.825-826): MCT 6th (high machine het) / 7th (low), OLB 10th, MET 11th (all tasks to one machine, order of magnitude worse). Inconsistent (Sec 4.4, p.827): MCT 5th, MET 6th, OLB 11th. Partially-consistent (Sec 4.5, p.829-830): MCT 5th, OLB 10th, MET 11th. => MCT beats OLB and MET in all 12 cases but sits mid-table: "MCT always performed around the median" (p.826); one task at a time -> no global view.
- [V] Heterogeneity (Sec 4.5, p.830): OLB does poorly at high machine heterogeneity because bad assignments cost more; at low machine heterogeneity the penalty is much lower.
- [V] Best: GA in all 12 cases (seeded from Min-min, improves it 5-10 %); Min-min within 12 % of the best and cheap (Sec 4.6, p.831). Metaheuristics SA / Tabu / GSA rank around or below MCT in many cases (e.g. consistent: SA 8th, Tabu 6-7th; inconsistent: SA / GSA 7-8th, Tabu 9-10th).
- Mapping to ours: OLB ~ speed-blind policies (rr / esce / throttled: next free site, ignore speed); MET ~ none of ours; MCT = our mct (online, predicted ETC); Min-min ~ our sim 'late binding SJF' (better mean, p99 2-3x worse: findings/lb_policy.md 'Can anything beat MCT?'); ACO not in Braun, but its metaheuristics (SA, Tabu) also fail to beat MCT in many cases = same pattern as our aco.
- MATCH: mct > speed-blind on heterogeneous real c1 (gpu / llvmpipe / cpu = close to CONSISTENT ETC), gap small on less heterogeneous c2 and on the identical-tier sim root = Braun's high vs low machine heterogeneity penalty for OLB.
- DIFFERENT: Braun is offline batch, perfect ETC, makespan; ours online open-loop, ETC error (median 8 %, p90 21 %), mean / p99 latency. Braun's 'better than MCT' winners (GA, Min-min) need the whole batch up front, which online dispatch does not have; our clairvoyant sim (-3 to -4 s) = value of Braun's perfect-ETC assumption.

## tfs-g0.2 repack of sim archives (added 2026-12-17 19:4x; storage decision, not a report claim)
- [measured, temp/2026-12-17_tfs_g02_trial/repack.log + size_before.txt / size_after.txt] 3243 archives repacked 0.1 -> 0.2, 0 FAIL, every entry byte-exact (sha256): sim/fig/scaleup/testbed 27.13 -> 20.96 GB (-22.8 %; 10 h N512 CSVs -20 to -22 %), sim/stat/_tfs 3.48 -> 3.23 GB (-7.4 %), stat copy -2.0 %; total 30.71 -> 24.27 GB. Pack time / RAM ~ same as 0.1 (5-file trial); column query 0.06 s vs 0.34 s (0.1) on a 10 h N512 output. 43 sampled CSVs == the sha256 site_axis.py stored at run time.
