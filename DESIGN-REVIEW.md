# Huddle UI — design review

What the v1 interface is today, and what stands between it and the Fireflies/Otter/Fathom league.

## What works

- One clear pipeline mental model: drop file → watch it become notes. Status chips are honest.
- The two-pane meeting page is the right skeleton (notes left, transcript right).
- Markdown-in-pCloud gives the app a second, file-based life outside the browser.

## What holds it back

| Problem | Today | The gap |
| --- | --- | --- |
| Navigation | Top pill nav, 5 links, no spatial memory | Fireflies/Every app in this class uses a **persistent left rail** — it is the home of the product, carries counts, and gives room for a global drop-zone and command palette |
| Player | Raw `<audio controls>` element | No waveform, no scrub, no speed, no sense of "this is the meeting, playable". The player is the emotional center of these apps |
| Speaker identity | Text label "Speaker 1" in a small green chip | Competitors give every speaker an **avatar/initials dot with a stable color**, making transcripts scannable at a glance |
| Transcript typography | 14px mono, one gray blob | Long meetings need readable 15–16px text, breathing room, dimmed timestamps, and a **karaoke-style active line** that follows playback |
| Loading states | A status chip changes text | No skeletons, no per-stage timeline. "Summarizing" with a spinner alone feels broken during 10-minute runs |
| Density & warmth | Generic gray cards on #fafafa | Cards all read the same; no hierarchy between "the answer" (summary) and "the material" (transcript) |
| Search/Ask | Bare inputs on white | No command palette, no citation chips, no follow-up affordances |
| Dark mode | None | Everyone in this space ships it; night meetings are real |
| Delight | None | No toasts, no empty-state personality, no hover affordances on transcript rows (clip scissors appear/disappear abruptly) |

## Verdict

The bones are right; the skin is missing. The redesign is mostly CSS + a handful of components (sidebar, player, speaker chips, skeletons, palette) — no architectural change is needed.
