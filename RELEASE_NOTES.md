Space Rings is a Windows disk-space analyzer with a five-level rings chart, file filters and duplicate-file management.

## Download
Download **SpaceRings.exe** below and run it. There is nothing to install, and Python is not needed. Requires 64-bit Windows 10 or 11.

- The EXE is not code-signed, so Windows SmartScreen may warn about an unknown publisher.
- For fast MFT scanning of an NTFS drive, right-click and choose **Run as administrator**. Without it, Auto mode uses the standard scanner.

## Fixed in this build
- Deletion is refused on network and removable drives, where it would be permanent.
- Shortcut creation can no longer run commands hidden in a file name.
- Duplicate scans skip online-only cloud files instead of downloading them.
- Filter dialogs no longer reopen endlessly.
- More reliable MFT scanning, and better handling of OneDrive folders, hard links, long paths and old file dates.
- Checking duplicates before deletion shows progress and can be cancelled.

See the README for the full list and known limits.
