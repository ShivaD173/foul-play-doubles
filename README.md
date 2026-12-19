# Foul Play ![umbreon](https://play.pokemonshowdown.com/sprites/xyani/umbreon.gif)

This is a fork of github.com/pmariglia/foul-play for playing doubles.

## Champions status

For Champions VGC 2026 Reg M-D, use `--pokemon-format gen9championsvgc2026regmdbo3`. Follow the [engine update and rebuild steps](docs/neural-search.md#regulation-m-d) after pulling. See
[known issues and engine installation](docs/known-issues.md). The document links
the complete remaining-mechanics inventory in the engine fork and explains how
to use its Mega Evolution build instead of the pinned PyPI package.

See [search performance](docs/performance.md) for worker reuse, benchmarks,
and the engine rebuild command for the MCTS optimizations.

## Neural move ranking and leaf values

For the optional Champions M-D and M-C build, follow the [sibling checkout and
checkpoint instructions](docs/neural-search.md#build), then run `make setup`.
This installs the neural dependencies from [pyproject.toml](pyproject.toml)
and builds the three Rust extensions in `.venv`. Use `source .venv/bin/activate`
in each new shell.

Live neural search shares one decision tree across four opponent configurations
by default. Neural probabilities guide progressive widening from the root. See
[team sampling](docs/neural-search.md#one-tree-for-a-fixed-pool-of-teams),
[search settings](docs/neural-search.md#search-settings) and [batch sizing on Apple Silicon](docs/neural-search.md#apple-silicon-and-batch-sizing).
Without `--neural-checkpoint`, the bot keeps its existing search.
