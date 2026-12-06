//! Toy model on top of the DES core: two players hit a ball back and forth.
//!
//! Event chain:  Hit(by A) --flight_ms--> Arrive(at B) --reaction_ms--> Hit(by B) --> ...
//! The rally ends after `max_hits` hits (the last ball arrives and nobody returns it).
//! Same shape as the real sim later: an event happens, the handler schedules what follows.

use crate::des::{Sim, Time};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Player {
    A,
    B,
}

impl Player {
    pub fn other(self) -> Player {
        match self {
            Player::A => Player::B,
            Player::B => Player::A,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Event {
    /// `by` hits the ball; `hit` counts hits from 1.
    Hit { by: Player, hit: u32 },
    /// the ball reaches `at`.
    Arrive { at: Player, hit: u32 },
}

pub struct PingPong {
    pub flight_ms: Time,
    pub reaction_ms: Time,
    pub max_hits: u32,
}

impl PingPong {
    /// Run one rally (A serves at t = 0); returns every event with its time.
    pub fn run(&self) -> Vec<(Time, Event)> {
        let mut sim = Sim::new();
        let mut log = vec![];
        sim.schedule(
            0,
            Event::Hit {
                by: Player::A,
                hit: 1,
            },
        );
        sim.run(Time::MAX, |s, ev| {
            log.push((s.now(), ev));
            match ev {
                Event::Hit { by, hit } => s.schedule(
                    self.flight_ms,
                    Event::Arrive {
                        at: by.other(),
                        hit,
                    },
                ),
                Event::Arrive { at, hit } if hit < self.max_hits => s.schedule(
                    self.reaction_ms,
                    Event::Hit {
                        by: at,
                        hit: hit + 1,
                    },
                ),
                Event::Arrive { .. } => {} // last ball: nobody returns it, the queue empties
            }
        });
        log
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use Event::*;
    use Player::*;

    #[test]
    fn short_rally_exact_timeline() {
        let log = PingPong {
            flight_ms: 400,
            reaction_ms: 100,
            max_hits: 2,
        }
        .run();
        assert_eq!(
            log,
            vec![
                (0, Hit { by: A, hit: 1 }),
                (400, Arrive { at: B, hit: 1 }),
                (500, Hit { by: B, hit: 2 }),
                (900, Arrive { at: A, hit: 2 }),
            ]
        );
    }

    #[test]
    fn rally_length_and_end_time() {
        let p = PingPong {
            flight_ms: 300,
            reaction_ms: 50,
            max_hits: 10,
        };
        let log = p.run();
        assert_eq!(log.len(), 20); // one Hit + one Arrive per hit
        // n hits: n flights + (n - 1) reactions
        assert_eq!(log.last().unwrap().0, 10 * 300 + 9 * 50);
        // hitters alternate A, B, A, ...
        let hitters: Vec<Player> = log
            .iter()
            .filter_map(|(_, e)| {
                if let Hit { by, .. } = e {
                    Some(*by)
                } else {
                    None
                }
            })
            .collect();
        assert!(hitters.windows(2).all(|w| w[0] != w[1]));
    }
}
