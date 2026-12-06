//! Minimal discrete-event simulation (DES) core.
//!
//! The whole engine is: a clock (`now`) plus a priority queue of future events.
//! `run` repeatedly takes the EARLIEST event, moves the clock to its time and hands it
//! to the model's handler, which may schedule more events. Nothing happens between events.
//!
//! Ties (two events at the same time) are served in the order they were scheduled
//! (FIFO), so a run is fully deterministic.

use std::cmp::Ordering;
use std::collections::BinaryHeap;

/// Simulated time in MICROSECONDS (D158 Q10: co-location rescheduling and ~4 ms cache
/// hits must not build up ms rounding error).
pub type Time = u64;

/// One millisecond in `Time` units.
pub const MS: Time = 1_000;

/// Milliseconds (may be fractional) -> `Time`, rounded to the nearest microsecond.
pub fn from_ms(ms: f64) -> Time {
    (ms * MS as f64).round().max(0.0) as Time
}

/// `Time` -> milliseconds as f64.
pub fn to_ms(t: Time) -> f64 {
    t as f64 / MS as f64
}

/// One entry of the event queue: when, a tie-break counter, and the model's event.
struct Scheduled<E> {
    at: Time,
    seq: u64,
    event: E,
}

// BinaryHeap is a MAX-heap; reverse the order so the smallest (at, seq) pops first.
impl<E> Ord for Scheduled<E> {
    fn cmp(&self, other: &Self) -> Ordering {
        (other.at, other.seq).cmp(&(self.at, self.seq))
    }
}
impl<E> PartialOrd for Scheduled<E> {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}
impl<E> PartialEq for Scheduled<E> {
    fn eq(&self, other: &Self) -> bool {
        (self.at, self.seq) == (other.at, other.seq)
    }
}
impl<E> Eq for Scheduled<E> {}

/// The simulator: clock + future event list. `E` is the model's event type.
pub struct Sim<E> {
    now: Time,
    next_seq: u64,
    queue: BinaryHeap<Scheduled<E>>,
}

impl<E> Default for Sim<E> {
    fn default() -> Self {
        Self::new()
    }
}

impl<E> Sim<E> {
    pub fn new() -> Self {
        Sim {
            now: 0,
            next_seq: 0,
            queue: BinaryHeap::new(),
        }
    }

    /// Current simulated time.
    pub fn now(&self) -> Time {
        self.now
    }

    /// Number of events still waiting.
    pub fn pending(&self) -> usize {
        self.queue.len()
    }

    /// Schedule `event` to happen `delay` (microseconds) after now.
    pub fn schedule(&mut self, delay: Time, event: E) {
        self.schedule_at(self.now + delay, event);
    }

    /// Schedule `event` at absolute time `at` (must not be in the past).
    pub fn schedule_at(&mut self, at: Time, event: E) {
        assert!(
            at >= self.now,
            "cannot schedule in the past: at {at} < now {}",
            self.now
        );
        self.queue.push(Scheduled {
            at,
            seq: self.next_seq,
            event,
        });
        self.next_seq += 1;
    }

    /// Take the earliest event and advance the clock to it.
    pub fn pop(&mut self) -> Option<E> {
        let s = self.queue.pop()?;
        self.now = s.at;
        Some(s.event)
    }

    /// Handle at most ONE event (if the earliest is not later than `until`).
    /// Returns whether an event was handled. Lets a model own the loop.
    pub fn run_one<F: FnOnce(&mut Sim<E>, E)>(&mut self, until: Time, handle: F) -> bool {
        if self.queue.peek().is_some_and(|s| s.at <= until) {
            let ev = self.pop().expect("peeked");
            handle(self, ev);
            true
        } else {
            false
        }
    }

    /// Process events in time order until the queue is empty or the next event is
    /// later than `until`. Returns how many events were handled.
    pub fn run<F: FnMut(&mut Sim<E>, E)>(&mut self, until: Time, mut handle: F) -> usize {
        let mut n = 0;
        while self.queue.peek().is_some_and(|s| s.at <= until) {
            let ev = self.pop().expect("peeked");
            handle(self, ev);
            n += 1;
        }
        n
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pops_in_time_order_and_ties_fifo() {
        let mut sim = Sim::new();
        sim.schedule(30, "c");
        sim.schedule(10, "a");
        sim.schedule(30, "d"); // same time as "c", scheduled later -> after "c"
        sim.schedule(20, "b");
        let mut seen = vec![];
        sim.run(Time::MAX, |s, e| seen.push((s.now(), e)));
        assert_eq!(seen, vec![(10, "a"), (20, "b"), (30, "c"), (30, "d")]);
    }

    #[test]
    fn run_stops_at_until_and_keeps_the_rest() {
        let mut sim = Sim::new();
        sim.schedule(5, 1);
        sim.schedule(50, 2);
        assert_eq!(sim.run(10, |_, _| {}), 1);
        assert_eq!(sim.now(), 5);
        assert_eq!(sim.pending(), 1);
    }

    #[test]
    fn handler_can_schedule_follow_up_events() {
        // each event k < 3 schedules k + 1 one ms later
        let mut sim = Sim::new();
        sim.schedule(0, 0u32);
        let mut last = 0;
        sim.run(Time::MAX, |s, k| {
            last = k;
            if k < 3 {
                s.schedule(1, k + 1);
            }
        });
        assert_eq!((last, sim.now()), (3, 3));
    }

    #[test]
    #[should_panic(expected = "past")]
    fn scheduling_in_the_past_panics() {
        let mut sim = Sim::new();
        sim.schedule(10, ());
        sim.pop();
        sim.schedule_at(5, ());
    }
}
