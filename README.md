# Pants `--changed-dependents` Performance Reproduction — multi-resolve facsimile

A synthetic monorepo that reproduces the `pants --changed-dependents` performance
issue **and** is a *close facsimile* of a real ~65k-target enterprise monorepo —
specifically its **resolves** and the **cross-pollination** between them (shared
first-party code parametrized into several resolves).

**Related upstream discussion**: [pantsbuild/pants#23228](https://github.com/pantsbuild/pants/pull/23228)

## Why this exists (and how it differs from the original repro)

The original reproduction in this repo (git tags [`init`](../../tree/init) /
[`change`](../../tree/change)) was **500 packages × 100 trivial files = ~50k
independent `python_source` targets**, in a **single resolve**, with **zero
dependencies between targets**. That is enough to show that
`--changed-dependents` builds a full reverse dependency graph ("Map all targets
to their dependents") whose cost scales with the *total* target count rather than
the number of changed files.

But a fix validated only against that repo might **not** fix a real repo, because
the original repro is missing three things every large Pants repo actually has —
and which can each add cost to the reverse-graph build:

| Dimension | Original repro | Real monorepo | This facsimile |
|---|---|---|---|
| Resolves | 1 | 8 source resolves + tool/req resolves | **8 source resolves** |
| Cross-pollination (multi-resolve base addresses) | none | ~9,100 (~18% of base addrs, ~36% of instances) | **~9,500** |
| First-party dependency edges | 0 | dense (~3.4 imports/file, hubs w/ 900–3,400 dependents) | **~95k edges, hub w/ ~4,000 dependents** |

This repo adds all three. If your `--changed-dependents` fix makes *this* repo
fast, it will make the real repo fast — including any cost that lives *on top of*
the raw `python_source` count.

## Fidelity: facsimile vs. the real monorepo

Measured against the real repo (numbers as of calibration):

| Metric | Real monorepo | This facsimile |
|---|---|---|
| Total targets | 64,576 | ~66,800 |
| `python_source` | 31,174 | ~30,900 |
| `python_test` | 4,576 | ~4,200 |
| `resource` | 5,519 | ~5,900 |
| `file` (assets) | 17,821 | 18,000 |
| `python_requirement` | 1,051 | 1,040 |
| Base-address multiplicity | 82% ×1 / 9% ×2 / 9% ×3 / 0.2% ×4 | **82% / 9% / 9% / 0.4%** |
| Per-resolve source instances | nexus 8,272 · devops 6,919 · dbr16 6,564 · dp 5,879 · mlflow3 537 · ml 115 · itest 115 | 8,280 · 6,924 · 6,572 · 5,888 · 538 · 118 · 118 |
| Max reverse fan-in | ~3,381 (`nexus.tenant_api`) | ~4,000 (a shared core hub) |

The resolve names mirror the real ones (`altana-nexus`, `altana-devops`,
`altana-dbr16`, `altana-dp`, `altana-mlflow3`, `altana-ml`,
`altana-integration-test`, `python-default`), and the cross-pollination uses the
exact `__defaults__(**parametrize("<resolve>", resolve="<resolve>"))` idiom the
real repo uses, so target **addresses are structurally identical** (e.g.
`shared/grp0/core/hub0.py@parametrize=altana-dbr16`).

## Quick start

Requires Python 3.11+ and [`uv`](https://docs.astral.sh/uv/) (the generator is a
self-contained PEP-723 script; `uv` pulls in its one dependency, `click`).

```bash
# 1. materialize the ~66k-target repo (deterministic; ~5s, ~275 MB)
uv run generate.py --out big-repo --pants-version 2.33.0a0

cd big-repo

# 2. baseline: --changed-since WITHOUT dependents (fast)
pants --changed-since=HEAD~1 list

# 3. the slow path: --changed-dependents (builds the full reverse graph)
pants --changed-since=HEAD~1 --changed-dependents=transitive list
pants --changed-since=HEAD~1 --changed-dependents=direct list
```

> The generated repo pins `pants_version` (from `--pants-version`, default
> `2.31.0` to match the original repro). Set it to whatever you are validating —
> `2.33.0a0` matches the production repo these numbers came from.

## Measured behaviour

On an 8-CPU arm64 machine, Pants `2.33.0a0`, `--no-pantsd`, changing a single
line in a high-fan-in shared hub module:

| Command | Wall time | Notes |
|---|---|---|
| `--changed-since=HEAD` (no dependents) | **~19 s** | only identifies changed-file owners |
| `--changed-since=HEAD --changed-dependents=transitive list` | **~89 s** | full reverse graph built |
| `--changed-since=HEAD --changed-dependents=direct list` | **~87 s** | `direct` is **just as slow** — the full reverse graph is built regardless |

A **~4.7× slowdown**, and `direct` costs the same as `transitive` — the exact
pathology from the original repro, now reproduced with realistic resolves,
cross-pollination and edges. (For comparison, the real repo shows ~37 s → ~2m40s.)

The `--no-pantsd` flag is optional but makes runs reproducible; a warm `pantsd`
does not meaningfully change the `--changed-dependents` cost (the reverse-graph
build is not cached across file changes).

## Is multiple resolves *orders of magnitude* worse than a single resolve? No.

A natural worry: does having many resolves (with cross-pollination) make
`--changed-dependents` dramatically worse than the same codebase in one resolve,
in a way the original single-resolve repro would miss? Measured answer: **no — it
is ~1.3× worse, and that entire difference is just target count.**

`generate.py --single-resolve` emits a **control** repo: the *same* package /
file / edge structure collapsed into one resolve (no parametrization). Comparing
it head-to-head with the default multi-resolve output (same machine, Pants
`2.33.0a0`, `--no-pantsd`, one-line change to a shared hub):

| Repo | Resolves | Targets | `--changed-dependents` (transitive) | Time / target |
|---|---|---|---|---|
| `--single-resolve` | **1** | 52,309 | 69.2 s | **1.32 ms** |
| default @ `--scale 0.5` | 8 | 33,396 | 46.6 s | 1.40 ms |
| default (multi) | **8** | 66,847 | 89.3 s | **1.34 ms** |

- **Per-target cost is the same for 1 resolve and 8** (1.32 vs 1.34 ms — noise).
  The reverse-graph build is dominated by **node (target) count**, not by the
  number of resolves.
- **It's linear in target count.** Doubling the 8-resolve repo (33k → 67k)
  doubled the time (1.92×). No super-linear blow-up.
- **Resolves add cost only by inflating the target count.** Parametrizing a file
  into N resolves creates N copies; for a production-shaped repo that inflation is
  **1.28×** (66,847 vs 52,309 for the same codebase), and the time tracked it
  exactly (**1.29×**). A file lives in at most ~4 resolves, so even a pathological
  "everything ×4" repo stays ≤4× — the **same order of magnitude**.
- The multi-resolve repo even has **1.6× more dependency edges** (parametrized hub
  imports duplicate edges per variant), yet per-target cost barely moved —
  reinforcing that **node count**, not resolves or edges, is the bottleneck.

**Implication for a fix:** cutting the `O(total targets)` reverse-graph build
fixes the single- and multi-resolve cases equally; resolves are not a separate
super-linear axis. The value of this facsimile is a realistic *absolute-scale*
acceptance test plus this proof.

## The acceptance test

After a fix, on this repo:

- `--changed-dependents=transitive` / `=direct` should be **close to the
  `--changed-since` baseline** (it should not pay a cost proportional to total
  targets when only one file changed), **and**
- results must stay **correct**: changing the shared hub must still report all
  cross-resolve dependents (e.g. editing `shared/grp0/core/hub0.py` returns
  dependents in every resolve that group is parametrized into).

## Repository structure of the generated repo

```
big-repo/
  pants.toml                     # enable_resolves=true, 8 resolves
  3rdparty/python/BUILD.pants     # python_requirement targets (some parametrized x4)
  shared/grpN/                    # cross-pollinated tier — parametrized across 2–4 resolves
    core/hub*.py                  #   the mega-fan-in "core" imported group-wide
    pkgM/file*.py                 #   many packages, all multi-resolve
  nexus/  devops/  dbr16/  dp/    # single-resolve trees (biggest resolves)
  mlflow3/ ml/ integration_test/  # single-resolve trees (small resolves)
  default/                        # python-default tree
  generated/clientN/              # `file`/`resource` asset mass (like generated API clients)
  <resolve>/app/                  # pex_binary + docker_image roots (large closures)
```

Every source file imports 1–2 siblings plus 1–2 shared-tier core-hub modules
(matching its resolve), so the reverse graph is dense and the shared hubs
accumulate large fan-in.

## Tuning

`generate.py` is deterministic (seeded) and parameterized. The "altana profile"
defaults (resolve set, sizes, cross-pollination combos, fan-in) live as constants
at the top of the file.

```bash
uv run generate.py --out small --scale 0.1        # ~6.6k targets, fast iteration
uv run generate.py --out big-repo --scale 1.0     # ~66k targets (default)
uv run generate.py --out big-repo --no-assets     # drop the file/resource mass
uv run generate.py --out big-repo --pants-version 2.33.0a0
uv run generate.py --out control --single-resolve # 1-resolve control, same structure
```

`--scale` shrinks/grows the whole repo proportionally while preserving the
multiplicity distribution, per-resolve proportions and edge density.
`--single-resolve` collapses everything into `python-default` with the same
package/file/edge structure — the control used in "Is multiple resolves *orders
of magnitude* worse?" above.

## Notes / troubleshooting

- **Lockfiles are intentionally absent.** `list`, `dependents` and
  `--changed-dependents` build only the target graph and never read resolve
  lockfiles, so the repro is fully hermetic and needs no `generate-lockfiles`.
- **`missing filename in the diff` error.** If Pants' git-diff parser errors on
  `--changed-since`, your global git config sets mnemonic/no-prefix diffs. The
  generator already sets `diff.mnemonicPrefix=false` and `diff.noprefix=false`
  locally in the generated repo; if you re-`git init` it yourself, set those too.
- **`Invalid table name [...]`** when running inside another Pants repo's
  environment usually means `PANTS_CONFIG_FILES` is inherited; run from a clean
  shell (or `env -u PANTS_CONFIG_FILES pants ...`).

## How the original single-resolve repro was generated

See tags [`init`](../../tree/init) / [`change`](../../tree/change) and the
`main` branch. This branch supersedes it with the multi-resolve facsimile while
keeping the same reproduction story.
