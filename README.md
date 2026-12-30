# Space Rings

A Windows disk-space analyzer: see what is filling a drive in an interactive ring chart, find the largest and oldest files, and clean up duplicates safely.

![Ring chart of a sample drive](docs/main.png)

![Largest files list for a sample drive](docs/files.png)

![What changed since an earlier scan](docs/changes.png)

![Cleanup suggestions](docs/cleanup.png)

*Screenshots show sample data.*

## New in 1.2.0

**Changes: what grew since last time**
- After each scan, Space Rings remembers the sizes of larger folders and files. **Changes** compares the current scan with any of the last 20 scans of the same place and lists what grew or shrank.
- It names the folder or file responsible instead of repeating every folder above it. Double-click a row to go there.
- Only scans with the same exclusions are compared. Folders under 1 MB, files under 10 MB and changes under 2 MB are not tracked.
- History stays on your PC, in your local app data folder. Turn it off in Settings, or use **Clear History** to remove it.

**Cleanup: space that is usually safe to clear**
- Suggests temporary files and crash dumps untouched for over 7 days, browser caches (Chrome, Edge, Brave, Vivaldi and Firefox), and setup files over 30 days old in Downloads. Old setup files are never ticked for you.
- Nothing happens until you confirm. Items move to the Recycle Bin, and each is checked again first, so anything used recently is kept. Browsers must be closed.
- Shows the size of Windows Update leftovers and the Recycle Bin, with buttons to open the Windows tools that clear them.
- Space is only freed once you empty the Recycle Bin.

## New in 1.1.0

- **Files window** (`Ctrl+F`): the largest files anywhere below the current folder, with name search (`backup`, `*.iso`), size and age filters, multi-select Recycle Bin deletion and CSV export.
- **File types tab:** how much space each file type uses. Double-click a type to list its files.
- **Rescan** (`F5`): scans again and returns to the folder you were viewing.
- **Right-click menus** in the chart and lists, plus Show in Folder and Copy Path.
- **Restart as administrator** button when a fast MFT scan needs it.
- **Faster duplicate scans:** same-size files are compared by their first 64 KB, and only read in full when those match.
- **Percentages** in the top list, and a start folder on the command line: `SpaceRings.exe "D:\Photos"`.

| Key | Action |
| --- | --- |
| `Ctrl+F` | Open the Files window |
| `F5` | Rescan |
| `Backspace` | Go up one folder |
| `Alt+Left` / `Alt+Right` | Back / forward |
| `Delete` | Move the selection to the Recycle Bin (asks first) |

## Audit fixes in 1.0.3 (2026-12-28)

**Safety**
- Deletion is refused when it could be permanent: on network and removable drives, or when `pywin32` is missing. Without `pywin32`, Send2Trash uses an older Windows API that can delete permanently without saying so.
- Shortcut creation no longer places file names inside a PowerShell script. A name containing a curly quote could previously run commands.
- Online-only cloud files (such as OneDrive) are never opened, so a hash scan cannot trigger mass downloads. They are left out of the totals and counted in the status bar.
- Deleting anything inside Windows or Program Files shows an extra warning.

**Correctness**
- "Add filter…" and "Configure filters…" no longer reopen their dialog forever.
- MFT mode works when Windows does not return a record for the root folder, instead of always falling back.
- OneDrive folders and compressed system files are no longer skipped as if they were links. Junctions and symbolic links still are.
- Hard links to the same data are no longer reported as recoverable duplicates.
- Very deep folder trees, paths over 260 characters and files dated before 1970 no longer cause failures.
- Filters accept `*.jpg`, spaces or semicolons between entries, and multi-part extensions such as `.tar.gz`. Duplicate filter names are rejected.
- Back/Forward keep their position after a deletion, and the top list refreshes after a cancelled duplicate scan.

**Interface and packaging**
- Verifying duplicates before deletion shows progress, can be cancelled, and no longer freezes the window.
- Large duplicate lists open and process faster.
- The EXE includes its window icon, and batch files use Windows line endings.

### Verification and remaining limits

GitHub Actions runs the full test suite on Windows for every push, including a real MFT scan of a scratch NTFS volume, a real Recycle Bin deletion and a real shortcut. It then builds the EXE, checks that it starts, and attaches it to the run as an artifact.

Not covered by automated tests: the Windows Properties dialog, the administrator prompt, real OneDrive folders, and very large drives. File sizes are logical sizes, so compressed, sparse and hard-linked files can add up to more than the space used on disk. Duplicate recovery numbers are estimates. MFT mode still reads metadata per file.

To run the tests locally after installing dependencies:
`py -m unittest discover -s tests -v`

## Main features

- Five-level nested rings chart with sectors proportional to file/folder size.
- Animated reveal, hover highlighting, filtered-size tooltips, click-to-drill navigation, center-disc go-up, and Back/Forward history.
- Drive and arbitrary-folder scanning.
- Size-sorted top list.
- Built-in filters for images, video, audio, documents, archives, and executables plus custom extension filters.
- Configurable small-sector cutoff (2 degrees by default).
- Dashed outer marker when a fifth-level folder contains deeper children.
- NTFS MFT/USN enumeration for Windows NTFS drive roots using `FSCTL_ENUM_USN_DATA`.
- Auto mode can fall back to native `os.scandir` enumeration when Windows denies raw-volume/MFT access.
- Duplicate scanning with either:
  - **Content hash:** BLAKE2b after size grouping.
  - **Fast metadata:** file name + size + nanosecond modified time where supported.
- Duplicate manager with multi-select Recycle Bin deletion and optional `.lnk` shortcut creation.
- Open, Properties, Recycle Bin deletion, exclusions, persistent settings, and custom filters.

## v1.0.3 audit/fix release

This release is a corrective pass over v1.0.2.

### MFT / disk scanning

- Corrected the 64-bit Win32 API declarations for `CreateFileW`, `DeviceIoControl`, `CloseHandle`, and `GetVolumeInformationW`.
- Corrected `INVALID_HANDLE_VALUE` handling so a failed volume open cannot be mistaken for a valid handle on 64-bit Windows.
- MFT enumeration now reports genuine Win32 errors instead of silently treating API failures as end-of-data.
- Added defensive handling for non-advancing MFT enumeration responses.
- Preserve the NTFS root MFT record (record 5) even when Windows reports it with an empty filename, preventing a false “root record not found” fallback.
- Reduced MFT peak memory use by removing the full-volume path cache and releasing FRN lookup tables before metadata resolution.
- MFT and Native scanning remain separate from duplicate detection; an MFT-to-Native fallback does not disable the duplicate pass.

> Note: MFT mode enumerates names/hierarchy through NTFS MFT/USN data, but file sizes still require per-file metadata resolution. It is not a raw `$MFT` parser like Everything and should not be described as identical in performance to Everything.

### Duplicate scanning

- Fixed cancellation so cancelling a duplicate scan always emits a terminal signal and allows its worker thread to exit.
- Cancellation is checked while hashing large files, not only between files.
- Zero-byte duplicate files are now included.
- Hash scans detect files that change while being read and skip them instead of accepting stale results.
- Unreadable or changed files are counted and reported in the final status.
- Fast metadata mode no longer truncates modified time to whole seconds.
- A completed duplicate scan with zero results is now remembered as a valid completed scan instead of being confused with “not scanned.”
- Disk scans and duplicate scans are prevented from running concurrently against different trees.
- Starting a new duplicate pass clears stale duplicate flags/results.

### Deletion safety and state

- Duplicate files are content-hashed again immediately before deletion, including candidates originally found by fast metadata mode.
- Size and modification snapshot changes block deletion rather than deleting a stale candidate.
- Recycle Bin handling now fails closed. If `Send2Trash` is unavailable, Space Rings refuses the delete instead of permanently calling `os.remove()` / `shutil.rmtree()`.
- Shortcut creation checks PowerShell's return status and reports failures.
- Normal deletion and duplicate deletion update the in-memory tree and totals immediately.
- Deleting the folder currently being viewed returns the UI to a surviving parent and removes deleted locations from navigation history.
- Any deletion invalidates old duplicate results so stale entries are never offered again.

### UI / performance / lifecycle

- Unfiltered chart size lookup is now O(1) using scanner-calculated directory totals.
- Filtered aggregate sizes are cached across repaints instead of recursively traversing the whole disk tree on every hover/animation frame.
- The top list shares the same aggregate-size cache.
- Filtered tooltips show filtered size rather than the unfiltered directory total.
- Hit testing follows the visible animated sector rather than the final hidden geometry.
- Worker threads are explicitly cleaned up after completion.
- Closing the application requests cancellation and waits for worker completion before destroying the window, preventing `QThread: Destroyed while thread is still running` crashes.
- PyInstaller is no longer installed every time `run_windows.bat` is used. Runtime and build dependencies are separated.

## Download

Get `SpaceRings.exe` from the [latest release](https://github.com/retrodroid32/SpaceRingsUtility/releases/latest). No installation or Python needed.

To publish a new version, update `VERSION` in `app.py` and `RELEASE_NOTES.md`, then publish a release on GitHub with a matching new tag such as `v1.2.0`. The tested EXE is attached automatically a few minutes later.

## Run from source

1. Install 64-bit Python 3.11 or 3.12 on Windows.
2. Extract the package.
3. Double-click `run_windows.bat`.

The launcher installs runtime dependencies only if they are missing.

## Build a standalone EXE

Double-click `build_windows.bat`.

The executable is created at:

`dist\SpaceRings.exe`

## MFT mode notes

MFT mode is available only for an **NTFS drive root**, for example `C:\`. It needs administrator rights, so right-click Space Rings and choose **Run as administrator**. Without them, **Auto** reports the MFT failure and safely falls back to the native scanner. Explicit **MFT** mode reports the error instead of silently switching engines.

For arbitrary subfolders, non-NTFS removable media, and network paths, use the native scanner.

## Safety

Space Rings sends deletions to the operating system Recycle Bin through `Send2Trash` and `pywin32`. There is intentionally no permanent-delete fallback. Duplicate deletion always leaves at least one member of a group and re-verifies content before removing selected copies.
