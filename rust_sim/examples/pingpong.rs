//! Step-1 toy: `cargo run -p rust_sim --example pingpong`.
use rust_sim::pingpong::PingPong;

fn main() {
    let rally = PingPong {
        flight_ms: 400,
        reaction_ms: 100,
        max_hits: 6,
    };
    for (t, ev) in rally.run() {
        println!("t = {t:5}  {ev:?}");
    }
}
