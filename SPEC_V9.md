# Kiosk — v9 spec (stars, best of the year)

Extends `SPEC_V8.md`. Private to the owner: nothing here reaches the subscriber emails.

## Stars

- Table `favorites`, one row per article ever starred. Unstarring keeps the row, so the note and position survive a change of mind.
- Synced both ways with the Reader tag `READER_TAG_FAVORITE` (default `favorite`, the tag Reader's `F` shortcut applies).
  - Kiosk → Reader: saved locally first (`pending = 1`), then the tag is written in the background. Failures stay pending and are retried by the next sync.
  - Reader → Kiosk: hourly, and in the background when `/best` is opened (at most once a minute), so a star made in Reader can need a reload to show.
  - An article deleted in Reader keeps its star.
- Kiosk stores its own `starred_at`: every tag PATCH resets the `created` time of all the tags on a document.

## Where to star

1. Star button on each article in Editions, with a count per issue.
2. Best of → All printed: every article of the year by issue, for a one-pass review.
3. "Star this article" at the end of each EPUB article, opening `/star/{id}`, which stars at once and offers Undo. The link uses `BASE_URL`, or the address the e-reader last used for the Morning Papers feed when that is unset. Neither known: no link.

## Best of (`/best`)

- **Year** = local date of the issue the article was printed in; for articles never printed, the date starred. Only the latter can be moved to the year before. January opens on last year.
- **Order**: oldest read first. "Reorder" (drag or arrows) saves a manual order for the year; articles starred afterwards go last; "Back to oldest first" clears it.
- **Links**: the one stored in Reader, plus an optional "original link" field for articles saved from an archive site. Both are shown when set.
- Title, author, source and note are editable. Reader's values are read once, so edits are never overwritten. Bare domains given as author, and archive sites given as source, are dropped.
- **Copy for email** puts HTML and plain text on the clipboard. The Email view shows the same content.
