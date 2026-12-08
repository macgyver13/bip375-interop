# Pinned cases

The regression set of interop cases. Each file is a case spec that `sp-interop interop
run` takes directly:

```sh
sp-interop interop run cases/pinned/bip375-coldcard-jade-two-way.yaml
```

Every case uses seed `0x5F3A91C2`, so a rerun builds the same PSBTs. Participants map to
providers (coldcard, jade, seedsigner, btclib), the resolver is the last participant,
receivers are spdk and btclib, and every installed judge votes.

`sp-interop interop promote REPORT CASE --name NAME` adds a case from a run (its shrunk
spec when a fuzz run found one).

TODO: the silent payment outputs use `recipient-a` / `recipient-b`, which are
pubkey-only, so receiver verdicts are `n/a`. Moving them to `rcpt-1` / `rcpt-2` would
make the receiver checks real.
