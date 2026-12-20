.DEFAULT_GOAL := check
RUST_IMAGE ?= rust:1.100.1-trixie
CHECK_SCRATCH_SIZE ?= 4g
export RUST_IMAGE CHECK_SCRATCH_SIZE CHECK_MEMORY CHECK_TIMEOUT_SECONDS

.PHONY: check
check: ; @./tests/container/check-stock
