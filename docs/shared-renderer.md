# Shared renderer

A wrapped window is two programs. The **wrapper** has the PTY, and passes bytes between Kitty and
the shell. The **renderer**, one process per user, does everything about flowers for every window:
growing, wilting, compositing, the bee and its buzz. So Pillow, the scaled artwork and the audio
device are held once however many windows are open, and nothing that happens to a flower can hold
up or end the shell beside it.

## The split

| Responsibility                                    | Where                                                |
| ------------------------------------------------- | ---------------------------------------------------- |
| PTY, raw mode, child process, signals             | wrapper                                              |
| Queues to the shell and to Kitty                  | wrapper                                              |
| Output framing, graphics-upload arbiter           | wrapper                                              |
| Cursor reports, and planting anchors              | wrapper                                              |
| Focus reports, 30 s focus grace, typing           | wrapper                                              |
| DECTCEM caret ownership (`NativeCursorPolicy`)    | wrapper                                              |
| Multi-cursor tracking, suppression, state replies | wrapper                                              |
| OSC 7 cwd following                               | wrapper                                              |
| Viewport size (`TIOCGWINSZ`)                      | wrapper, sent with every tick                        |
| Screen resets (ED 2/3/22, RIS, alternate screen)  | wrapper, sent as an event                            |
| Frame timing (60 Hz focused, idle when not)       | wrapper                                              |
| Writing graphics to the terminal                  | wrapper, with bytes received from the renderer       |
| Flower lifecycle (`LayeredRuntime`), bee          | renderer, one per window                             |
| Extra-cursor flowers (`MultiCursorFlowers`)       | renderer, one per window                             |
| Compositing, PNG encoding, image ids              | renderer, one per window                             |
| Layer images, scaled to the size they are shown   | renderer, one copy per species and size              |
| Buzz synthesis (`Voice`)                          | renderer, one per window                             |
| Audio device                                      | renderer, **one** device mixing every window's voice |

The renderer never touches a terminal, and the wrapper never draws. The wrapper writes the
renderer's bytes through its `OutputArbiter`, so a child's graphics upload still holds them back.

## Anchors

A flower is not drawn at a position on the screen. It hangs on an **anchor**, an invisible 1×1
image planted where the cursor is, and is placed relative to it:

```
wrapper → Kitty    ESC _G a=T,f=32,s=1,v=1,i=70001,p=1,C=1,q=2;AAAAAA== ESC \   plant, cursor stays
                   ESC [?6n                                                    and ask where that was
renderer → Kitty   ESC _G a=T,f=100,i=74100,p=1,P=70001,Q=1,H=-2,V=-1,X=4,Y=9,…  the flower on it
```

Both go out in one write, so the anchor and the answer are about the same moment. From this follows:

- The program's cursor is never moved, and the position it saved with DECSC is never overwritten.
- Kitty carries an anchor with the text it was planted on, so a flower scrolls with its line.
- An anchor is deleted with the screen it is on, and takes its flower along.
- Kitty clips a flower at the window's edges; nothing here crops one.

The question is only asked when something could have moved the cursor (output from the child, focus,
a resize) and otherwise twice a second. The first 4 096 image ids of a window's range are its anchors.

## One tick

The wrapper asks for a frame and goes back to passing bytes; the frame is written when it arrives.
One is asked for at a time, so a slow frame makes the flower late and never the typing.

```
wrapper → renderer   {"t": "tick", "d": 0.0167, "cell": [12, 4],
                      "vp": [30, 100, 1600, 990], "drawing": true,
                      "cells": [[3, 9]], "anchors": [0.0],
                      "ev": [["move", 12, 4, 0.0, 70001, 0]]}
renderer → wrapper   {"wants": true, "shown": true, "say": []}  + 5 812 bytes of graphics
```

Between ticks the wrapper queues events rather than sending them: `move` on a cursor report (the
cell, where across it the flower roots, the anchor, and how many columns past the anchor the cell
is), `screen` when the child clears the screen or switches it, `wither` on focus loss, `caret_gone`
when the child has hidden the caret. Only the caret's own flower goes then: while there are other
cursors, the reports go on as `anchor`, which says where their flowers hang and nothing more. The renderer applies them in order before the frame. A frame asked for before a screen
reset is not written after it.

`wants` is whether something is still moving, so an unfocused window with a withering to show still
ticks. `shown` is whether a flower stands on the screen, which is when Kitty's own caret is hidden.
`say` carries the renderer's messages for this window (a missing sound extra) back to the wrapper,
which holds them until the terminal is given back.

Every message is two big-endian `u32` lengths, then a JSON header, then an opaque payload.

## Lifecycle

| Situation                                                                  | What happens                                                                                                                                                                                                                                   |
| -------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| First window opens                                                         | the shell starts at once; meanwhile the wrapper spawns the renderer, waits for its socket and says hello                                                                                                                                       |
| Later window opens                                                         | connects to the running renderer; nothing to load                                                                                                                                                                                              |
| Two windows open at once                                                   | the renderer holds an exclusive `flock`; the loser exits, both wrappers connect to the winner                                                                                                                                                  |
| Window closes                                                              | the wrapper deletes its image-id range (`a=d,d=R`) and hangs up                                                                                                                                                                                |
| Last window closes                                                         | the renderer exits after 60 s with no connections                                                                                                                                                                                              |
| Code, Python or artwork changes                                            | socket name carries a hash of the package source, the interpreter and every manifest's identity (inode, mtime, size; each asset build replaces `manifest.json`), so new windows start a new renderer; the old one exits once its windows close |
| Socket, lock or directory deleted under a running renderer (a tmp cleaner) | the renderer notices within a second and puts back what is missing; if another renderer has taken the lock by then, this one only finishes with the windows it has                                                                             |
| A window connects as the renderer exits idle                               | the connection fails, the wrapper spawns a new renderer, which waits up to 3 s for the old one's lock                                                                                                                                          |
| Renderer crashes, or takes 5 s over a frame                                | the wrapper deletes its image-id range and gives the caret back to Kitty, then looks for a renderer again after 1 s, 2 s, 4 s, up to a minute apart; the flower grows back when there is one                                                   |
| The shared renderer cannot be used                                         | the window starts a renderer of its own over a socket pair, which leaves with it                                                                                                                                                               |
| No renderer can be started at all                                          | the window has Kitty's own caret, and tries again as above                                                                                                                                                                                     |
| Renderer refuses a window (bad manifest)                                   | the window has Kitty's own caret for good, and says why once the shell has exited                                                                                                                                                              |
| One window's frame raises in the renderer                                  | that connection is dropped, as in a crash; the other windows are untouched                                                                                                                                                                     |

Socket: `$TMPDIR/flower-cursor-<uid>/<hash>.sock`, the directory created `0700`. The shared renderer
is not used if anyone else owns that directory, or if the socket's path is longer than 103 bytes
(macOS's `sun_path` limit). `FLOWER_CURSOR_DAEMON=off` gives every window a renderer of its own, and
a directory there moves the socket. Neither has a flag.

## Audio

| Situation                 | What happens                                 |
| ------------------------- | -------------------------------------------- |
| No bee audible anywhere   | no device                                    |
| One window's bee audible  | the renderer opens its one device, starts it |
| Two windows' bees audible | one device, the voices summed                |
| Every bee falls silent    | the device stops                             |
| Device memory             | ~35 MB once                                  |

`BeeBuzz` is given a channel of a shared `Mixer` as its device. The mixer's audio callback reads an
immutable tuple of active voices and never takes a lock, so stopping the device cannot deadlock
against it.

## Cost, measured

On an Apple M4 Max with Kitty 0.51.1, 18×38-pixel cells. "Before" is the design this one replaced, where each
window blended and resized its layers for every frame and typing waited for the frame.

| What                                                | Before   | Now     |
| --------------------------------------------------- | -------- | ------- |
| Typing delay added, one anemone (median)            | 10.1 ms  | 0.1 ms  |
| Typing delay added, one dahlia (median)             | 34–37 ms | 0.1 ms  |
| Frame, one anemone, cursor moving 30 times a second | 20.7 ms  | 7.4 ms  |
| Frame, one dahlia, cursor moving 30 times a second  | 64.0 ms  | 30.2 ms |
| Frame, twelve anemones, moving 10 times a second    | 77 ms    | 34 ms   |
| Idle poppy, renderer and wrapper, share of one core | 7.1%     | 6.7%    |

Frame figures are median CPU time in the renderer. An idle flower costs about what it did, because it still
sways at 60 Hz; the saving is while the cursor moves.

A wrapper is 25–31 MB resident whatever the flower. The renderer is 33 MB with the poppy and one window, 36 MB
with three, and about 35 MB more once it has opened the audio device.

## Not implemented

- `t=s` shared-memory transfer of raw RGBA. A frame Kitty never reads would leave its shared-memory object
  behind until reboot.
- A compiled wrapper, which would take its memory towards the 10 MB of the `login` process Kitty would
  otherwise run.
