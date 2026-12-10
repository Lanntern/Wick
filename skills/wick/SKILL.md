---
name: wick
description: Make a person's photos, videos, music or documents smaller, or find duplicates and caches to clean up, with Wick. Use when they ask to free disk space or shrink media files.
---

# Wick

Wick must be installed (see [llms.txt](../../llms.txt)). If the `wick` MCP server is connected, use its tools
instead of the command line: `plan_compression`, then `compress_planned_files` once the person agrees.

1. Look first; this changes nothing:

   ```bash
   wick scan "D:\Photos" --json
   ```

2. Tell the person what would be saved, and ask before going on.
3. Compress (originals go to the Recycle Bin / Trash):

   ```bash
   wick run "D:\Photos" -y
   ```

4. If they want it back:

   ```bash
   wick history
   wick undo 20261104-123011-023
   ```

Only use folders the person named. Never empty the Recycle Bin / Trash for them, and don't pass
`--allow-delete` unless they ask for exactly that. Clean Up (duplicates, caches,
apps) is done in the app or through the MCP server's `find_cleanup`, which only lists.
