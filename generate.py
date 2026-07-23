#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["click>=8.1"]
# ///
"""Generate a synthetic multi-resolve Pants monorepo.

This is a *close facsimile* of Altana's real monorepo target graph, built to
reproduce the ``pants --changed-dependents`` performance issue and — crucially —
to catch any performance problem that lives *on top of* the raw ``python_source``
count: the cost added by many resolves, cross-resolve "cross-pollination"
(shared first-party code parametrized into several resolves), and a dense
first-party dependency graph with high fan-in hub libraries.

The original reproduction (git tag ``init``/``change``) was 500 packages x 100
trivial files = ~50k independent ``python_source`` targets in a *single* resolve
with *zero* dependencies. That captures node count but nothing else. This
generator adds the three dimensions the real repo has and that repo lacked:

  1. Multiple resolves (``enable_resolves = true`` with 8 named resolves).
  2. Cross-pollination: a large shared tier (``shared/grpN/``) whose packages are
     parametrized across 2-4 resolves via the ``__defaults__(parametrize(...))``
     pattern the real repo uses. In the real repo ~36% of all target *instances*
     come from multi-resolve ("cross-pollinated") base addresses — the dimension
     the earlier single-resolve repro was missing entirely.
  3. Real dependency edges: every source imports siblings + a shared "core hub"
     module (matching its resolve). Each shared group's core hub is imported
     group-wide, so it accumulates a mega-fan-in in the reverse graph.

Why this matters: ``--changed-dependents`` builds the *full* reverse dependency
graph ("Map all targets to their dependents") over every target, at a cost
proportional to (nodes + edges), independent of how many files changed. A fix
validated only against the single-resolve, edge-free repro might not fix the
real repo, where resolves multiply the node count and edges dominate. This repo
exercises the same code paths at the same scale.

The defaults below (the "altana" profile) are calibrated to the measured real
monorepo (as of the commit this was written against):

    total targets            ~64,600
    python_source            ~31,000   (parametrized instances)
    file  (assets)           ~17,800
    resource                 ~5,500
    python_test              ~4,600
    python_requirement       ~1,050
    base-addr multiplicity   ~82% x1, ~9% x2, ~9% x3, ~0.2% x4
    max reverse fan-in       ~3,300 dependents (a shared core hub)
    source resolves          nexus > devops > dbr16 > dp >> mlflow3 > ml = itest

Everything is deterministic (seeded) and tunable. ``--scale`` shrinks the whole
repo proportionally for fast iteration (``--scale 0.1`` ~ 6.5k targets).

Usage:
    uv run generate.py --out ./big-repo
    uv run generate.py --out ./small --scale 0.1
    python generate.py --out ./big-repo            # if click is already present
"""

from __future__ import annotations

import math
import random
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import click

# --------------------------------------------------------------------------- #
# Resolves — each mirrors a real Altana resolve. `real_param` is the measured
# number of @parametrize=<resolve> source/test instances in the real repo; the
# generator sizes single-resolve trees to top each resolve up to this total
# after the shared tier's contribution.
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Resolve:
    name: str
    ics: str  # interpreter_constraints, as a python list literal string
    real_param: int  # measured @parametrize=<name> instance count in the real repo


N, DV, DB, DP = "altana-nexus", "altana-devops", "altana-dbr16", "altana-dp"
MF, ML, IT, DEF = "altana-mlflow3", "altana-ml", "altana-integration-test", "python-default"

RESOLVES: list[Resolve] = [
    Resolve(N, '[">=3.12,<3.13"]', 8272),
    Resolve(DV, '[">=3.11,<3.14"]', 6919),
    Resolve(DB, '[">=3.12,<3.13"]', 6564),
    Resolve(DP, '[">=3.12,<3.13"]', 5879),
    Resolve(MF, '[">=3.11,<3.12"]', 537),
    Resolve(ML, '[">=3.11,<3.12"]', 115),
    Resolve(IT, '[">=3.11,<3.13"]', 115),
    Resolve(DEF, '[">=3.11,<3.14"]', 1900),
]
REAL_PARAM = {r.name: r.real_param for r in RESOLVES}
IC = {r.name: r.ics for r in RESOLVES}

# --------------------------------------------------------------------------- #
# Cross-pollinated shared tier. Each group is a shared-library area whose
# packages are parametrized across a combo of resolves — this is the bulk of the
# real repo's ~9,100 multi-resolve base addresses (~4,549 x2, ~4,543 x3, ~118
# x4). Consumers in a matching resolve import a group's core hub, so the hub
# becomes a reverse-graph fan-in hub (real fan-ins: altana_commons ~908,
# data_commons ~1701, nexus.tenant_api ~3381).
#   (combo of resolve names, number of non-hub base files in the group)
# --------------------------------------------------------------------------- #

SHARED_GROUPS: list[tuple[tuple[str, ...], int]] = [
    # File counts are the non-hub source files; parametrized generators + tests
    # add the rest of the multi-resolve base-address mass. Tuned so the base-
    # address multiplicity lands near the real repo's ~9% x2 / ~9% x3.
    # ---- x2 combos ----
    ((DB, DP), 1050),          # Spark data code shared across the two DBR resolves
    ((N, DV), 1275),           # platform / services / generated-client code
    ((N, DP), 410),
    ((DB, MF), 340),           # the (only) place mlflow3 is cross-pollinated
    ((DV, DEF), 340),
    # ---- x3 combos ----
    ((N, DV, DP), 1200),
    ((DB, DP, DEF), 1125),
    ((N, DB, DP), 1080),
    # ---- x4 combo — like altana-commons; the only place the tiny ml /
    #      integration-test resolves are cross-pollinated ----
    ((N, DP, ML, IT), 90),
]

THIRDPARTY_REQS = 260
THIRDPARTY_RESOLVES = (N, DV, DB, DP)

# Asset ("generated client") area -> the unparametrized `file` + `resource` mass.
ASSET_CLIENTS = 90
ASSET_FILES_PER_CLIENT = 200  # -> ~18k `file` targets

# Package / file shape.
FILES_PER_PKG = 10
HUB_FILES_PER_GROUP = 8  # the mega-fan-in "core" of each shared group
TEST_RATIO = 0.25  # fraction of a package's files that get a matching test
TEST_PKG_PROB = 0.7  # fraction of packages that have any tests
RESOURCES_PER_PKG = 3  # data files -> `resource` targets
MIN_SINGLE_INSTANCES = 0  # floor of single-resolve files per resolve
SIBLING_IMPORTS = (1, 2)  # intra-package edges per file
SHARED_IMPORTS = (1, 2)  # shared-core-hub edges per file
MOD0_BIAS = 0.5  # chance a shared import targets the group's hub0 (mega-hub)
THIRDPARTY_IMPORT_PROB = 0.4


# --------------------------------------------------------------------------- #
# Generation
# --------------------------------------------------------------------------- #


@dataclass
class Stats:
    single_source: int = 0
    shared_source_instances: int = 0
    client_py_instances: int = 0
    test_instances: int = 0
    resource_files: int = 0
    asset_files: int = 0
    packages: int = 0
    edges: int = 0
    per_resolve: dict[str, int] = field(default_factory=dict)

    def bump(self, resolves: list[str], n: int = 1) -> None:
        for r in resolves:
            self.per_resolve[r] = self.per_resolve.get(r, 0) + n


@dataclass(frozen=True)
class Group:
    gid: int
    resolves: tuple[str, ...]
    n_files: int  # non-hub files, spread across packages


def _w(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _short(resolve: str) -> str:
    return resolve.replace("altana-", "").replace("python-", "").replace("-", "_")


def _defaults(types: str, resolves: list[str]) -> str:
    """Emit a __defaults__ block using the real repo's `**parametrize(...)`
    idiom — one block per resolve. Even a single resolve is expressed this way
    (it yields a `@parametrize=<resolve>` address suffix), exactly matching how
    the real monorepo's per-resolve trees are addressed."""
    blocks = "\n".join(
        f'            **parametrize("{r}", interpreter_constraints={IC[r]}, resolve="{r}"),'
        for r in resolves
    )
    return (
        "__defaults__(\n    {\n"
        f"        ({types}): dict(\n{blocks}\n        )\n"
        "    },\n    extend=True,\n)\n"
    )


def write_pants_toml(root: Path, pants_version: str, resolves: list[Resolve]) -> None:
    resolve_lines = "\n".join(f'{r.name} = "locks/{r.name}.lock"' for r in resolves)
    ic_lines = "\n".join(f"{r.name} = {r.ics}" for r in resolves if r.name != DEF)
    _w(
        root / "pants.toml",
        f"""\
[GLOBAL]
pants_version = "{pants_version}"
backend_packages = ["pants.backend.python", "pants.backend.docker"]

# Facsimile of Altana's real monorepo target graph. See README.md and generate.py.

[python]
interpreter_constraints = [">=3.11,<3.14"]
enable_resolves = true
default_resolve = "python-default"

[python.resolves]
{resolve_lines}

[python.resolves_to_interpreter_constraints]
{ic_lines}

[python-infer]
# Keep inference permissive so the synthetic import graph always resolves; the
# reverse-graph cost we reproduce does not depend on this setting.
unowned_dependency_behavior = "ignore"

[source]
# Single root: a file's module path equals its path from the repo root.
root_patterns = ["/"]
""",
    )
    # Lockfiles are intentionally NOT generated: `list`, `dependents`, and
    # `--changed-dependents` build only the target graph and never read them.
    (root / "locks").mkdir(exist_ok=True)
    _w(root / "locks" / ".gitkeep", "")


def write_thirdparty(root: Path, n_reqs: int, single_resolve: bool = False) -> None:
    """Like the real repo: a minority of 3rdparty reqs are shared across the big
    resolves (``resolve=parametrize(...)``, e.g. aiohttp/ddtrace), while most are
    single-resolve. Reqs are leaf nodes — imported, never depended-upon."""
    parametrize = ", ".join(f'"{r}"' for r in THIRDPARTY_RESOLVES)
    n_shared = round(n_reqs * 0.25)
    lines = [
        "# 3rdparty requirements — a minority parametrized across the big resolves",
        "# (mirrors `3rdparty/python:aiohttp@resolve=...`), the rest single-resolve.",
        "",
    ]
    for i in range(n_reqs):
        if single_resolve:
            field_ = f'resolve="{DEF}"'
        elif i < n_shared:
            field_ = f"resolve=parametrize({parametrize})"
        else:
            field_ = f'resolve="{THIRDPARTY_RESOLVES[i % len(THIRDPARTY_RESOLVES)]}"'
        lines.append(
            f'python_requirement(\n    name="req{i}",\n    requirements=["req{i}==1.0.0"],\n'
            f'    modules=["req{i}"],\n    {field_},\n)'
        )
    _w(root / "3rdparty" / "python" / "BUILD.pants", "\n".join(lines) + "\n")


def write_hub_core(root: Path, g: Group, stats: Stats) -> None:
    """The mega-fan-in core of a shared group: a handful of modules, parametrized
    across the group's combo, imported group-wide by every package below it."""
    d = root / "shared" / f"grp{g.gid}" / "core"
    _w(d / "BUILD.pants", _defaults("python_sources", list(g.resolves)) + "python_sources()\n")
    for h in range(HUB_FILES_PER_GROUP):
        _w(d / f"hub{h}.py", f"H_{h} = {h}\n")
        stats.shared_source_instances += len(g.resolves)
        stats.bump(list(g.resolves))


def write_pkg(
    root: Path,
    base: str,
    resolves: list[str],
    pkg_idx: int,
    hub_targets: list[tuple[int, int]],
    n_reqs: int,
    rng: random.Random,
    stats: Stats,
    shared: bool,
) -> None:
    """Write one package (parametrized across `resolves`). `hub_targets` is the
    list of shared-group core hubs (gid, n_hub) this package's files import —
    for a shared package that's its own group's hub; for a single-resolve
    package it's the shared groups whose combo includes its resolve."""
    d = root / base / f"pkg{pkg_idx}"
    modbase = base.replace("/", ".")
    _w(
        d / "BUILD.pants",
        _defaults("python_sources, python_tests", resolves)
        + 'python_sources()\nresources(name="data", sources=["data/*.json"])\n',
    )
    nres = len(resolves)
    for k in range(FILES_PER_PKG):
        imports: list[str] = []
        for j in rng.sample(range(FILES_PER_PKG), min(rng.randint(*SIBLING_IMPORTS), FILES_PER_PKG)):
            if j == k:
                continue
            imports.append(f"from {modbase}.pkg{pkg_idx}.file{j} import V_{j}")
            stats.edges += nres
        if hub_targets:
            for _ in range(rng.randint(*SHARED_IMPORTS)):
                gid, n_hub = rng.choice(hub_targets)
                h = 0 if rng.random() < MOD0_BIAS else rng.randrange(n_hub)
                imports.append(f"from shared.grp{gid}.core.hub{h} import H_{h}")
                stats.edges += nres
        if not shared and resolves[0] in THIRDPARTY_RESOLVES and rng.random() < THIRDPARTY_IMPORT_PROB:
            imports.append(f"import req{rng.randrange(n_reqs)}")
            stats.edges += nres
        body = "\n".join(imports)
        _w(d / f"file{k}.py", f"{body}\nV_{k} = {k}\n" if body else f"V_{k} = {k}\n")
        if shared:
            stats.shared_source_instances += nres
        else:
            stats.single_source += 1
        stats.bump(resolves)

    if rng.random() < TEST_PKG_PROB:
        n_tests = max(1, round(FILES_PER_PKG * TEST_RATIO))
        _w(d / "tests" / "BUILD.pants", _defaults("python_tests", resolves) + "python_tests()\n")
        for t in rng.sample(range(FILES_PER_PKG), min(n_tests, FILES_PER_PKG)):
            _w(
                d / "tests" / f"test_file{t}.py",
                f"from {modbase}.pkg{pkg_idx}.file{t} import V_{t}\n\n"
                f"def test_v_{t}():\n    assert V_{t} == {t}\n",
            )
            stats.test_instances += nres
            stats.edges += nres

    for r in range(RESOURCES_PER_PKG):
        _w(d / "data" / f"data{r}.json", f'{{"k": {r}}}\n')
        stats.resource_files += 1
    stats.packages += 1


def write_assets(root: Path, stats: Stats, n_clients: int, files_per: int, client_resolves: tuple[str, ...]) -> None:
    """'Generated client' area: many `file` targets and a little parametrized
    python client code, mirroring generated/ in the real repo."""
    for c in range(n_clients):
        d = root / "generated" / f"client{c}"
        _w(
            d / "BUILD.pants",
            _defaults("python_sources", list(client_resolves))
            + 'python_sources(sources=["*.py"])\nfiles(name="web_files", sources=["web/**/*"])\n',
        )
        for m in range(3):
            _w(d / f"client_mod{m}.py", f"CLIENT_{c}_{m} = {m}\n")
            stats.client_py_instances += len(client_resolves)
        for f in range(files_per):
            _w(d / "web" / f"asset{f}.txt", f"asset {c}:{f}\n")
            stats.asset_files += 1


def write_apps(root: Path, n_pkgs_by_resolve: dict[str, int], resolve_override: str | None = None) -> None:
    """A pex_binary + docker_image root per big resolve, anchoring a large
    transitive closure (mirrors the ~64 pex / ~94 docker targets)."""
    for r in RESOLVES[:4]:
        short = _short(r.name)
        rn = resolve_override or r.name
        d = root / short / "app"
        _w(
            d / "BUILD.pants",
            _defaults("python_sources", [rn])
            + "python_sources()\n"
            + f'pex_binary(name="bin", entry_point="main.py", resolve="{rn}", '
            + f"interpreter_constraints={IC[rn]})\n"
            + 'docker_image(name="img", instructions=["FROM python:3.12-slim", "COPY . /app"])\n',
        )
        spread = min(20, n_pkgs_by_resolve.get(r.name, 1))
        imports = "\n".join(f"from {short}.pkg{i}.file0 import V_0 as V_{i}" for i in range(spread))
        _w(d / "main.py", imports + "\n\ndef main():\n    pass\n")


def init_git(root: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init", "-q")
    # Make Pants' diff parser robust to the user's global git config: it expects
    # a/ b/ prefixes, so disable mnemonic/no-prefix locally.
    git("config", "--local", "diff.mnemonicPrefix", "false")
    git("config", "--local", "diff.noprefix", "false")
    git("config", "--local", "commit.gpgsign", "false")
    git("config", "--local", "user.email", "repro@example.com")
    git("config", "--local", "user.name", "repro")
    git("add", "-A")
    git("commit", "-q", "-m", "init")


@click.command(context_settings={"show_default": True})
@click.option("--out", required=True, type=click.Path(path_type=Path), help="Output directory.")
@click.option("--pants-version", default="2.31.0", help="Pins pants_version in pants.toml.")
@click.option("--scale", default=1.0, type=float, help="Scale the whole repo (1.0 ~ 64.6k targets).")
@click.option("--seed", default=1234, type=int, help="RNG seed (deterministic output).")
@click.option("--assets/--no-assets", default=True, help="Generate the `file`/`resource` asset mass.")
@click.option("--git/--no-git", "do_git", default=True, help="git init + initial commit.")
@click.option("--force", is_flag=True, help="Overwrite --out if it exists.")
@click.option(
    "--single-resolve",
    is_flag=True,
    help="CONTROL repo: collapse everything to one resolve, keeping the same "
    "package/file/edge structure. Use it against the default (multi-resolve) "
    "output to measure whether resolves cost more than their target-count effect.",
)
def main(
    out: Path, pants_version: str, scale: float, seed: int, assets: bool, do_git: bool, force: bool, single_resolve: bool
) -> None:
    rng = random.Random(seed)
    if out.exists():
        if not force:
            raise click.ClickException(f"{out} exists (use --force to overwrite)")
        shutil.rmtree(out)
    out.mkdir(parents=True)
    _w(out / ".gitignore", "/.pants.*\n/locks/*.lock\n")

    stats = Stats()
    n_reqs = max(4, round(THIRDPARTY_REQS * scale))
    active_resolves = [r for r in RESOLVES if r.name == DEF] if single_resolve else RESOLVES
    client_resolves = (DEF,) if single_resolve else (N, DV)
    write_pants_toml(out, pants_version, active_resolves)
    write_thirdparty(out, n_reqs, single_resolve)

    # Size single-resolve trees from the *multi-resolve* shared contribution in
    # BOTH modes, so the package/file structure is identical across modes and
    # only the resolve labelling differs (a clean control for the experiment).
    shared_contrib_M: dict[str, int] = {r.name: 0 for r in RESOLVES}
    for combo, n in SHARED_GROUPS:
        n_s = max(1, round(n * scale))
        for rn in combo:
            shared_contrib_M[rn] += n_s + HUB_FILES_PER_GROUP

    # 1. Shared tier: a core hub (mega-fan-in) plus many packages per group.
    #    Multi mode parametrizes each group across its combo; single mode puts
    #    the same files in python-default (so instances = the multi base count).
    groups = [
        Group(i, (DEF,) if single_resolve else combo, max(1, round(n * scale)))
        for i, (combo, n) in enumerate(SHARED_GROUPS)
    ]
    all_hubs: list[tuple[int, int]] = []
    hubs_by_resolve: dict[str, list[tuple[int, int]]] = {r.name: [] for r in RESOLVES}
    for g in groups:
        write_hub_core(out, g, stats)
        own_hub = [(g.gid, HUB_FILES_PER_GROUP)]
        for p in range(max(1, math.ceil(g.n_files / FILES_PER_PKG))):
            write_pkg(out, f"shared/grp{g.gid}", list(g.resolves), p, own_hub, n_reqs, rng, stats, shared=True)
        all_hubs.append((g.gid, HUB_FILES_PER_GROUP))
        for rn in g.resolves:
            hubs_by_resolve[rn].append((g.gid, HUB_FILES_PER_GROUP))

    # 2. Single-resolve trees (identical file counts in both modes).
    n_pkgs_by_resolve: dict[str, int] = {}
    for r in RESOLVES:
        target = max(1, round(REAL_PARAM[r.name] * scale))
        remaining = max(round(MIN_SINGLE_INSTANCES * scale), target - shared_contrib_M[r.name])
        n_pkgs = max(math.ceil(remaining / FILES_PER_PKG), 20 if r.name in THIRDPARTY_RESOLVES else 0)
        n_pkgs_by_resolve[r.name] = n_pkgs
        tree_resolve = DEF if single_resolve else r.name
        tree_hubs = all_hubs if single_resolve else hubs_by_resolve[r.name]
        for p in range(n_pkgs):
            write_pkg(out, _short(r.name), [tree_resolve], p, tree_hubs, n_reqs, rng, stats, shared=False)

    # 3. Unparametrized leaf mass (asset `file`/`resource`) and app roots.
    if assets:
        write_assets(
            out, stats, n_clients=max(1, round(ASSET_CLIENTS * scale)),
            files_per=ASSET_FILES_PER_CLIENT, client_resolves=client_resolves,
        )
    write_apps(out, n_pkgs_by_resolve, resolve_override=DEF if single_resolve else None)

    if do_git:
        init_git(out)

    total_source = stats.single_source + stats.shared_source_instances + stats.client_py_instances
    click.echo("\n=== generated ===")
    click.echo(f"out:                  {out}")
    click.echo(f"packages:             {stats.packages}")
    click.echo(f"python_source:        {total_source}")
    click.echo(f"  single-resolve:     {stats.single_source}")
    click.echo(f"  shared (xN):        {stats.shared_source_instances}")
    click.echo(f"  generated-client:   {stats.client_py_instances}")
    click.echo(f"python_test:          {stats.test_instances}")
    click.echo(f"resource files:       {stats.resource_files}")
    click.echo(f"asset `file`s:        {stats.asset_files}")
    click.echo(f"3rdparty reqs:        {n_reqs}")
    click.echo(f"~first-party edges:   {stats.edges}")
    click.echo("per-resolve source instances (shared + single):")
    for r in RESOLVES:
        click.echo(f"    {r.name:26} {stats.per_resolve.get(r.name, 0):>6}   (real {REAL_PARAM[r.name]})")
    click.echo("\nNext:")
    click.echo(f"    cd {out}")
    click.echo("    pants --changed-since=HEAD~1 list                                    # fast baseline")
    click.echo("    pants --changed-since=HEAD~1 --changed-dependents=transitive list    # slow path")


if __name__ == "__main__":
    main()
