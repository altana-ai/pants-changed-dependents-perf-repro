# Pants `--changed-dependents` Performance Reproduction

A minimal reproduction repository demonstrating a performance issue with `pants --changed-dependents` in large monorepos. When `--changed-dependents=direct` or `--changed-dependents=transitive` is used, Pants builds a full reverse dependency graph for **all** targets in the repository, regardless of how many files actually changed. This makes the operation very slow in repos with many targets.

**Related upstream discussion**: [pantsbuild/pants#23228](https://github.com/pantsbuild/pants/pull/23228)

## Repository Structure

This repo contains a synthetic monorepo designed to approximate the target count of a real-world Pants-managed codebase:

- **500 packages** (`pkg1/` through `pkg500/`)
- **100 Python source files** per package (`file1.py` through `file100.py`)
- **1 `BUILD.pants` file** per package (each containing `python_sources()`)
- **~50,000 total `python_source` targets**

Each Python file is trivial (e.g., `x = 42`). There are no cross-package imports or explicit dependencies -- every target is independent.

The relevant git history:

| Commit | Description |
|--------|-------------|
| `7722688` (`init`) | The full 50K-target repo |
| `30d89aa` (`change`) | A single-line modification to `pkg1/file1.py` (`x = 1` -> `x = 999`) |

The reproduction commands below use `--changed-since=7722688` to compare against the `init` commit directly.

## Reproducing the Issue

### Prerequisites

- Python 3.11
- [Pants](https://www.pantsbuild.org/docs/getting-started/installing-pants) (this repo pins `pants_version = "2.31.0"`)

### Steps

```bash
git clone https://github.com/altana-ai/pants-changed-dependents-perf-repro.git
cd pants-changed-dependents-perf-repro
```

#### 1. Baseline: `--changed-since` without `--changed-dependents` (fast)

```bash
time pants --no-pantsd --changed-since=7722688 list
```

This should complete in under a minute. It only needs to identify the owner(s) of the changed file(s).

#### 2. With `--changed-dependents=transitive` (slow)

```bash
time pants --no-pantsd --changed-since=7722688 --changed-dependents=transitive list
```

This will take significantly longer. On our 8-CPU arm64 machine with 53K real-world targets, this operation takes **~2m40s**. With this synthetic 50K-target repo, your times will vary by hardware but the relative slowdown should be clearly visible.

#### 3. With `--changed-dependents=direct` (equally slow)

```bash
time pants --no-pantsd --changed-since=7722688 --changed-dependents=direct list
```

Even `direct` (not `transitive`) triggers the same slow path, because the full reverse dependency graph is still built.

### What to Look For

- Compare the wall-clock time of step 1 vs steps 2 and 3
- In the slow runs, look for the long-running work unit `"Map all targets to their dependents"` (visible with `-linfo` or `--stats-log`)
- The slowdown should be roughly proportional to the total number of targets, **not** the number of changed files

### Additional Experiments

These experiments can help further characterize the issue:

```bash
# Filter type doesn't matter -- same slow path
time pants --no-pantsd --changed-since=7722688 --changed-dependents=transitive \
  filter --filter-target-type=+python_test

# dependents goal on a single file -- also triggers full graph build
time pants --no-pantsd dependents --transitive pkg1/file1.py

# Compare with forward dependencies (fast, no full graph needed)
time pants --no-pantsd dependencies pkg1/file1.py

# Listing all targets is fast (no dependency graph needed)
time pants --no-pantsd list ::

# pantsd (warm daemon) does not meaningfully help
pants --changed-since=7722688 --changed-dependents=transitive list  # first run, cold
pants --changed-since=7722688 --changed-dependents=transitive list  # second run, warm
```

## Observed Behavior (from our production monorepo)

On our production monorepo (~53K targets, 8-CPU arm64, 30GB RAM, `--no-pantsd`), we observed the following with Pants 2.32.0.dev7 built from source and 2.30.0 pre-built:

| Command | Wall Time | Notes |
|---------|-----------|-------|
| `--changed-since=HEAD~1 filter` (no dependents) | ~37s | Only identifies changed file owners |
| `--changed-since=HEAD~1 --changed-dependents=direct filter` | ~2m53s | Full reverse graph built, even though result was 0 additional targets |
| `--changed-since=HEAD~1 --changed-dependents=transitive filter` | ~2m40s | Full reverse graph built |
| `dependents --transitive <single-file>` | ~2m50s | Same bottleneck for a single target |
| `dependencies <single-file>` | ~38s | Forward deps are fast |
| `list ::` | ~27s | Enumerating all 53K targets is fast |

The `-linfo` logs showed the work unit `"Map all targets to their dependents"` running for ~120s out of ~160s total (about 75% of wall time).

### Variables That Do NOT Affect Performance

In our testing, the following did **not** meaningfully change the execution time of `--changed-dependents`:

- **Number of changed files** (1 file vs 79 files -- same ~2m40s)
- **Filter target type** (`python_test` vs `docker_image` -- same ~2m40s)
- **Warm pantsd** (cold vs warm -- same ~2m40s)
- **Pants version** (2.30.0 vs 2.32.0.dev7 -- same ~2m40s)
- **Depth of `--changed-since`** (`HEAD~1` vs `HEAD~10` -- same ~2m40s)

## Impact

This performance characteristic affects any CI workflow that uses `--changed-dependents` to selectively run tests, build Docker images, or deploy artifacts based on what changed in a PR. In our case, every CI run pays a ~3 minute tax before any actual work begins.

## Configuration

The `pants.toml` in this repo:

```toml
[GLOBAL]
pants_version = "2.31.0"
backend_packages = ["pants.backend.python"]

[python]
interpreter_constraints = ["==3.11.*"]
```

## How This Repo Was Generated

```bash
mkdir big-repo && cd big-repo
pants init

cat > pants.toml <<'EOF'
[GLOBAL]
pants_version = "2.31.0"
backend_packages = ["pants.backend.python"]

[python]
interpreter_constraints = ["==3.11.*"]
EOF

echo '/.pants.*' > .gitignore

for i in $(seq 1 500); do
    mkdir -p "pkg${i}"
    for j in $(seq 1 100); do
        echo "x = $j" > "pkg${i}/file${j}.py"
    done
    echo 'python_sources()' > "pkg${i}/BUILD.pants"
done

git init && git add . && git commit -m "init"
sed -i 's/x = 1/x = 999/' pkg1/file1.py
git add . && git commit -m "change"
```
