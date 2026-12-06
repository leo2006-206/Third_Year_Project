//! rust_sim: OBM offload simulator (spec: kb/project/simulation/timing_model.md).
//! Step 1 (12-05): generic DES core (des.rs) + a ping-pong toy model (pingpong.rs).

mod des;
mod pingpong;

use pingpong::PingPong;

fn main() {
    let rally = PingPong {
        flight_ms: 400,
        reaction_ms: 100,
        max_hits: 6,
    };
    for (t, ev) in rally.run() {
        println!("t = {t:5} ms  {ev:?}");
    }
}
