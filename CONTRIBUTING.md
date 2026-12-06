# Contributing

## Portable changes

Start portable fixes from `main` on a task branch. Verify the change, then
squash the task branch into `main`. Keep commits focused on behavior that can be
shared across installations.

## Machine-specific changes

Use `local-runtime` only for changes required by the current machine, based on
the current `main`. Keep local diagnostics and investigation evidence in the
project's external memory, not in tracked documentation or commit messages.
Before committing, check changed text and metadata for personal identifiers,
private paths, machine-specific output, and real profile or session IDs. Use
portable paths and placeholders in general documentation.

## Reproducible MFG source

MFG source preparation uses the submodule commit recorded in the project. The shared
installer builds the Rust daemon and the game launcher fetches the pinned MFG release when needed. To intentionally advance it, run
`bash scripts/refresh-mfg-source.sh`, review the gitlink change, and commit that
change only when the newer snapshot is wanted. Do not make ordinary install or
prepare commands advance upstream source automatically.
