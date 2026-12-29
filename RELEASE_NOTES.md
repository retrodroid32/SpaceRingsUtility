**See what's filling your drive, then clean it up safely.**

Space Rings scans a drive or folder and draws it as an interactive ring chart. The bigger the slice, the more space it uses. Click a folder to look inside, and click the center to go back up.

## Features
- **Ring chart:** see five folder levels at once, with a size-sorted list alongside.
- **Fast NTFS scanning:** reads the drive's file index (MFT) when run as administrator, with a standard scanner for everything else.
- **Duplicate finder:** match files by content, or use a quicker check of name, size and date.
- **Safer cleanup:** duplicates are compared again just before deletion, and at least one copy is always kept. Deleted files go to the Recycle Bin.
- **Filters:** show only images, video, audio, documents, archives or programs, or create your own filter.

## Download
1. Download **SpaceRings.exe** under **Assets** below.
2. Run it. There is nothing to install.

Requires 64-bit Windows 10 or 11. The app is not code-signed, so Windows SmartScreen may warn about an unknown publisher. For the fastest scan of an NTFS drive, right-click the app and choose **Run as administrator**.

## What's fixed in 1.0.3
- Deletion is refused on network and removable drives, where it would be permanent.
- There is an extra warning before deleting anything inside Windows or Program Files.
- Online-only cloud files are skipped, so a duplicate scan does not download them.
- A specially crafted file name can no longer run commands when a shortcut is created.
- Filter windows no longer keep reopening.
- Hard links are no longer counted as duplicates.
- OneDrive folders, very long paths and files with old dates are handled better.
- Checking duplicates before deletion shows progress and can be cancelled.

## Good to know
Sizes shown are file sizes, which can differ from the space used on disk for compressed or hard-linked files. Online-only cloud files are not included in totals.
