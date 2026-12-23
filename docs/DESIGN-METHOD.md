# Design method: one-page briefs

This project uses the one-page design method from Stone Librande's talk "One-Page Designs" (GDC 2010).
The long notes stay where they are (README, SETUP_WITH_CLAUDE.md, the code). Other people see one page.

## The rules

1. **The long plan is the thinking file.** Readers get a one-page brief instead.
2. **Every brief uses the same template, in this order:**
   - Title: why the page exists, as a plain sentence.
   - `For: <named reader> · Date: YYYY-MM-DD · Status: Draft | Approved YYYY-MM-DD`
   - One main picture in the centre: a core-loop flowchart, a storyboard of 6 to 8 moments, a matrix, or a system map.
   - Call-outs around it, one line each: what the reader sees or does, Automatic or needs a person, a time target.
   - Small notes at the bottom.
   - One next action.
   - White space. No text block over 3 lines. Nothing smaller than the small notes. It fits one A4 landscape sheet.
3. **Pick the view for the reader:**

   | Reader | View |
   |---|---|
   | New non-technical user | Journey storyboard |
   | Developer | Matrix, plus a core-loop flowchart with every state |
   | Social post | Poster: title and picture only |

4. **Core loop first, matrix before details, time targets on the page.**
5. **Screens are layered too.** The first screen works at a glance: a headline, the main picture, one action.
   Detail goes below. No walls of text.

## The briefs in this repository

| File | Reader | Main picture |
|---|---|---|
| [briefs/first-run-journey.html](briefs/first-run-journey.html) | A non-technical person | Storyboard, 8 moments |
| [briefs/cleanup-loop.html](briefs/cleanup-loop.html) | Anyone deciding whether to trust the app | Core loop with the two yes gates |
| [briefs/safety-matrix.html](briefs/safety-matrix.html) | Developers | File category by action, yes, undo, check |

Each file is self-contained HTML: no scripts, no external fonts or images. Open it in a browser, or print it on
A4 landscape. PNG previews are in [briefs/preview/](briefs/preview/).

## Rule 5 in the app

The app's first screen shows free space on C in large type and one primary button. Before the first scan the button is
**Scan now** and the Claude card is hidden. After a scan, **Scan again** turns into a plain button and **Ask Claude**
becomes the primary one. After a review, the recycle button in Claude's card is the next step.

## Keeping a brief current

- Change the brief in the same pull request as the behaviour it describes.
- Times on the page are targets. Say so in the notes until someone measures them.
- A new file category or action gets a row in the safety matrix before it is merged.
- Set Status to `Approved YYYY-MM-DD` once the owner has read and accepted the page.
