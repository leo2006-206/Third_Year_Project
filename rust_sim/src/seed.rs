//! Seeds (D153 Q11, story 13-14): one master seed -> named child seeds
//! child = hash(master, stream name); per-request KEYED draws: the generator for
//! (stream, key) is ChaCha8 seeded with the child seed, ChaCha stream = key. So request i
//! gets the same draws whatever the policy did before it (common random numbers).

use rand_chacha::ChaCha8Rng;
use rand_core::SeedableRng;
use std::collections::BTreeMap;

/// Every named random stream of the sim (written to the output header).
pub const STREAMS: [&str; 7] = ["asset", "work", "u", "body", "lb", "client", "rtt"];

/// FNV-1a 64 over master seed bytes + name: stable across platforms and Rust versions.
pub fn child_seed(master: u64, name: &str) -> u64 {
    let mut h: u64 = 0xcbf2_9ce4_8422_2325;
    for b in master.to_le_bytes().iter().chain(name.as_bytes()) {
        h ^= *b as u64;
        h = h.wrapping_mul(0x0100_0000_01b3);
    }
    h
}

#[derive(Debug, Clone)]
pub struct Seeds {
    pub master: u64,
    pub children: BTreeMap<String, u64>,
}

impl Seeds {
    pub fn new(master: u64) -> Self {
        let children = STREAMS
            .iter()
            .map(|s| (s.to_string(), child_seed(master, s)))
            .collect();
        Seeds { master, children }
    }

    /// Generator for one (stream, key) pair, e.g. ("work", req_idx).
    pub fn keyed(&self, stream: &str, key: u64) -> ChaCha8Rng {
        let seed = *self
            .children
            .get(stream)
            .unwrap_or_else(|| panic!("unknown random stream '{stream}'"));
        let mut rng = ChaCha8Rng::seed_from_u64(seed);
        rng.set_stream(key);
        rng
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rand_core::Rng;

    #[test]
    fn keyed_draws_repeat_and_differ_by_key_and_stream() {
        let s = Seeds::new(7);
        let a = s.keyed("work", 3).next_u64();
        assert_eq!(a, Seeds::new(7).keyed("work", 3).next_u64());
        assert_ne!(a, s.keyed("work", 4).next_u64());
        assert_ne!(a, s.keyed("asset", 3).next_u64());
        assert_ne!(child_seed(7, "work"), child_seed(8, "work"));
    }
}
