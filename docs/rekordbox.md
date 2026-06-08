# rekordbox: tag mapping + manual workflow

selecta does **not** automate rekordbox — it has no headless import API on any
OS. The pipeline ends at tagged files on disk; importing them is a manual,
one-time-configured step.

## Tag field mapping (the contract)

Each feature is written into the field rekordbox reads and exposes as a sortable
column, in the correct container per format:

| Feature | mp3 (ID3v2.4) | flac/ogg (Vorbis) | m4a (MP4 atom) | rekordbox column |
|---|---|---|---|---|
| BPM | `TBPM` | `BPM` | `tmpo` | BPM |
| Key (Camelot) | `TKEY` | `INITIALKEY` | `----:com.apple.iTunes:initialkey` | Key |
| Comment (key + Camelot + energy) | `COMM` | `COMMENT` | `©cmt` | Comments |
| Genre | `TCON` | `GENRE` | `©gen` | Genre |
| Grouping (mood + source playlist) | `GRP1` | `GROUPING` | `©grp` | Grouping |

**Design choice:** the **Camelot code** (e.g. `8A`) goes in the key field so the
rekordbox Key column sorts harmonically. The musical key and energy travel in
the comment (`Key Am | Camelot 8A | Energy 7`). Energy has no native rekordbox
field, which is why it rides in Comments; mood has none either, so it rides in
Grouping alongside the source playlist name.

`.wav` has no tag container, so WAV is transcoded to FLAC on ingest (default on).

## One-time rekordbox setup (so it trusts your tags)

1. Open **rekordbox → Preferences**.
2. **Advanced → Analysis**: set key detection to **read from file tags** (or
   disable rekordbox's own key analysis) so it doesn't overwrite your Camelot.
3. Optionally enable reading BPM from tags rather than re-detecting.

## Import workflow

1. Get the tagged library folder onto the rekordbox machine (shared folder,
   Syncthing, or an external SSD — your choice; selecta doesn't sync it).
2. In rekordbox, **import the folder** (drag it into Collection).
3. Select the tracks → right-click → **Reload Tags**. This pulls in the BPM,
   Key/Camelot, Genre, Comments (energy), and Grouping (mood + playlist) that
   selecta wrote.
4. Sort/filter by Key for harmonic mixing, by Comments for energy, by Grouping
   for mood/crate.

Re-running selecta and re-importing is safe: tagging is idempotent and replaces
only the mapped fields, leaving your cues/beatgrids and other metadata intact.
