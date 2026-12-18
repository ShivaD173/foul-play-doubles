# Foul Play ![umbreon](https://play.pokemonshowdown.com/sprites/xyani/umbreon.gif)

This is a fork of github.com/pmariglia/foul-play for playing doubles.

## Champions status

For `[Gen 9 Champions] VGC 2026 Reg M-C`, see
[known issues and engine installation](docs/known-issues.md). The document links
the complete remaining-mechanics inventory in the engine fork and explains how
to use its patched Mega Evolution build instead of the pinned PyPI package.

See [search performance](docs/performance.md) for worker reuse, benchmarks,
and the engine rebuild command for the MCTS optimizations.

## Neural move ranking and leaf values

For an optional Champions Reg M-C build with the Foul Play shared-tree search
and openVGCengine predictions, see [setup and usage](docs/neural-search.md).
Without `--neural-checkpoint`, the bot keeps its existing search.
