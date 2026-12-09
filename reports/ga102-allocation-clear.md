# GA102 allocation clearing

The GA106 clear path now also accepts GA102 (Ampere implementation 2), with the
same non-GMC gate. This does not pin the exact firmware release. GA100 and other implementations remain excluded. The
SM86 payload, grid, synchronization, timeout, quarantine and retirement logic are
unchanged. This shared predicate enables both native allocation clearing and
boot-time GR-buffer clearing. It is not a general Ampere performance claim.

## Hardware result

Observed on one bare-metal RTX 3080 10 GiB LHR (`10de:2216`), with 16 GiB BAR1
covering all VRAM, kernel `7.3.6-arch1-2`, and Rust 1.100.0. Candidate firmware and
userspace are 580.178.04; stock uses 620.85.02 with matching userspace. These are
whole-stack comparisons, not an isolated kernel-driver comparison.

| Workload | Stock before | Candidate B1 | Candidate B2 | Stock after |
| --- | ---: | ---: | ---: | ---: |
| 256 MiB allocation + free, median of 7 | 2.309 ms | 0.577 ms | 0.574 ms | 2.304 ms |
| Allocate + dirty + synchronize + free, 20-cycle mean | 4.231 ms | 0.976 ms | 0.978 ms | 4.231 ms |

Allocation/free takes about 75% less time; complete dirty cycles take about 77%
less time. Stock's first allocation/free sample in each run was faster (0.378 and
0.336 ms versus candidate 0.605 and 0.583 ms); the medians describe repeated use,
not a win on every allocation. Pre-scrubbed stock memory is a possible explanation,
not an observed mechanism. Each isolated allocation was read back in full, checked for zero under
the candidate, poisoned, synchronized and read back in full again. The dirty-cycle
phase has no CPU verification pauses in which background scrubbing could hide.
The preceding PR revision, with the GA102 gate disabled, took 38.086 ms for
allocation/free and 38.194 ms per dirty cycle on the same card. Its CPU BAR1 clear
is replaced by the already-validated private SM86 channel.

Order was stock A1, preceding PR, candidate B1, candidate B2, stock A2. B1 and B2
are separate processes on one candidate module load, not independent cold boots.
The reported allocation measurements follow context setup and exclude first-use
channel construction. No GA102 startup or full-context-lifecycle gain is claimed.
Both allocation phases pin their process to CPU 2. All results are warm-device
reloads. Raw samples and module hashes are in
[ga102-allocation-clear.json](ga102-allocation-clear.json).

A separate warm 14-case suite ran stock/candidate/stock, seven samples per case.
GEMM, VRAM and PCIe transfer medians were within 0.7% of the mean of the two stock
medians. This is a limited repeatability check, not proof of universal parity.
Small eager launches remained about 9% slower (3.876 vs 3.552 us/op), graph replay
about 11% slower (2.038 vs 1.836 us/op), and the repeated clean 1 MiB allocation/free
microbenchmark about 13% slower (2.934 vs 2.600 us/op). The clean microbenchmark
never dirties its allocations; it is distinct from the large dirty-buffer test.
There is no across-the-board speedup claim.

## Correctness and validation

- Full validation script passed on the implementation: 2,192 unit tests, fmt,
  clippy, module/codegen audit, QEMU, IOMMU and empty-target live checks. Optional
  strict parity ledger, 620-header and GP106 oracle checks retained their reported
  skips. Desktop-kernel builds passed module/codegen gates, followed by an
  empty-target live check that left the stock GPU binding unchanged.
- CUDA vector/D2D/events, atomics, pinned async transfers, eager managed memory,
  graph, VMM and two-process smoke checks passed under both preceding PR and
  candidate. These do not establish replayable-fault behavior.
- Full zero/poison checks passed at 256 MiB and 256 MiB + 16 bytes, including the
  tail; the latter used two verified allocations and 20 dirty cycles.
- A 68-block, 1,024-thread-per-block kernel verified six seconds of execution per
  block while another process performed three verified 16 MiB allocation cycles.
  That allocation process finished in 0.314 s while the worker was still running.
  This establishes overlap for this workload, not arbitrary preemption behavior.
- NVENC/NVDEC H.264 smoke passed (four encoded and decoded frames). Clean unload,
  stock-driver reinitialization, stock CUDA/video smoke and display-manager
  recovery passed. There was no new kernel taint or blocked driver task.
  Desktop/display operation under nvdriver itself was not tested.
- The bounded ROM reader successfully read a 0x89800-byte GA102 image chain;
  boot-buffer clearing completed without sentinel failure. No separate GA102
  speed attribution is made for either boot change.

## Static support and limits

The original 580.178.04 closed binary was inspected offline, without tracing the
loaded stock driver. `_nv006052rm` selects chip index 43 for GA102 and 46 for GA106.
`_nv005912rm` binds both to `_nv040436rm`, which writes the doorbell at
`virtualRegPhysOffset + 0x30090`. `_nv005978rm` binds both offset getters to
`_nv030802rm`, returning 0xB80000 for a non-SR-IOV physical function. Thus both use
BAR0 0xBB0090. This is static evidence, not an instruction-emulation claim. The
open 580 source's GA100 doorbell implementation and TU102 offset getter agree.
Both chips use C7C0 and SM86; the grid-stride payload covers the allocation without
assuming the 3060's SM count. The scope fixture extracts the production predicate
and checks implementation, family, missing-profile and GMC exclusions.

The implementation was tested at base f49f6f2b plus the GA102 scope change and its
fixture. Subsequent changes in this follow-up are documentation, recorded results and a
fixture-name correction. Historical 3060 results remain in the original contribution report.
No cold boot, suspend/resume, other GA102 board, stock-UVM bridge, or mixed-GPU
validation is claimed. 580.196.07 GSP-RM is not validated for the clear path on
either chip; the predicate does not exclude that release. Existing retained-page and cacheability limitations still
apply. No PCE/LCE transfer gain is attributed to this change.
