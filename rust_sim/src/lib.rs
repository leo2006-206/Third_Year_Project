//! rust_sim: OBM offload simulator (spec kb/specs/rust-sim-v1/spec.md; base doc
//! kb/project/simulation/timing_model.md). One library + binaries `trace` (now), `sim`, `clients`.

pub mod config;
pub mod csvio;
pub mod des;
pub mod engine;
pub mod output;
pub mod pingpong;
pub mod seed;
pub mod trace;
