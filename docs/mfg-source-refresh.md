# MFG source refresh and build preparation

processlasso-linux keeps Universal MFG Unlocker source in the `vendor/mfg-unlocker`
Git submodule. The project records a specific submodule commit, and normal
installation and source preparation use that recorded snapshot without
advancing to upstream `HEAD`.

Run source preparation from the checkout with:

```sh
bash scripts/prepare-build.sh
```

It prepares the source at the commit recorded in the project. This is a source
checkout only: processlasso-linux does not compile the upstream project or
produce a DLL as part of source preparation.

To intentionally advance the submodule to the configured upstream's current
default-branch `HEAD`, run the explicit refresh command:

```sh
bash scripts/refresh-mfg-source.sh
```

Review and commit the resulting submodule change when a new source snapshot is
desired. Normal `install.sh`, `scripts/install-mfg.sh`, and
`scripts/prepare-build.sh` runs keep using the project-recorded commit.

## Refresh safety

The shared preparation helper verifies that `vendor/mfg-unlocker` is the
declared, tracked Git submodule and that it resolves to its own Git worktree.
Both pinned preparation and explicit refresh can initialize an empty,
uninitialized submodule directory. Files already present there prevent
initialization. The helper checks for tracked, staged, untracked, and ignored
changes before fetching and again before checkout; local changes stop either
mode without replacing them. A failed fetch stops the operation without
changing the current checkout. Pinned mode uses the recorded gitlink commit,
fetching that exact object only if it is not already available. Refresh mode
fetches the actual remote default-branch `HEAD`, then checks out the selected
commit detached and prints its full SHA.

## Source and runtime are separate

Refreshing the source does not compile it, download a new runtime, or replace
the installed DLL. The runtime downloader remains pinned to release v1.7.1 and
continues to verify that release independently. Source and runtime provenance
must not be treated as proof that the installed DLL was built from the refreshed
source. See [MFG integration](mfg.md) for runtime setup and launch behavior.
