# GA106 bring-up, memory lifetime, and measured allocation improvements

This series was developed and tested on an RTX 3060 12 GiB (GA106,
PCI ID `10de:2503`) passed through to a disposable Debian VM with a 256 MiB
BAR1 aperture and kernel `6.12.115+deb13.1-amd64`. It is not a claim of general
Ampere, desktop/display, mixed-GPU, or stock-UVM bridge parity.

The GA102/RTX 3080 follow-up is documented separately in
[ga102-allocation-clear.md](ga102-allocation-clear.md).

## Changes

- Rebind the GA10x BAR1 instance block and use the Ampere BAR1 PDB invalidate.
- Respect explicitly GPU-cacheable system allocations in the Rust UVM path,
  retaining their backing until checked TLB invalidation and L2 retirement.
  Uncertain teardown keeps potentially referenced pages and tables until reboot.
  The stock-UVM bridge remains conservative for system-memory caching.
- Clear GA102/GA106 allocations with a private synchronous SM86 channel. Published
  but unconfirmed work poisons admission; it never falls back to another engine.
  Internal contexts use this path only once the clear channel is ready.
- Clear large boot-time GR buffers with the original GSP memory-utility layout.
  Flushed nonzero sentinels and uncached readback check completion. Uncertain
  completion aborts bring-up while retaining the reservation.
- Read the VBIOS image-chain extent using the original parser semantics and
  carry the actual copied length through every FWSEC consumer.
- Refuse VRAM grants after uncertain teardown and when no clearing engine exists,
  even if heap facts survive a clean GPU shutdown.

## Evidence and measured scope

The JSON reports are historical component comparisons, with their own module
hashes and commit identifiers; those hashes do not identify the rebased PR module.
Original-driver instruction oracles use a separately supplied, SHA-pinned
580.178.04 binary. No proprietary executable or firmware is included.
The 512-byte clear payload is compiled from the included PTX source; its compiler,
source hash, and output hash are recorded in `ampere-clear-payload-validation.json`.

Observed on the development series, against stock 620.85.02 with its matching
userspace (candidate uses 580.178.04 firmware/userspace):

| Workload | Candidate | Stock 620 | Interpretation |
| --- | ---: | ---: | --- |
| 256 MiB allocation/free, balanced comparison | 1.01 ms | 2.40 ms | About 58% less time |
| Complete warm context lifecycle | 260.93 ms | 259.20 ms | About 0.7% more time |
| First use including module insertion and two context cycles | 2.94 s | 2.44 s | Candidate still slower |

The measured warm compute/transfer suite was close to parity; this does not imply
every workload is equivalent. Boot-buffer clearing and bounded ROM reading each
saved about 135 ms against the preceding candidate, in separate balanced tests.
The private clear-channel setup is included in the first-use measurement.
These are warm-device module reloads, not physical cold-boot measurements.

Full zero/poison checks, allocation boundary cases, CUDA vector/atomic/graph/VMM,
pinned transfers, managed memory, and two-process checks passed on the development
series. Concurrent 3- and 6-second GR kernels did not block allocation clearing.
GA106-only Rust UVM eagerly maps managed pages; these tests do not establish
replayable-fault behavior for mixed native/GSP GPUs or the stock-UVM bridge.

The missing-engine regression is tested with the actual extracted production
dispatch; restoring the old success return makes the test fail. A suspend/resume
exploit or data leak has not been demonstrated.

## Limitations

The runtime allocation-clear optimization is restricted to GA102 and GA106
using the non-GMC 580 ABI path. The gate does not pin the exact firmware release;
580.196.07 GSP-RM is not validated for the clear path on either chip.
The L2 retirement path is Ampere-scoped. Kept pages intentionally leak
until reboot when DMA retirement cannot be confirmed. Retirement can hold the node
lock through its timeout. Video GPU-cacheability overrides and UserPages caching
remain outside this series. No CE transfer/PCE-mapping performance gain is claimed.

The VBIOS extent change applies to all FWSEC-booted GSP families, but its hardware
validation covers GA106 and GA102 (see the follow-up report). NVGI/IFR-wrapped
PROMs, including A100 PCIe, now obtain their base from the IFR header as the original
does; that board path has offline
coverage but no hardware validation here. The parser deliberately refuses a
zero-length non-last image and an extent beyond the PROM window, where the
original can loop forever or read beyond the window. It also refuses IFR v3
flash-status-plus-4096 overflow instead of wrapping back into the PROM window.
BAR1 bind and L2 retirement reject PRI-error reads before testing busy bits; stock
passes those values through and can accept their clear low bits. These are
deliberate fail-closed deviations, covered by fault-injection tests.

Further performance changes are deferred. The final rebased revision's validation
and smoke-test results will be recorded in the pull request.

## Review hardening follow-up

The PRI-error and IFR-overflow fixes passed `tools/validate_all.sh`: 2,194 tests,
fmt/clippy, module/codegen audit, QEMU, IOMMU and empty-target live checks. The
previous optional strict-ledger, 620-header and GP106-oracle skips remain skips.
All 19 original ROM cases and the expanded 11-case L2 instruction oracle passed;
the new wrapped-directory Rust test is an intentional deviation from stock.
The BAR1 fixture exercises the actual extracted production method.

The final module passed GA106 CUDA smoke (including graph/VMM, managed memory
and two processes), five full 256 MiB zero/poison checks plus 20 dirty cycles,
and clean unload without new taint or blocked driver tasks. Module SHA-256:
`35bce8114a6a7665cc39c37a1ad1fc53e7f377c38f4d5bad29b5d6467e180911`.
GA102 was not rerun for this error-path hardening follow-up; its performance
results above belong to the preceding implementation.

## Retained DMA conflict accounting

Emergency abandonment now retains DMA ledger entries as well as their backing
pages and device references. Alias checks still see retained mappings and their
bounce-buffer synchronization requirements; normal lookup, mutation and teardown
cannot reuse or remove them, and DMA sync skips abandoned maps. Table growth
preserves this state. Conflicting alias DMA mappings and CPU atomics on pages
overlapping retained bounced mappings remain refused until reboot. This is a fix to
nvdriver's own allocation-lifetime invariant, not a stock performance claim.

Runtime abandonment takes one permanent module reference so unloading and
reloading cannot erase the retained-peer ledger. Recovery from this error path
requires reboot. Taking a reference cannot cancel module exit already in progress;
the ioctl and file-release paths hold their existing file/module references.
An abandonment first reached from remove inside module exit is a residual case:
the pin cannot stop that exit, and the ledger storage is released. This change
also applies to the older RM abandonment callers; the separate UVM CPU DMA ledger
(`uvm_dma_*`) is outside this change.

The regression fixture links the production Rust ledger and kernel exports to
the extracted C abandonment and physical-alias admission functions. It checks
coherent and bounced peers, conflict visibility, counters, cleanup and sync
exclusion, and
the one-time module pin. Unit tests cover table growth and collision backshift.
These are offline failure injections; no GPU fault was deliberately induced.

The final retention revision passed the full validation script: 2,196 tests,
fmt/clippy, module/codegen, QEMU, IOMMU and empty-target live checks, with the same
optional skips recorded above. The extracted sync-guard fixture also fails when
the abandoned-map guard is deliberately removed.

Fresh GA106 CUDA smoke, five full 256 MiB zero/poison checks and 20 dirty cycles
passed. Median allocation/free was 1.015 ms; clean unload and health checks passed.
Tested module SHA-256:
`0feb71be863783b8860964ec5f97cf824c27f222ffa882c8a37c58105fbfd6ed`.
This retention follow-up was not rerun on GA102; its earlier performance evidence
is unchanged.

## Failed-retirement mapping admission

A failed partial external-map cleanup can leave no interval in the VA-space
mapping ledger. The kept page tree now rejects new mappings directly, including
4 KiB/2 MiB writes, channel resources, semaphore pools, reflected scheduler pages,
managed prefetch and fault mappings. Cleanup still finds the tree and may retry
retirement. Even a successful retry does not reopen a kept tree for mappings;
that GPU VA space must be destroyed. This closes same-VA-space reuse after failed
retirement; retained backing was already pinned against cross-client reuse.

An extracted-production fixture injects TLB and L2 retirement failures, then
checks remap refusal and cleanup reachability, including after a successful retry.
The optional channel-resource missing-tree success contract is preserved. No
hardware failure was deliberately induced.

The shared guard also prevents fault-driven PTE writes into trees kept after an
unconfirmed channel stop, not only after failed retirement. If no accepting tree
remains, those replayable faults are cancelled. A semaphore-pool operation that
would map into a kept VA space fails for the file; channel-resource mapping into
that VA space is refused as well. Existing mappings remain retained.

After integrating upstream `31338120`, the complete gate passed with 2,199 tests,
fmt/clippy, module/codegen, QEMU, IOMMU and empty-target live checks (the same
optional skips). The guest feature-mask expectation was updated to include the
IMEX bit now advertised by upstream's profile-default change. Removing the kept
tree predicate makes the admission fixture fail.

The combined module passed fresh GA106 CUDA smoke, five full 256 MiB zero/poison
checks, 20 dirty cycles, clean unload and unchanged health checks. Median
allocation/free was 1.016 ms. Module SHA-256:
`71640d55b310bc79bc444a934af3553d6a9d46e329e002fee87e6ce48d7ce2ac`.
GA102 was not rerun for these review and integration changes.

## Multi-GPU failure cleanup and quarantine policy

External-map transactions now route backend failures through rollback and attempt
cleanup on every GPU changed by the request. A failed retirement keeps its own
mapping reservation; it does not skip cleanup on other GPUs. The first backend
error is preserved. Mock-backend tests cover overlap-retirement and map failures,
status failures, a rollback failure on the first GPU, cleanup of the second GPU,
and a later successful cleanup retry. No live multi-GPU fault was induced.

Allocation-wide quarantine remains intentional. All holders of that backing lose
new token-based mappings and CPU operations until reboot. Existing DMA mappings
stay retained, not revoked; their contents are not guaranteed while writes remain
unconfirmed. Unrelated allocations are not quarantined by this operation.
`rmapi::memory::release` flushes the object's GPU before release, which cannot
prove retirement on a different failed GPU. Preserving the token alone could
therefore allow a healthy-GPU free to release pages still writable by that GPU.
Safe narrower recovery needs allocation-level retention on every final-release
path and per-(allocation, GPU) DMA retention/coherence rules; it is future work.
This is deliberately stricter than 580.178.04's `uvm_ext_gpu_map_destroy`, which
checks L2 invalidation with a debug-only `UVM_ASSERT`, not a release-build recovery
protocol (`uvm_map_external.c:1280–1293`, `uvm_common.h:163–170`).

Validation of the rollback follow-up passed `tools/validate_all.sh`: 2,201 tests,
fmt/clippy, module/codegen, QEMU, IOMMU and live controls, with the same three
optional skips listed above. Fresh GA106 CUDA smoke, five full 256 MiB zero/poison
checks and 20 dirty cycles passed. Allocation/free median was 1.011 ms; clean
unload left health checks unchanged. The multi-GPU failure paths were tested
with mock backends, not induced hardware faults. GA102 was not rerun.
Module SHA-256:
`c5a41ddc68ec05283a37cc40c1318f1bbd8f75bb4fbc5d712c76337cc9a2b1b6`.
