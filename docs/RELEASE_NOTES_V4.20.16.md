# Local Agent 4.20.16

## Changes

Mac control transport adds bounded network retry coordination, diagnostic classification, maintenance of Git pack files and guarded recovery of a disposable published control cache. Work checkouts and durable execution history remain protected. Recovery fails closed for ambiguous state, pending publication or uncertain ownership.

The release candidate also updates shared Linux command execution and Git transport, Termux packaging and latency diagnostics, and optional Chat Bridge source tooling. Historical one-off rollout operators retain their original provenance fences; they are not general-purpose upgrade mechanisms. Use the supported installation and independent update procedures for the selected platform.

## Qualification scope

The full source suite, macOS smoke tests, isolated Linux core and Raspberry Pi adapter tests on ARM64, and Termux source tests on-device have passed for the reviewed runtime. Subsequent changes were limited to regression fixtures and these notes. A separate Debian x86-64 native release check remains unverified. These results do not certify every installation or live browser workflow.

Source publication alone does not update any installation. Preserve the previous working release and verify a fresh harmless Git roundtrip after an independently controlled update. New installations require their own native service, STOP and recovery acceptance. See [platform support](SUPPORT.md), [quality tooling](QUALITY_TOOLING.md) and [release signing](RELEASE_SIGNING.md).
