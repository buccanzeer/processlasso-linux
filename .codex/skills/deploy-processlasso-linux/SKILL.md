---
name: deploy-processlasso-linux
description: Verify, install, and update the shared processlasso-linux package from its source checkout when the user requests deployment.
---

# Deploy processlasso-linux

The shared runtime uses one managed package for the Rust daemon, Qt desktop, and launchers. Use
`bash install-shared.sh` from the source checkout as an ordinary account. On the two-account
workstation with an existing Steam handoff, follow `docs/workstation-shared-cutover.md` instead.

1. Check the source checkout and branch. Preserve unrelated work. Run the Python suite with
   offscreen Qt, run the Rust suite with Cargo's locked dependencies, and run `git diff --check`.
2. If there is a pending transaction or retained recovery debt, follow the installer diagnostic
   and `docs/shared-runtime.md`. Let active games finish before a live update.
3. Run the applicable installer from the terminal with interactive sudo. Update through the
   managed installer so package digests and recovery state stay consistent.
4. Run the matching installer's `--verify` operation. Check both accounts after a workstation
   update and report which desktop, socket, and game launch checks were actually run.
