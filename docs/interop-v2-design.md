# Interop v2 design (implementation spec for M0 to M4)

Companion to `docs/interop-v2-plan.md`. The plan says what and why; this file fixes the
interfaces every module is built against. Change an interface here first, then in code.

## Conventions

- New package `src/sp_interop/`, beside `src/bip375_interop/` (the old package stays
  untouched until M6 and may be imported from: `psbt_maps`, `engine`, `suites`,
  `verification`, `coordinator`, `test_seeds`, `worker`, `adapters`, `checkouts`,
  `preflight`, `artifacts`).
- Python 3.11, stdlib plus PyYAML. embit is available in the harness venv. No new pip
  dependencies without a note in this file.
- Frozen dataclasses for values, `InteropError` subclasses (`bip375_interop.errors`) for
  failures, `from __future__ import annotations`. Match the old package's style and
  comment density. No emojis. No em dashes, en dashes or ` -- ` as dashes anywhere
  (code, comments, docs, commit messages).
- Tests in `tests/v2/test_*.py`, pytest, no network, no emulators unless marked
  `@pytest.mark.device` (skipped by default via `tests/v2/conftest.py`). `pytest -q`
  from the repo root must stay green for both packages.
- Rust: every host cargo command uses `CARGO_TARGET_DIR="$HOME/work/rust-target"`.
  Binaries are found under that directory (reuse `adapters/spdk.py` lookup style).
- Commits: imperative one-line subject like the existing history ("Add ...", "Run ..."),
  optional body, no Co-Authored-By or AI attribution lines. Never push.

## Package layout

```
src/sp_interop/
  contract.py      envelope, ProviderClient, serve() helper for Python providers
  roles.py         Role enum and role <-> operation mapping
  manifest.py      ProviderManifest, Registry (providers/*.yaml + interop.yaml paths)
  case.py          CaseSpec (YAML <-> dataclass), canonical id
  recipients.py    receiver test wallets with private scan keys
  wallets.py       input key and address derivation for participant seeds
  legacy.py        CaseSpec -> bip375_interop.models.Scenario, reuse of old checks
  prevouts.py      PrevoutBackend, OfflineBackend, RegtestBackend
  hops.py          run_case(): the hop engine
  spend.py         BIP-376: sp_tweak recomputed from a send, and the spend PSBT builder
  judges.py        vote collection over judge providers
  findings.py      finding classes, rules file, exit code
  report.py        report JSON schema, writer, HTML renderer
  cli.py           `sp-interop` entry point
  providers/       one JSONL provider shim per implementation (python -m ...)
providers/         one manifest YAML per provider
cases/             pinned case specs (M3)
findings.yaml      finding rules (M3, seeded from expectations.yaml)
tests/v2/
```

`pyproject.toml` gains `sp-interop = "sp_interop.cli:main"` and the wheel includes
`src/sp_interop`.

## Provider contract (`contract.py`)

JSON lines over stdin/stdout, one persistent process per provider instance. Field names
match psbt-interop-lab `psbt-lab.adapter/0.2` so a later rename converges the two.

```
PROTOCOL = "sp-interop.provider/0.1"
request  = {"protocol", "id", "operation", "payload": {...}}
response = {"protocol", "id", "implementation": {"name", "version", "sourceRevision",
            "artifactDigest"}, "status": "ok"|"unsupported"|"rejected"|"crashed"|"timeout",
            "output": {...}            # when status == ok
            "error": {"class", "message"}}   # otherwise
```

Operations and payloads (PSBTs and transactions are canonical base64 / lowercase hex):

| operation | payload | output |
|---|---|---|
| `hello` | `{}` | `{"capabilities": {"operations", "roles", "psbtVersions": [2], "scriptTypes", "features"}}` |
| `reset` | `{"mnemonic", "network"}` | `{}` (load a seed, keep the process warm) |
| `sp-create` | `{"manifest": <coordinator manifest, see below>}` | `{"psbt"}` |
| `sp-contribute` / `sp-resolve` / `sp-sign` | `{"psbt", "commitment"}` | `{"psbt", "story"?}` |
| `sp-spend` | `{"psbt", "commitment"}` (BIP-376 input signing, M4) | `{"psbt"}` |
| `finalize` | `{"psbt"}` | `{"psbt"}` |
| `extract` | `{"psbt"}` | `{"tx"}` |
| `judge` | `{"psbt"?, "tx"?, "prevouts"?, "stage"}` | `{"verdict": "accept"\|"reject"\|"n/a", "reason"}` |
| `scan` | `{"tx", "prevouts": [{"txid","vout","amount_sat","script_pubkey"}], "recipients": [{"id","scan_sk","spend_pk","labels": [int]}]}` | `{"found": [{"recipient","vout","amount_sat","label"?}]}` |

`sp-resolve` with `"as": "coordinator"` in the payload asks a coordinator to resolve output scripts from the shares already present, without keys; without it, a signer resolves and signs its own inputs.

Script types: `p2wpkh`, `p2tr-keypath` (match psbt-lab names). Features (used by the
case generator's constraint filter): `global-share`, `per-input-share`, `co-owner`,
`sighash-default`, `label-recipient`, `bip376`, `multi-recipient`, `resolve-signs` (its
`sp-resolve` also signs its own inputs, as a participant; coordinators that resolve without
keys do not claim it).

`commitment` is `sp_interop.commitment.commitment(psbt)` of the created PSBT: a hash of
version, fallback locktime, outpoints, sequences, and each output's amount plus its SP
info (or script when it has none). It is stable from creation through resolve, which
the unsigned transaction is not. A signing provider answers `rejected` when the PSBT it
receives has a different commitment. Device shims check it host-side before handing the
PSBT to the device.

`ProviderClient(argv, cwd, env)`: `start()` sends `hello` and stores capabilities and
implementation; `call(operation, payload, timeout=180) -> Result(status, output, error,
implementation)`; `stop()`. Reuse the process-group start/stop and stderr draining logic
of `bip375_interop.worker.WorkerClient` (factor shared helpers out or copy the minimum).
A process that dies or times out yields `crashed` / `timeout`, never an exception.

`serve(handlers: Mapping[str, Callable[[dict], dict]], implementation: dict)`: the Python
side, used by every shim in `providers/`. Unknown operation -> `unsupported`. Handler
raising `ProviderRejected(cls, msg)` -> `rejected`; any other exception -> `crashed`.

## Roles (`roles.py`)

`Role`: `create`, `contribute`, `resolve`, `sign`, `finalize`, `extract`, `judge`,
`receive`, `spend`. Mapping: create -> `sp-create`, contribute -> `sp-contribute`,
resolve -> `sp-resolve`, sign -> `sp-sign`, spend -> `sp-spend`, receive -> `scan`, the
rest by name. A provider plays a role when `hello` lists the operation.

## Provider manifests (`manifest.py`, `providers/*.yaml`)

```yaml
id: coldcard                     # unique, lowercase kebab
name: Coldcard simulator
kind: device                     # device | library | app | validator | node
kit: false                       # baseline kit member
checkout: coldcard               # key in interop.yaml checkouts, or null
launch:
  python: harness                # harness (sys.executable) | btclib (<btclib>/.venv/bin/python)
  module: sp_interop.providers.coldcard
  # or argv: ["{rust_target}/release/spdk-cli", "serve"]
  env: {}
roles: [contribute, resolve, sign, spend]     # declared; must equal hello's roles
features: [per-input-share, co-owner, sighash-default, bip376]
```

Placeholders: `{repo}`, `{checkout}`, `{rust_target}`. Python providers always get
`PYTHONPATH=<repo>/src`. `Registry.load(repo, config)` reads all manifests, resolves
checkout paths from `interop.yaml`, and reports a provider as `installed` only when its
checkout (if any) exists, its launch target exists, and every `requires` path exists. A
`requires` path is relative to the checkout, or starts with `{repo}/` for a file in this
repo (sparrow's coordinator jar). A declared role missing from
`hello` is a `provider-error` finding, not a crash.

## Case spec (`case.py`)

```yaml
id: pairwise-1                    # optional; default "c-" + first 10 hex of canonical sha256
seed: 0x5f3a91c2
suite: bip375                    # bip375 | bip376 (M4)
network: regtest
participants:                    # signers; order is signer order
  - {name: coldcard-a, provider: coldcard, seed_id: test-a}
coordinator: btclib              # provider id for create (and coordinator resolve)
resolver: coldcard-a             # participant name, or "coordinator"
finalizer: spdk
extractor: spdk
receivers: [spdk, btclib]
judges: all                      # or a list of provider ids
contribution_mode: per-input     # per-input | global
inputs:
  - {owner: coldcard-a, type: p2wpkh, amount_sat: 100000, sighash: all}
outputs:
  - {type: silent-payment, recipient: rcpt-1, label: null, amount_sat: 99000}
  - {type: p2wpkh, amount_sat: 500}            # plain output to the fixed plain key
spend:                           # optional (M4): BIP-376 spend of the first received SP output
  provider: coldcard             # must claim the spend role and the bip376 feature
  outputs: [{type: p2wpkh, amount_sat: 98000}]
```

`CaseSpec.from_yaml/to_yaml/canonical()`; the canonical form sorts keys and drops `id`,
so the default id is stable. A case without `spend` has the same canonical form and id as
before. Validation errors are `ConfigurationError` with the field.

`spend` needs a silent payment output to a scannable recipient. Its outputs are plain
(`p2wpkh` or `p2tr`), because a spend cannot yet create silent payment outputs, and they
must total less than the smallest silent payment output (the fee). The provider's claim on
`spend` and `bip376` is checked against its manifest when the case runs.

Implementation notes from M0: input `type` is `p2wpkh` or `p2tr-keypath`; plain output
types are `p2wpkh` or `p2tr`; omitted fields default to suite `bip375`, resolver = last
participant, receivers `[]`, judges `all`, `per-input`, sighash `all`. Global mode needs
exactly one participant.

## Recipients and wallets

`recipients.py`: receiver wallets derived from published test mnemonics with BIP-352
paths, private keys are public test material:

- `rcpt-1`: mnemonic `test-c`, scan `m/352'/1'/0'/1'/0`, spend `m/352'/1'/0'/0'/0`
- `rcpt-2`: mnemonic `jade-single`, same paths
- labels: `label: m` uses the BIP-352 label tweak for `m` on that recipient

`Recipient(id, scan_sk, scan_pk, spend_pk)`, `recipient(id)`, `sp_info(id, label)`.
The legacy `recipient-a` / `recipient-b` (pubkeys only) stay valid outputs but no
receiver can scan them; a case using them gets receiver verdict `n/a`.

`wallets.py`: `input_key(seed_id, type, index)` and `input_script(...)` using the same
derivation as `bip375_interop.coordinator.prepare_manifest` (BIP84 / BIP86, coin type 1,
account 0, external chain, index = input position). Move nothing; call or mirror it.

## Coordinator manifest

The `sp-create` payload is the dict `bip375_interop.coordinator.prepare_manifest` builds
today (inputs with txid, vout, amount_sat, script_pubkey_hex, sequence, sighash_type,
derivations; recipients; fee rate), with two additions: each input's `txid`/`vout` come
from the prevout backend, and each input may carry `prev_tx_hex` (the parent
transaction). Existing coordinator helpers ignore unknown fields.

## Prevout backends (`prevouts.py`)

```python
@dataclass(frozen=True)
class Prevout: txid: str; vout: int; amount_sat: int; script_pubkey: bytes; parent_tx: bytes

class PrevoutBackend(Protocol):
    name: str                                       # "offline" | "regtest"
    def fund(self, spec: CaseSpec) -> tuple[Prevout, ...]: ...
    def settle(self, tx: bytes, prevouts) -> ChainVerdict: ...   # mempool, mined, reason
    def close(self) -> None: ...
```

Offline: one deterministic parent per case. Version 2, one input spending
`sha256(b"sp-interop" + case canonical bytes)` : 0 with an empty witness, one output per
case input paying that input's script and amount, locktime 0. Parent txid is real
(double sha256 of the non-witness serialization). `settle` returns
`ChainVerdict(mempool=None, mined=None, reason="offline")`.

Regtest: start `bitcoind` (path from `interop.yaml` key `bitcoind`, else env `BITCOIND`,
else error) with a temp datadir, `-regtest -fallbackfee=0.0002 -txindex`, random free
ports, one wallet, mine 101 blocks to a fixed key; `fund` sends each input's amount to
its address in one transaction and mines one block; `settle` runs `testmempoolaccept`,
`sendrawtransaction`, `generatetoaddress 1`. Uses `bitcoin-cli` next to `bitcoind` or
JSON-RPC over HTTP with the cookie (preferred: stdlib `urllib`).

## Hop engine (`hops.py`)

`run_case(spec, registry, backend, artifacts_dir, pool) -> CaseResult`. Hops in order:

1. `prevouts`: `backend.fund(spec)`.
2. `create`: coordinator `sp-create`. Invariants: `require_input_utxos`,
   `coordinator.assert_created_inputs`, intent binding (old
   `verification._verify_scenario_intent` via `legacy.scenario(spec)`), no signatures,
   witnesses or shares.
3. Signer hops from `suites.scenario_rounds(legacy.scenario(spec))`: round
   `contribute` -> `sp-contribute`, `resolve-sign` -> `sp-resolve` (the provider resolves
   and signs its own inputs), `sign` -> `sp-sign`. After each hop: strict
   `merge_psbts`, `engine._assert_phase_contract` (import the private helper; do not
   copy it), semantic diff written beside the snapshot.
4. `resolve` on the coordinator when it claims `resolve` (confirms resolution); invariant
   `coordinator.assert_resolution_preserves_signatures`.
5. `finalize` (finalizer), then `extract` (extractor) -> raw tx.
6. Final checks: `tx-verify` judge on the raw tx with prevouts (script verdict); each
   receiver `scan`; expected found set = every SP output with a scannable recipient;
   `backend.settle`.
7. BIP-376 spend (only when `spend` is set). The spent output is the lowest-vout output a
   receiver found. Its sp_tweak is recomputed from the send transaction, its prevouts and the
   recipient's scan and spend keys (`spend.py`), and must reproduce the output script, else the
   spend is `n/a`. The send transaction is the parent (offline) or the mined transaction
   (regtest). Spend hops follow on the same case with `phase: "spend"`: `spend-build`
   (the harness, role `create`, provider `harness`, builds the PSBT from the recipient's test
   seed: rcpt-1 is test-c, rcpt-2 is jade-single), `spend` (`sp-spend` on the spender, with
   the commitment checked and an additive merge), then `finalize` and `extract` with the
   case's finalizer and extractor. The extracted transaction is written as `spend.tx`. Judges
   vote on each PSBT stage as for the send. The spend is judged by tx-verify with its prevout
   and then `backend.settle`. A spender failure is a `spend-fail` attributed to the spender,
   an invalid spend transaction or mempool rejection is a `spend-fail` attributed to the
   extractor, and a missing or unrecomputable output is `n/a` with a reason.

After every PSBT-producing hop, `judges.collect(snapshot, stage)` asks every installed
provider claiming `judge` (or the case's list) and records votes. A provider error at a
hop records `provider-error` and stops the case (later hops `skipped`). An invariant
failure records `invariant-violation` naming the hop's provider and stops the case.

A contribute hop whose diff adds the script of a silent payment output has resolved early (a device holding every input's share can resolve and sign in one call): it is checked as `resolve-sign`, judged at stage `resolve`, and noted `resolved-early`. The coordinator's resolve then runs as a `confirm`, and that participant's sign hop is skipped as `signed while resolving early` once its owned inputs carry signatures.

Artifacts: `<artifacts_dir>/<case id>/NN-<role>-<provider>.psbt`, `.diff.json`,
`.votes.json`, `prevouts.json`, `final.tx`, `case.yaml`, `case.json` (the CaseResult).

Warm pool: `pool.get(provider_id)` returns a started `ProviderClient`, reused across
cases; `reset` with the participant's mnemonic before its first hop in each case.

## Findings (`findings.py`)

Classes: `judge-split`, `all-judges-reject`, `provider-error`, `invariant-violation`,
`consensus-reject`, `receiver-miss`, `spend-fail`. A `judge-split` is attributed to the
hop's provider. `Finding(cls, provider, role, hop, reason, case_id)`.
Rules file `findings.yaml`: `rules: [{id, class, provider (fnmatch), role, reason (regex),
status: known|upstream-reported|wontfix, reference, title, detail}]` (`title` and `detail`
optional: the plain-language name and sentence the report overview shows). Exit code: 0 when every finding
matches a rule, 1 when any does not or a rule's finding disappeared in a full run
(reported `FIXED`), 2 for setup failure (missing kit, bad spec).

## Report (`report.py`)

`schema: "sp-interop.report/1"`:

```
{schema, run_id, mode, mode_label, started, finished, backend, profile,
 checkouts: {name: {revision, dirty}},
 providers: {id: {installed, implementation, capabilities, kit}},
 cases: [{id, label, seed, spec, status: clean|finding|error,
          hops: [{n, role, operation, provider, status, artifact,
                  invariants: {ok, failures: [str]},
                  votes: [{judge, verdict, reason}]}],
          final: {script: {verdict, reason}, receivers: [{provider, found, expected, verdict, reason}],
                  mempool, mined, spend: {verdict: spent|spend-fail|n/a, reason, tx, mempool, mined}},
          findings: [{class, provider, role, hop, reason, rule}]}],
 coverage: {gaps: [{provider, reason, would_add?, roles?}]},   # would_add: pairwise case count
                                                               # (gate, fuzz); roles: vector tier
 summary: {cases, clean, known, unmatched, errors}, exit_code,
 overview: {...}}
```

`mode_label`: Single case (case), Project gate (pairwise) (gate), BIP-375 vectors
(vectors), Random fuzz (fuzz), Replay (replay). A case `label` is one line from its spec
(`btclib creates · coldcard resolves and signs · spdk finalizes and extracts · 1 input
→ 1 silent payment`, with `· <provider> spends` when a spend block exists) or, for vector
and workflow cases, `BIP-375 valid vector 7: <description>` and `Workflow 1 step 3: <step>`.

`overview` is built by `build_overview(report, rules)` for every mode and is what the HTML
header and the GUI read first:

```
overview: {
  verdict: explained | new,               # new when any finding has no rule
  cases: {total, clean, known, stopped, new},
      # one bucket per case: new if any unmatched finding; else stopped if status error;
      # else known if any finding; else clean
  ground_truth: {script_valid, script_total, found, found_expected, stopped, spent,
                 spend_attempted, mempool, mined, regtest_cases},
      # script_total: cases that reached a final tx check; found/found_expected: summed over
      # receivers with expected > 0; stopped: cases with no final tx; spend_*: from
      # final.spend (attempted when the verdict is not n/a); mempool/mined: true counts
  causes: [{key, status: new|known|upstream-reported|wontfix, stops_cases, title, detail,
            rule: str|null, cases: [case id], findings: int,
            where: [{provider, role, count}]}],
      # sorted new first, then by case count. key is the rule id when matched; else
      # class|dissenter|normalized reason, the dissenter being the judge in a "X rejects" or
      # "X accepts" reason and the provider otherwise. Normalized: the leading "<case>: "
      # stripped, digits after "input " or "output " replaced by N, truncated to 80.
      # title/detail come from the rule; a new cause is "<judge> rejects <provider> <role>
      # output" or "<provider> <class> at <role>", with the normalized reason as detail.
  grid: {roles: [create, contribute, resolve, sign, finalize, extract, spend],
         rows: [{provider, cells: [{role, kind: none|clean|known|stopped|new, count}]}]},
      # a row per provider that played a hop; kind none if it never played that role,
      # else the worst finding kind at that role (new > stopped > known > clean)
}
```

Written to `artifacts/v2/<run_id>/report.json` and `report.html` (self-contained, dark
egui palette: background #1B1B1B, panels #202020, borders #3C3C3C, text #DCDCDC,
muted #8C8C8C, selection #005C80, links #5AAAFF, warn #FF8F00). The GUI reads only the
JSON.

## CLI (`cli.py`)

`sp-interop [--config interop.yaml] [--allow-dirty] <command>`:

| command | milestone | what |
|---|---|---|
| `providers [--json]` | M0 | registry with installed state; with `--hello`, start each and show capabilities |
| `case run SPEC.yaml [--chain regtest] [--progress-json]` | M1 | one case, report |
| `vectors [--provider ID] [--vectors PATH]` | M2 | BIP-375 vector tier |
| `provider-check MANIFEST.yaml` | M2 | Level 0 for one provider |
| `gate --project ID [--budget 10m] [--chain regtest]` | M3 | pairwise rows for one provider |
| `init --kit` | M3 | fetch and build kit checkouts |
| `compare REPORT.json --published REPORT.json` | M3 | diff against a published matrix |
| `fuzz --seed S --budget T` / `replay REPORT CASE` / `promote REPORT CASE` | M4 | |

stdout: one JSON summary; stderr with `--progress-json`: one JSON event per hop and case
(`{"event": "hop"|"case"|"run", ...}`), like the old `check --progress-json`.
