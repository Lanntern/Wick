# Releasing

1. Write the notes in a new `docs/releases/vX.Y.Z.md` (the tag's name, e.g. `v0.3.0.md`). A published version's
   notes stay as they were: what's changed since goes into the next version's file. Bump `__version__` in
   `wick/__init__.py` and merge. Then start **Actions › Release › Run workflow** (on main): it checks the notes
   exist, tags main as `v<version>` and starts the build on that tag. (Pushing the tag yourself works too:
   `git tag v0.3.0 && git push origin v0.3.0`.)
2. The build attaches `Wick-setup.exe`, `Wick-windows.zip`, `Wick.mcpb`, the Mac `Wick-macos-arm64.dmg` and
   `Wick-macos-arm64.zip` (when the macOS job made them), each zip's `.files.json` and `SHA256SUMS.txt` to a
   **draft** release, with the notes from step 1. Check it and publish it. (The app's Install and Restart reads
   these: the installer for installed copies, and for the Windows zip and the Mac app only the files that changed,
   out of the zip, as the `.files.json` lists them. A release without them still gets the download page. Keep the
   file names, and keep each version's release: the next version's update reads which files it can delete from
   it.) (When GitHub has no Mac free, the Mac job is cancelled before it starts: the Release workflow
   waits for the build and has `mac-retry.yml` run that job again, once, which adds the disk image to the same
   draft. A build started by pushing the tag yourself gets the same retry from `mac-retry.yml` directly.)
3. Publishing runs `.github/workflows/package-managers.yml`:
   - **Scoop and Homebrew:** a pull request points `bucket/wick.json` and `Casks/wick.rb` at the new files
     (checksums from `SHA256SUMS.txt`). A pull request opened by a workflow starts no checks, so merge it as an
     admin, bypassing the required ones. Then `scoop update wick` and `brew upgrade wick` get it. (The repository
     needs Settings › Actions › General › **Allow GitHub Actions to create and approve pull requests** on.)
   - **winget:** a pull request with the new version is opened on
     [microsoft/winget-pkgs](https://github.com/microsoft/winget-pkgs); Microsoft's checks and a moderator merge
     it, usually within a day or two.

   If either fails, fix the cause and run the workflow by hand (Actions › package managers › Run workflow, with
   the tag).

## Scoop

The bucket is this repository (Scoop reads manifests from `bucket/`):

```
scoop bucket add wick https://github.com/Lanntern/Wick
scoop install wick
```

`scoop install wick` puts `wick` (the command line) on the PATH and a Start menu shortcut in "Scoop Apps".
Settings and History live in the user profile, not the app folder, so updates keep them.

If `main` requires pull requests for every change, allow `github-actions[bot]` to push, or the Scoop step fails
(the manifest can then be updated by hand: `python scripts/update_scoop.py 0.2.0 SHA256SUMS.txt`).

## winget: one-time setup

winget only updates packages it already has, so the first version is submitted by hand:

1. Fork [microsoft/winget-pkgs](https://github.com/microsoft/winget-pkgs) to the Lanntern account.
2. Submit the manifests in `packaging/winget/` (v0.1.0, with the release's real checksums). From Windows:
   ```
   winget validate packaging\winget
   winget install --manifest packaging\winget      # try it (needs "winget settings --enable LocalManifestFiles")
   wingetcreate submit packaging\winget
   ```
   (`wingetcreate` is Microsoft's tool: `winget install Microsoft.WingetCreate`. Its `submit` asks for a GitHub
   sign-in and opens the pull request.)
3. Once that pull request is merged, create a classic personal access token with the `public_repo` scope and add
   it to this repository as the Actions secret `WINGET_TOKEN` (Settings › Secrets and variables › Actions).
   Every later release then goes to winget automatically. Without the secret, the workflow skips winget and says
   so.

The manifests pass `/SOURCE=winget` to the installer, which leaves `installed-by.txt` next to `Wick.exe`; the
app then tells people to update with `winget upgrade Lanntern.Wick` instead of offering the download page
(Scoop installs are recognised from their folder layout). Installers before 0.2.0 ignore the switch, so it's
better to make 0.2.0 the first version submitted.

Unsigned installers are accepted, but Microsoft's automated checks run SmartScreen and Defender on them; a new,
unsigned app can be held for manual review.
