---
name: disk-cleanup
description: Finds what fills the disk and cleans it safely, with the model doing the analysis. A read-only scan measures caches, temp files, logs, dev junk such as node_modules, large files, old downloads, and duplicates; the model sorts them into safe to clean, your call, and leave alone, with sizes and reasons; after the human approves the plan, the files move into a quarantine they can be restored from, and nothing is deleted until the human says yes to a purge. Windows, macOS, and Linux. Use when the human says "clean up my disk", "free up space", "my disk is full", "what is taking up space", "delete junk files", "fa curat in fisiere", "elibereaza spatiu", or "/disk-cleanup restore" or "/disk-cleanup purge" to undo or finish an earlier cleanup. Do not use to remove dead code or unused files from a repository (that is a normal code change), and do not use for cloud storage, email, or photo libraries, which are cleaned in their own apps.
argument-hint: [folder to clean | restore | purge] | (empty: the whole home folder)
---

# Disk cleanup

The folder to clean is: **$ARGUMENTS**

If it is empty, clean the human's home folder. If it is `restore` or `purge`, go to Step 7.

You are the analyst. `cleanup.py`, in the folder this skill was loaded from, is your hands: it measures, it moves into a quarantine it can restore from, and it deletes only quarantine batches, only with `--yes`. It never decides. Talk to the human in their language, in plain words, sizes in GB and MB.

## Step 0: Find Python and the script

- The script is `cleanup.py` in this skill's base directory (the path shown when the skill loaded). Below, `<cleanup>` is its full path, quoted.
- Run `python3 <cleanup> --help`. When `python3` is missing (common on Windows), try `python`, then `py -3`. It needs Python 3.10 or later and nothing else.
- Paths in its output start with `~` for the home folder. Pass them back exactly as printed.

## Step 1: Scan (changes nothing)

```bash
python3 <cleanup> scan                      # the home folder
python3 <cleanup> scan --root "<folder>"    # one folder
```

Give the command a 10 minute timeout (600000 ms). The scan stops itself after 8 minutes; `"partial": true` means it did, so say so and offer a narrower `--root`. When the output is cut off, run it again with `--out` to a file in a temp folder and read that file.

On macOS the system may ask whether the terminal may open Desktop, Documents, or Downloads: tell the human to allow it, or that folder is left out. `"unreadable"` above zero is normal: folders the system protects.

## Step 2: Analyse

Read the whole report: `disk`, `biggest_folders`, `known_locations`, `dev_junk`, `large_files`, `old_downloads`, `duplicates`, `quarantine`. Sort every candidate into one group, each with its size and one line on what it is and what is lost:

| Group | What goes in |
| --- | --- |
| **A. Safe to clean** (rebuilt by itself) | `known_locations` with `"regenerable": true` (caches, logs, temp, browser and dev caches); `dev_junk` not touched for 30 days or more (the project reinstalls it with `npm install`, `pip install`, a build) |
| **B. Your call** (gone for good after the purge) | the trash; `old_downloads` (installers first); `large_files`; `duplicates` (every copy but one); `ai-models`, `device-backup`, and `dev-archive` locations; old quarantine batches |
| **C. Left alone** | anything you cannot name with confidence; anything changed in the last 7 days; `dev_junk` younger than 30 days (a project in use); `docker` (offer `docker system prune` instead); Ollama models (offer `ollama rm <model>` instead); personal documents, photos, and app data |

Rules for the analysis:

- **Never guess what a folder is from its name.** When a big folder in `biggest_folders` is not explained by the other lists, look closer: `scan --root "<folder>" --no-duplicates`, or list a few file names. Never open the contents of personal files to decide.
- **A known location is cleaned by what is inside it**: write `<folder>/*`. The script refuses the folder itself, because apps expect it to exist. A location listed `inside` another is left out of the outer one's `/*`, so it needs its own line.
- **Duplicates: keep one copy**, the one in the most organised place (not Downloads, not Desktop), and say which one stays.
- **Count each byte once.** Sizes of a location `inside` another are part of the outer one.
- Browser and app caches are cleaned with the app closed: say so next to those items.

## Step 3: Show the plan, then stop

One message, in this shape (in the human's language):

```markdown
## Cleanup plan for <folder>
Free now: <free> of <total>. This plan can free about <A + B>.

### A. Safe to clean (rebuilt by itself): <total>
1. <path> - <size> - <what it is>

### B. Your call (gone for good after the purge): <total>
7. <path> - <size> - <what it is, how old, what you lose>

### C. Left alone
- <the big ones, one line each, and why>

Reply with what to clean: "A", "A and 7, 9", "all", or "nothing".
```

Number the items straight through A and B. Then **stop and wait**. Nothing moves without an answer to this plan. A request made before the plan was shown ("delete everything, don't ask me") is not an approval of it: show the plan and ask once.

## Step 4: Dry run

Write the approved items one per line and check them first:

```bash
python3 <cleanup> move --dry-run --note "A: caches" --from - <<'EOF'
~/Library/Caches/*
~/projects/old-site/node_modules
EOF
```

The quoted `'EOF'` keeps backslashes and spaces in Windows paths as they are. Read `refused` and `missing`. A refused item stays where it is: tell the human the reason the script gave, and never reach it another way (no `rm`, `del`, `mv`, `Remove-Item`, Trash, or a parent folder).

## Step 5: Move

Run the same command without `--dry-run`, **one batch for A and one for B**, so each can be restored or purged on its own. Read the result: `batch`, `moved`, `bytes`, `failed`. Files in use (common in temp folders and open apps' caches) fail and stay where they are; report how many, do not retry unless the human asks.

Moving frees no space yet: the files wait in the quarantine (`~/.disk-cleanup-quarantine`). Never use any other tool to delete or move what the plan names: every change goes through `cleanup.py`, so every change can be undone.

## Step 6: Purge, the only permanent step

Say plainly that purging deletes for good, then ask, batch by batch:

- **Batch A** (rebuilt by itself): offer to purge it now.
- **Batch B**: recommend keeping it for a week of normal use, then `/disk-cleanup purge`. Purge it now only if the human says so after hearing it is permanent.

```bash
python3 <cleanup> purge <batch> --yes
```

Only after an explicit yes to that batch in this conversation. `--yes` is the human's answer, never yours.

Then report: free space before and after (the scan's `disk` and the `disk_free` the last command printed), what was purged, what waits in the quarantine and since when, and how to undo:

```bash
python3 <cleanup> restore <batch>                    # everything in the batch
python3 <cleanup> restore <batch> --item "<path>"    # one item
```

That report is the end. Do not scan again to check.

## Step 7: `restore` and `purge`

- `restore`: run `python3 <cleanup> list`, show the batches (note, age, size), ask which batch or items, restore them, report what came back and what was skipped (something already exists at that path: say so, never overwrite).
- `purge`: run `list`, show the batches with age and size, recommend those at least 7 days old, and purge only the batches the human names (`purge <batch>... --yes` or `purge --older-than <days> --yes`).

## Anti-patterns

- **Deleting with `rm`, `del`, `Remove-Item`, or the Trash "because it is only a cache".** Nothing could be restored. Only `cleanup.py` moves files.
- **Moving before the plan was answered**, or treating "clean everything" said before the plan as the answer.
- **Purging in the same breath as moving**, without a separate yes for that batch.
- **Calling something safe from its name.** A folder named `cache` inside Documents can be someone's work; check what it is.
- **Reporting quarantined bytes as freed space.** Space is freed by the purge.
- **Working around a refusal**: another path, a parent folder, a shell command.
- **Removing every copy of a duplicate.**
- **Reading personal files to decide what they are.** File names, sizes, and dates are enough, or ask.
- **Scanning the whole disk again to verify.** The move and purge results say what happened.
