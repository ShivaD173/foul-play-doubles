docker:
	docker build . -t foul-play:latest --build-arg GEN=$(GEN)

clean_logs:
	rm logs/*

test:
	ruff check
	pytest tests

fmt:
	ruff format

lint:
	ruff check --fix

poke_engine:
	@poke_engine_version=$$(grep -oE 'poke-engine-doubles==[0-9]+\.[0-9]+\.[0-9]+' pyproject.toml); \
	echo "Installing $$poke_engine_version with feature $(GEN)"; \
	pip uninstall -y poke-engine-doubles && pip install -v --force-reinstall --no-cache-dir $$poke_engine_version --config-settings="build-args=--features poke-engine/$(GEN) --no-default-features"

# This assumes that the pmariglia/poke-engine repository is in the same directory as foul-play
poke_engine_local:
	pip uninstall -y poke-engine-doubles && pip install -v --force-reinstall --no-cache-dir ../poke-engine-doubles/poke-engine-py --config-settings="build-args=--features poke-engine/$(GEN) --no-default-features"

# Optional Champions build. See docs/neural-search.md for the sibling revisions.
.PHONY: neural
ifeq ($(shell uname -s),Darwin)
# Affected Rust toolchains can misalign the Mach-O string table when stripping
# extensions and proc macros. See https://github.com/rust-lang/rust/issues/157750
neural: export CARGO_PROFILE_RELEASE_STRIP := none
neural: export CARGO_PROFILE_RELEASE_BUILD_OVERRIDE_STRIP := none
endif
neural:
	cd ../poke-engine-doubles/poke-engine-py && maturin develop --release --locked --no-default-features --features poke-engine/mega
	cd ../openVGCengine/crates/engine-py && maturin develop --release --locked
	cd neural && maturin develop --release --locked
	python -c "import poke_engine, fp_neural, vgc_engine"
