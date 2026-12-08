use std::fs::File;
use std::io;
use std::path::Path;

use crate::mod_feature::{CacheIndex, CachePolicy, PolicyCache};
use crate::mod_load_balancer::TimesFeedback;
use crate::mod_load_balancer::config::{Config, Render};

/// Which of the two bins a segment went to (or was found in).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Bin {
    Lower,
    Upper,
}

impl std::fmt::Display for Bin {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            Bin::Lower => "lower",
            Bin::Upper => "upper",
        })
    }
}

/// Two caches (PolicyCache, both with the same policy: lru or lfu) split by cost: segments that cost less than `threshold_s` to make go to the
/// lower cache, the rest to the upper one. Cost = asset time + work time / render factor, in
/// seconds; the factor turns work on a slow renderer into gpu-equivalent work. Asset loading is
/// not divided: it does not depend on the renderer.
pub struct BinCache {
    lower_cache: PolicyCache,
    upper_cache: PolicyCache,
    threshold_s: f64,
}

impl BinCache {
    /// Errors: InvalidInput if `threshold_s` is not a positive number or both caches would use
    /// the same directory (each PolicyCache deletes files it evicts, so they must not share);
    /// or the I/O error from creating a cache directory.
    pub fn new(
        lower_path: impl AsRef<Path>,
        upper_path: impl AsRef<Path>,
        lower_cap: usize,
        upper_cap: usize,
        threshold_s: f64,
        policy: CachePolicy,
    ) -> io::Result<Self> {
        if !(threshold_s.is_finite() && threshold_s > 0.0) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                format!("bin threshold must be a positive number of seconds, got {threshold_s}"),
            ));
        }
        if lower_path.as_ref() == upper_path.as_ref() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "lower and upper bin caches need different directories",
            ));
        }
        Ok(Self {
            lower_cache: PolicyCache::new(lower_path, lower_cap, policy)?,
            upper_cache: PolicyCache::new(upper_path, upper_cap, policy)?,
            threshold_s,
        })
    }

    /// [Honest] Eviction policy of both bins.
    pub fn policy(&self) -> CachePolicy {
        self.lower_cache.policy()
    }

    /// Cost in seconds of making this segment again, in gpu-equivalent time.
    pub fn cost_s(feedback: &TimesFeedback, site_config: &Config) -> f64 {
        const CPU_FACTOR: f64 = 4.6;
        const LLVM_FACTOR: f64 = 1.33;
        const GPU_FACTOR: f64 = 1.0;

        let work_time = feedback.t_work as f64;

        let work_cost = match site_config.render {
            Render::Cpu => work_time / CPU_FACTOR,
            Render::Llvmpipe => work_time / LLVM_FACTOR,
            Render::Gpu => work_time / GPU_FACTOR,
        };

        (work_cost + feedback.t_asset as f64) / 1000.0
    }

    /// Caches `buffer` in the bin its cost picks and returns that bin. Errors as
    /// `PolicyCache::add`; an AlreadyExists names the bin holding the key: "in upper bin" (same
    /// bin), or "in other bin, upper" when this copy's cost fell on the other side of the
    /// threshold. Two concurrent misses can still both add, one per bin: harmless, as `get`
    /// returns either copy and LRU evicts the unused one.
    pub fn add(
        &self,
        feedback: &TimesFeedback,
        site_config: &Config,
        key: &str,
        buffer: &[u8],
    ) -> io::Result<Bin> {
        let bin = if Self::cost_s(feedback, site_config) >= self.threshold_s {
            Bin::Upper
        } else {
            Bin::Lower
        };
        let other = match bin {
            Bin::Lower => Bin::Upper,
            Bin::Upper => Bin::Lower,
        };
        if self.cache(other).contains_key(key) {
            return Err(io::Error::new(
                io::ErrorKind::AlreadyExists,
                format!("in other bin, {other}"),
            ));
        }
        match self.cache(bin).add(key, buffer) {
            Ok(()) => Ok(bin),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => Err(io::Error::new(
                io::ErrorKind::AlreadyExists,
                format!("in {bin} bin"),
            )),
            Err(e) => Err(e),
        }
    }

    fn cache(&self, bin: Bin) -> &PolicyCache {
        match bin {
            Bin::Lower => &self.lower_cache,
            Bin::Upper => &self.upper_cache,
        }
    }

    /// Opens the cached file for `key` from whichever bin holds it. None on a miss.
    pub fn get(&self, key: &str) -> Option<(File, usize)> {
        self.lower_cache
            .get(key)
            .or_else(|| self.upper_cache.get(key))
    }

    /// True if either bin holds `key`. A peek: not a use, no file opened.
    pub fn contains_key(&self, key: &str) -> bool {
        self.lower_cache.contains_key(key) || self.upper_cache.contains_key(key)
    }

    /// Bytes held by both bins.
    pub fn used(&self) -> usize {
        self.lower_cache.used() + self.upper_cache.used()
    }
}

/// `BinCache` without storage: two `CacheIndex` (keys, sizes, use counts) + the threshold. The
/// simulator (rust_sim) uses it so its bins evict exactly like the real ones; the caller gives
/// the cost (normally `BinCache::cost_s` on the simulated times). Same rules as `BinCache`:
/// bin chosen once at insert (cost >= threshold -> upper), a key never in both bins, `get`
/// tries the lower bin first.
pub struct BinIndex {
    lower: CacheIndex,
    upper: CacheIndex,
    threshold_s: f64,
}

impl BinIndex {
    /// Errors: InvalidInput if `threshold_s` is not a positive number (as `BinCache::new`).
    pub fn new(
        lower_cap: usize,
        upper_cap: usize,
        threshold_s: f64,
        policy: CachePolicy,
    ) -> io::Result<Self> {
        if !(threshold_s.is_finite() && threshold_s > 0.0) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                format!("bin threshold must be a positive number of seconds, got {threshold_s}"),
            ));
        }
        Ok(Self {
            lower: CacheIndex::new(lower_cap, policy),
            upper: CacheIndex::new(upper_cap, policy),
            threshold_s,
        })
    }

    pub fn policy(&self) -> CachePolicy {
        self.lower.policy()
    }

    pub fn threshold_s(&self) -> f64 {
        self.threshold_s
    }

    /// The bin a segment of this cost goes to.
    pub fn bin_for(&self, cost_s: f64) -> Bin {
        if cost_s >= self.threshold_s {
            Bin::Upper
        } else {
            Bin::Lower
        }
    }

    fn index(&mut self, bin: Bin) -> &mut CacheIndex {
        match bin {
            Bin::Lower => &mut self.lower,
            Bin::Upper => &mut self.upper,
        }
    }

    /// `BinCache::add` without storage: Ok((bin, evicted keys of that bin)). Errors as
    /// `BinCache::add`: AlreadyExists "in other bin, <bin>" (a peek, not a use) or
    /// "in <bin> bin" (a use); InvalidInput if bigger than the bin.
    pub fn add(&mut self, key: &str, size: usize, cost_s: f64) -> io::Result<(Bin, Vec<String>)> {
        let bin = self.bin_for(cost_s);
        let other = match bin {
            Bin::Lower => Bin::Upper,
            Bin::Upper => Bin::Lower,
        };
        if self.index(other).contains_key(key) {
            return Err(io::Error::new(
                io::ErrorKind::AlreadyExists,
                format!("in other bin, {other}"),
            ));
        }
        match self.index(bin).add(key, size) {
            Ok(victims) => Ok((bin, victims)),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => Err(io::Error::new(
                io::ErrorKind::AlreadyExists,
                format!("in {bin} bin"),
            )),
            Err(e) => Err(e),
        }
    }

    /// `BinCache::get` without storage: a use in the bin that holds `key` (lower tried first,
    /// each try one clock step of that bin). Some(bin) on a hit.
    pub fn get(&mut self, key: &str) -> Option<Bin> {
        if self.lower.use_key(key) {
            Some(Bin::Lower)
        } else if self.upper.use_key(key) {
            Some(Bin::Upper)
        } else {
            None
        }
    }

    /// Peek: not a use.
    pub fn contains_key(&self, key: &str) -> bool {
        self.lower.contains_key(key) || self.upper.contains_key(key)
    }

    /// The bin holding `key` (peek).
    pub fn bin_of(&self, key: &str) -> Option<Bin> {
        if self.lower.contains_key(key) {
            Some(Bin::Lower)
        } else if self.upper.contains_key(key) {
            Some(Bin::Upper)
        } else {
            None
        }
    }

    /// Bytes held by both bins.
    pub fn used(&self) -> usize {
        self.lower.used() + self.upper.used()
    }

    /// Bytes held by one bin.
    pub fn used_in(&self, bin: Bin) -> usize {
        match bin {
            Bin::Lower => self.lower.used(),
            Bin::Upper => self.upper.used(),
        }
    }
}

#[cfg(test)]
mod test {
    use super::*;
    use crate::mod_load_balancer::config::{Decode, Encode};
    use std::fs;
    use std::path::PathBuf;

    /// Tiny deterministic generator for the recorded sequences (no rand dependency).
    struct Lcg(u64);
    impl Lcg {
        fn next(&mut self, n: u64) -> u64 {
            self.0 = self
                .0
                .wrapping_mul(6364136223846793005)
                .wrapping_add(1442695040888963407);
            (self.0 >> 33) % n
        }
    }

    /// Guard (sim v2 ticket 02): BinIndex and the real BinCache, fed the same add / get
    /// sequence, give the same results (bin, error text, hit / miss) and hold the same keys in
    /// the same bins after every step, for both policies and gpu / cpu render costs.
    #[test]
    fn test_index_evicts_like_the_bin_cache() {
        for (policy, seed) in [
            (CachePolicy::Lru, 1),
            (CachePolicy::Lfu, 2),
            (CachePolicy::Lru, 3),
            (CachePolicy::Lfu, 4),
        ] {
            let dir = test_dir(&format!("guard_{policy}_{seed}"));
            let real = BinCache::new(dir.join("lo"), dir.join("hi"), 60, 40, 6.0, policy).unwrap();
            let mut idx = BinIndex::new(60, 40, 6.0, policy).unwrap();
            let mut rng = Lcg(seed);
            let (mut hits, mut evicting_adds, mut errors) = (0, 0, 0);
            for step in 0..3000 {
                let key = format!("k{}", rng.next(30));
                if rng.next(3) == 0 {
                    let got = real.get(&key).map(|(_, size)| size);
                    let bin = idx.get(&key);
                    assert_eq!(
                        got.is_some(),
                        bin.is_some(),
                        "{policy} step {step} get {key}"
                    );
                    hits += got.is_some() as u32;
                } else {
                    let big = rng.next(10) == 0;
                    let size = 1 + rng.next(if big { 45 } else { 12 }) as usize;
                    let fb = feedback(rng.next(4000) as i64, rng.next(9000) as i64);
                    let cfg = if rng.next(2) == 0 { GPU } else { CPU };
                    let r = real.add(&fb, &cfg, &key, &vec![0u8; size]);
                    let i = idx.add(&key, size, BinCache::cost_s(&fb, &cfg));
                    match (&r, &i) {
                        (Ok(b), Ok((bi, victims))) => {
                            assert_eq!(b, bi, "{policy} step {step} add {key}");
                            evicting_adds += !victims.is_empty() as u32;
                        }
                        (Err(e), Err(ei)) => {
                            assert_eq!(e.kind(), ei.kind(), "{policy} step {step} add {key}");
                            assert_eq!(e.to_string(), ei.to_string());
                            errors += 1;
                        }
                        _ => panic!("{policy} step {step} add {key}: real {r:?} index {i:?}"),
                    }
                }
                for k in 0..30 {
                    let k = format!("k{k}");
                    let real_bin = if real.lower_cache.contains_key(&k) {
                        Some(Bin::Lower)
                    } else if real.upper_cache.contains_key(&k) {
                        Some(Bin::Upper)
                    } else {
                        None
                    };
                    assert_eq!(real_bin, idx.bin_of(&k), "{policy} step {step} key {k}");
                }
                assert_eq!(real.used(), idx.used());
                assert_eq!(real.lower_cache.used(), idx.used_in(Bin::Lower));
            }
            // the sequence really exercised eviction, hits and both error kinds
            assert!(
                hits > 100 && evicting_adds > 100 && errors > 100,
                "{hits} {evicting_adds} {errors}"
            );
            let _ = fs::remove_dir_all(&dir);
        }
    }

    #[test]
    fn test_index_rejects_bad_threshold_and_routes_by_cost() {
        for bad in [0.0, -1.0, f64::NAN, f64::INFINITY] {
            assert!(BinIndex::new(10, 10, bad, CachePolicy::Lru).is_err());
        }
        let mut idx = BinIndex::new(100, 100, 6.0, CachePolicy::Lfu).unwrap();
        assert_eq!(idx.add("cheap", 4, 3.0).unwrap(), (Bin::Lower, vec![]));
        assert_eq!(idx.add("dear", 8, 6.0).unwrap(), (Bin::Upper, vec![])); // threshold -> upper
        assert_eq!(
            idx.add("cheap", 4, 7.0).unwrap_err().to_string(),
            "in other bin, lower"
        );
        assert_eq!(idx.get("dear"), Some(Bin::Upper));
        assert_eq!(idx.get("none"), None);
        assert_eq!((idx.used(), idx.used_in(Bin::Upper)), (12, 8));
        assert_eq!(idx.policy(), CachePolicy::Lfu);
    }

    fn test_dir(name: &str) -> PathBuf {
        std::env::temp_dir().join(format!("obm_bin_cache_{name}_{}", std::process::id()))
    }

    fn feedback(asset_ms: i64, work_ms: i64) -> TimesFeedback {
        TimesFeedback {
            t_asset: asset_ms,
            t_work: work_ms,
            ..Default::default()
        }
    }

    const GPU: Config = Config::new(Decode::Gpu, Render::Gpu, Encode::Cpu);
    const CPU: Config = Config::new(Decode::Cpu, Render::Cpu, Encode::Cpu);

    #[test]
    fn test_new_rejects_bad_input() {
        let dir = test_dir("bad");
        for bad in [0.0, -1.0, f64::NAN, f64::INFINITY] {
            let err = BinCache::new(
                dir.join("lo"),
                dir.join("hi"),
                10,
                10,
                bad,
                CachePolicy::Lru,
            )
            .err();
            assert_eq!(err.map(|e| e.kind()), Some(io::ErrorKind::InvalidInput));
        }
        let err = BinCache::new(
            dir.join("same"),
            dir.join("same"),
            10,
            10,
            6.0,
            CachePolicy::Lru,
        )
        .err();
        assert_eq!(err.map(|e| e.kind()), Some(io::ErrorKind::InvalidInput));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_policy_applies_to_both_bins() {
        let dir = test_dir("policy");
        for policy in [CachePolicy::Lru, CachePolicy::Lfu] {
            let cache = BinCache::new(dir.join("lo"), dir.join("hi"), 10, 10, 6.0, policy).unwrap();
            assert_eq!(cache.policy(), policy);
            assert_eq!(cache.lower_cache.policy(), policy);
            assert_eq!(cache.upper_cache.policy(), policy);
        }
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_cost_divides_work_not_asset() {
        // 2 s asset + 9.2 s cpu work = 2 + 9.2 / 4.6 = 4 s
        assert!((BinCache::cost_s(&feedback(2000, 9200), &CPU) - 4.0).abs() < 1e-9);
        assert!((BinCache::cost_s(&feedback(2000, 9200), &GPU) - 11.2).abs() < 1e-9);
    }

    #[test]
    fn test_routes_by_cost_and_gets_from_both() {
        let dir = test_dir("route");
        let cache = BinCache::new(
            dir.join("lo"),
            dir.join("hi"),
            100,
            100,
            6.0,
            CachePolicy::Lru,
        )
        .unwrap();

        let cheap = cache.add(&feedback(1000, 2000), &GPU, "cheap", &[1; 4]); // 3 s
        let dear = cache.add(&feedback(2000, 5000), &GPU, "dear", &[2; 8]); // 7 s

        assert_eq!(cheap.unwrap(), Bin::Lower);
        assert_eq!(dear.unwrap(), Bin::Upper);
        assert!(cache.lower_cache.contains_key("cheap"));
        assert!(cache.upper_cache.contains_key("dear"));
        assert_eq!(cache.get("cheap").unwrap().1, 4);
        assert_eq!(cache.get("dear").unwrap().1, 8);
        assert!(cache.get("none").is_none());
        assert_eq!(cache.used(), 12);
        fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn test_key_not_cached_in_both_bins() {
        let dir = test_dir("both");
        let cache = BinCache::new(
            dir.join("lo"),
            dir.join("hi"),
            100,
            100,
            6.0,
            CachePolicy::Lru,
        )
        .unwrap();

        let added = cache.add(&feedback(1000, 2000), &GPU, "a", &[0; 4]);
        assert_eq!(added.unwrap(), Bin::Lower);

        // would be upper: refused, naming the bin that holds it
        let err = cache
            .add(&feedback(2000, 5000), &GPU, "a", &[0; 4])
            .unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::AlreadyExists);
        assert_eq!(err.to_string(), "in other bin, lower");
        assert!(!cache.upper_cache.contains_key("a"));

        // same bin again: the plain duplicate, also named
        let err = cache
            .add(&feedback(1000, 2000), &GPU, "a", &[0; 4])
            .unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::AlreadyExists);
        assert_eq!(err.to_string(), "in lower bin");
        assert_eq!(cache.used(), 4);
        fs::remove_dir_all(&dir).unwrap();
    }
}
