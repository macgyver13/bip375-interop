# Pinned v2 cases

Pinned cases converted from the old bip375 scenario catalog in `scenarios/` (M3 of
`docs/interop-v2-plan.md`). Regenerate with `python -m sp_interop.pinned scenarios/ cases/pinned/`
and edit `src/sp_interop/pinned.py`, not the YAML. Skipped scenarios and their reasons are in
[SKIPPED.md](SKIPPED.md).

Conversion rules:

- Case `id` is the old scenario name. Every case uses seed `0x5F3A91C2`.
- Signers become participants: backend maps to the provider id (coldcard, jade, seedsigner,
  btclib), `seed_id` is kept, and the resolver is the last participant.
- Coordinator is the old coordinator, else btclib. Finalizer and extractor are the old
  extractor, else spdk. Receivers are spdk and btclib, and judges are all.
- Inputs: `p2wpkh` stays, `p2tr` becomes `p2tr-keypath`, sighash is kept.
- Silent-payment outputs keep `recipient-a` / `recipient-b` as `recipient`. Those are pubkey-only,
  so receiver verdicts are `n/a`. Plain outputs are kept.
- Not carried over: `validators` (judges are all), `txid` / `vout` (the prevout backend supplies
  them), `expect_warning`, and `provenance`.

Expectations are from `expectations.yaml`. Installed providers on this machine: bip375-reference,
btclib, caravan, coldcard, embit, spdk, tx-verify. Not installed: jade, seedsigner, sparrow.

## Conversions

| Old scenario | Old expectation | v2 pinned case | v2 outcome |
|---|---|---|---|
| bip375-btclib-coldcard-jade-two-way | supported | [bip375-btclib-coldcard-jade-two-way.yaml](bip375-btclib-coldcard-jade-two-way.yaml) | not run: needs jade (not installed here) |
| bip375-btclib-coord-jade-single | supported | [bip375-btclib-coord-jade-single.yaml](bip375-btclib-coord-jade-single.yaml) | not run: needs jade (not installed here) |
| bip375-btclib-jade-two-way | supported | [bip375-btclib-jade-two-way.yaml](bip375-btclib-jade-two-way.yaml) | not run: needs jade (not installed here) |
| bip375-btclib-single-taproot | supported | [bip375-btclib-single-taproot.yaml](bip375-btclib-single-taproot.yaml) | invariant-violation at create (btclib): coordinator input 0 changed key origin; unmatched, exit 1; later hops skipped (run `20261021T030247Z-9b6162`) |
| bip375-btclib-single | supported | [bip375-btclib-single.yaml](bip375-btclib-single.yaml) | finding (known): caravan rejects the finalized PSBT at finalize (rule caravan-rejects-finalized-psbt); script valid; receivers n/a (run `20261021T030246Z-0a7d49`) |
| bip375-caravan-coldcard-jade-two-way | supported | [bip375-caravan-coldcard-jade-two-way.yaml](bip375-caravan-coldcard-jade-two-way.yaml) | not run: needs jade (not installed here) |
| bip375-caravan-coord-coldcard-jade | supported | [bip375-caravan-coord-coldcard-jade.yaml](bip375-caravan-coord-coldcard-jade.yaml) | not run: needs jade (not installed here) |
| bip375-coldcard-btclib-two-way | supported | [bip375-coldcard-btclib-two-way.yaml](bip375-coldcard-btclib-two-way.yaml) | invariant-violation at create (btclib): coordinator input 1 changed key origin; unmatched, exit 1; later hops skipped (run `20261021T030303Z-08c352`) |
| bip375-coldcard-jade-btclib-three-way | supported | [bip375-coldcard-jade-btclib-three-way.yaml](bip375-coldcard-jade-btclib-three-way.yaml) | not run: needs jade (not installed here) |
| bip375-coldcard-jade-three-way | supported | [bip375-coldcard-jade-three-way.yaml](bip375-coldcard-jade-three-way.yaml) | not run: needs jade (not installed here) |
| bip375-coldcard-jade-two-way-redundant-sign | supported | skipped: uses redundant_sign_round, which has no v2 equivalent yet | n/a |
| bip375-coldcard-jade-two-way-taproot-sighash-default | finding | [bip375-coldcard-jade-two-way-taproot-sighash-default.yaml](bip375-coldcard-jade-two-way-taproot-sighash-default.yaml) | not run: needs jade (not installed here) |
| bip375-coldcard-jade-two-way-taproot | supported | [bip375-coldcard-jade-two-way-taproot.yaml](bip375-coldcard-jade-two-way-taproot.yaml) | not run: needs jade (not installed here) |
| bip375-coldcard-jade-two-way | supported | [bip375-coldcard-jade-two-way.yaml](bip375-coldcard-jade-two-way.yaml) | not run: needs jade (not installed here) |
| bip375-coldcard-two-way | supported | [bip375-coldcard-two-way.yaml](bip375-coldcard-two-way.yaml) | finding (known): caravan rejects the finalized PSBT at finalize (rule caravan-rejects-finalized-psbt); script valid; receivers n/a (run `20261021T030248Z-3ae08d`) |
| bip375-jade-two-way | supported | [bip375-jade-two-way.yaml](bip375-jade-two-way.yaml) | not run: needs jade (not installed here) |
| bip375-seedsigner-coldcard-two-way | unsupported | [bip375-seedsigner-coldcard-two-way.yaml](bip375-seedsigner-coldcard-two-way.yaml) | not run: needs seedsigner (not installed here) |
| bip375-seedsigner-jade-two-way | unsupported | [bip375-seedsigner-jade-two-way.yaml](bip375-seedsigner-jade-two-way.yaml) | not run: needs jade (not installed here), needs seedsigner (not installed here) |
| bip375-seedsigner-single-taproot | supported | [bip375-seedsigner-single-taproot.yaml](bip375-seedsigner-single-taproot.yaml) | not run: needs seedsigner (not installed here) |
| bip375-seedsigner-single | supported | [bip375-seedsigner-single.yaml](bip375-seedsigner-single.yaml) | not run: needs seedsigner (not installed here) |
| bip375-sparrow-coord-coldcard-single | supported | [bip375-sparrow-coord-coldcard-single.yaml](bip375-sparrow-coord-coldcard-single.yaml) | not run: needs sparrow (not installed here) |
| bip375-spdk-coldcard-jade-two-way | supported | [bip375-spdk-coldcard-jade-two-way.yaml](bip375-spdk-coldcard-jade-two-way.yaml) | not run: needs jade (not installed here) |
| bip375-spdk-coord-coldcard-single | supported | [bip375-spdk-coord-coldcard-single.yaml](bip375-spdk-coord-coldcard-single.yaml) | finding (known): caravan rejects the finalized PSBT at btclib finalize (rule caravan-rejects-finalized-psbt); script valid; receivers n/a (run `20261021T030258Z-1ccb1c`) |
| bip375-three-way | unsupported | [bip375-three-way.yaml](bip375-three-way.yaml) | not run: needs jade (not installed here), needs seedsigner (not installed here) |
| bip376-coldcard-jade-sp-spend-to-p2tr | supported | skipped: M4: BIP-376 spend (sp-spend input); spendability is not a v2 hop yet | n/a |
| bip376-coldcard-jade-sp-spend-to-p2wpkh | supported | skipped: M4: BIP-376 spend (sp-spend input); spendability is not a v2 hop yet | n/a |
| bip376-coldcard-jade-sp-spend-to-sp | supported | skipped: M4: BIP-376 spend (sp-spend input); spendability is not a v2 hop yet | n/a |
| bip376-coldcard-sp-spend-single | supported | skipped: M4: BIP-376 spend (sp-spend input); spendability is not a v2 hop yet | n/a |
| bip376-jade-two-way-sp-spend-to-p2tr | supported | skipped: M4: BIP-376 spend (sp-spend input); spendability is not a v2 hop yet | n/a |
| bip376-jade-two-way-sp-spend-to-p2wpkh | supported | skipped: M4: BIP-376 spend (sp-spend input); spendability is not a v2 hop yet | n/a |
| bip376-jade-two-way-sp-spend-to-sp | supported | skipped: M4: BIP-376 spend (sp-spend input); spendability is not a v2 hop yet | n/a |
| bip376-seedsigner-coldcard-sp-spend-to-p2wpkh | supported | skipped: M4: BIP-376 spend (sp-spend input); spendability is not a v2 hop yet | n/a |
| bip376-seedsigner-jade-sp-spend-to-p2tr | supported | skipped: M4: BIP-376 spend (sp-spend input); spendability is not a v2 hop yet | n/a |
| bip376-seedsigner-jade-sp-spend-to-p2wpkh | supported | skipped: M4: BIP-376 spend (sp-spend input); spendability is not a v2 hop yet | n/a |
| bip376-seedsigner-jade-sp-spend-to-sp | unsupported | skipped: M4: BIP-376 spend (sp-spend input); spendability is not a v2 hop yet | n/a |
| bip376-seedsigner-sp-spend-single | supported | skipped: M4: BIP-376 spend (sp-spend input); spendability is not a v2 hop yet | n/a |
| frost-sp-reserved | unsupported | skipped: M6: the frost-sp suite is not on the v2 role engine yet | n/a |
| musig2-sp-coldcard-jade-two-way | supported | skipped: M6: the musig2-sp suite is not on the v2 role engine yet | n/a |
| musig2-sp-jade-derive-first-signet | needs-external-psbt | skipped: M6: the musig2-sp suite is not on the v2 role engine yet | n/a |
| musig2-sp-jade-derive-first-two-way | supported | skipped: M6: the musig2-sp suite is not on the v2 role engine yet | n/a |
| musig2-sp-signet-treasury | needs-external-psbt | skipped: M6: the musig2-sp suite is not on the v2 role engine yet | n/a |
| musig2-sp-three-way | needs-external-psbt | skipped: M6: the musig2-sp suite is not on the v2 role engine yet | n/a |

## Run outcomes

Five converted cases need only installed providers. They were run with
`sp_interop.cli --allow-dirty case run` on the offline prevout backend. The run ids are in the
table, and the artifacts are under `artifacts/v2/` at the repo root.

- Three cases end `script-valid` with one known judge split: Caravan rejects the finalized PSBT
  (rule `caravan-rejects-finalized-psbt`). Their old status was supported. The transaction result
  matches, but the case now reports a known finding because `judges: all` includes Caravan.
- Two cases with a btclib coordinator and a P2TR input fail at the create hop.
  `assert_created_inputs` raises "changed key origin" for that input
  (`src/bip375_interop/coordinator.py:129`). Their old status was supported, so these two miss the
  M3 "same or better" bar.
- Receiver verdicts are `n/a` in every converted case, so none of them checks receiver discovery.

## Deviations and TODOs

- TODO: fix the btclib P2TR create failure, which blocks `bip375-btclib-single-taproot` and
  `bip375-coldcard-btclib-two-way`. No finding rule was added, per the task.
- TODO: 18 converted cases need jade, seedsigner or sparrow and were not run here.
- TODO: `recipient-a` has no scan key. Moving the scannable cases to `rcpt-1` would make the
  receiver checks real, but it would change the old catalog's outputs, so it is left for a
  follow-up.
- No old scenario uses `merge_policy` or `verification` overrides. The only override skip is
  `bip375-coldcard-jade-two-way-redundant-sign` (`redundant_sign_round`).
