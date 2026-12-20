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

# Install the Champions client in a checkout-local environment.
PYTHON ?= python3.13
VENV ?= .venv
.PHONY: setup
setup:
	@test -f ../poke-engine-doubles/poke-engine-py/Cargo.toml && \
		test -f ../openVGCengine/crates/engine-py/Cargo.toml && \
		test -f ../openVGCengine/trainer/vgc_trainer/model.py || \
		{ echo "Missing sibling checkout. See docs/neural-search.md for setup."; exit 1; }
	@test -x "$(VENV)/bin/python" || "$(PYTHON)" -m venv --without-pip "$(VENV)"
	@test -f "$(VENV)/pyvenv.cfg" || { echo "$(VENV) must be a virtual environment."; exit 1; }
	@if ! "$(VENV)/bin/python" -m pip --version >/dev/null 2>&1; then \
		if command -v uv >/dev/null; then uv pip install --python "$(VENV)/bin/python" "pip>=25.1"; \
		else "$(VENV)/bin/python" -m ensurepip; fi; \
	fi
	"$(VENV)/bin/python" -m pip install "pip>=25.1"
ifeq ($(shell uname -s),Linux)
	"$(VENV)/bin/python" -m pip install --group torch --index-url https://download.pytorch.org/whl/cpu
endif
	"$(VENV)/bin/python" -m pip install --group neural
	. "$(VENV)/bin/activate" && $(MAKE) neural
	@site=$$("$(VENV)/bin/python" -c 'import sysconfig; print(sysconfig.get_path("purelib"))') && \
		(cd ../openVGCengine/trainer && pwd -P) > "$$site/foul_play_trainer.pth"
	"$(VENV)/bin/python" -E -c 'import torch, fp.search.neural_model; print("Neural setup complete. MPS available:", torch.backends.mps.is_available())'

# Optional Champions build. See docs/neural-search.md for the sibling revisions.
.PHONY: neural
ifeq ($(shell uname -s),Darwin)
# Affected Rust toolchains can misalign the Mach-O string table when stripping
# extensions and proc macros. See https://github.com/rust-lang/rust/issues/157750
neural: export CARGO_PROFILE_RELEASE_STRIP := none
neural: export CARGO_PROFILE_RELEASE_BUILD_OVERRIDE_STRIP := none
endif
.PHONY: prepare-engine
prepare-engine:
	sh scripts/prepare-engine.sh

neural: prepare-engine
	cd .build/poke-engine-doubles/poke-engine-py && maturin develop --release --locked --no-default-features --features poke-engine/mega
	cd ../openVGCengine/crates/engine-py && maturin develop --release --locked
	cd neural && maturin develop --release --locked
	python -c "from fp.search.neural import check_neural_extensions; check_neural_extensions()"
