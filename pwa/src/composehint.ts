// The compose box's grey hint: one line, picked at random each time the chat
// opens.
//
// To change the hints, edit COMPOSE_HINTS below, one line per hint; nothing
// else needs to change. The trailing "…" is one character (U+2026) after an
// ordinary space.
//
// The draw never repeats the hint this device showed last time: the last one
// is kept in local storage (main.ts renderChat) and left out of the next draw.

// app-voice dispatch prompts, ellipses spaced per Akash's spec.
// Nine, not ten: the one that named the board went with the split, because one
// code base now serves a deployment that has no board to send a telegram to.
// The other nine are word for word what they were.
export const COMPOSE_HINTS = [
  "Dispatch for HQ?",
  "Wire your orders …",
  "Carrier pigeon inbound …",
  "Balloon's up …",
  "Over the top …",
  "Sortie at dawn …",
  "From the trenches …",
  "Drop from the biplane …",
  "Signal the aerodrome …",
];

/** Where the last hint this device showed is kept. */
export const COMPOSE_HINT_KEY = "paratrooper_compose_hint";

/**
 * One hint at random, never `last` (the one shown the time before) unless it
 * is the only hint there is. `random` is Math.random's shape, for the tests.
 */
export function pickComposeHint(
  last: string | null,
  random: () => number = Math.random,
  hints: readonly string[] = COMPOSE_HINTS,
): string {
  const others = hints.filter((hint) => hint !== last);
  const pool = others.length > 0 ? others : hints;
  return pool[Math.min(pool.length - 1, Math.floor(random() * pool.length))];
}
