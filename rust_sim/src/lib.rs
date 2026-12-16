//! rust_sim: OBM offload simulator (spec kb/specs/rust-sim-v1/spec.md; base doc
//! kb/project/simulation/timing_model.md). One library + binaries `trace`, `sim` (ticket 04), `clients` (ticket 06, client overlay).

pub mod cli;
pub mod clients;
pub mod config;
pub mod csvio;
pub mod declog;
pub mod des;
pub mod engine;
pub mod models;
pub mod output;
pub mod pingpong;
pub mod policy;
pub mod seed;
pub mod seq;
pub mod trace;
