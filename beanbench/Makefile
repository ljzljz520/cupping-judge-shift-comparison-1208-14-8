# Bean bench build and verification.
CC ?= gcc
CFLAGS ?= -O3 -march=native -pthread -Wall -Wextra
PYTHON ?= python3

KERNEL_SRC = clib/estimator.c

.PHONY: all kernel test test-exchange test-all acceptance exchange-demo scan-serve scan-bench benchmark clean

all: kernel

kernel:
	$(CC) $(CFLAGS) $(KERNEL_SRC) -o clib/estimator -lm

test:
	$(PYTHON) -I tests/test_beanbench.py

test-exchange:
	$(PYTHON) -I tests/test_exchange.py

test-all: test test-exchange

acceptance:
	$(PYTHON) -I run.py acceptance

exchange-demo:
	$(PYTHON) -I run.py exchange-demo

scan-serve:
	$(PYTHON) -I run.py scan-serve --host 127.0.0.1 --port 8765

scan-bench:
	$(PYTHON) -I run.py scan-bench --requests 1200 --concurrency 24

benchmark:
	$(PYTHON) -I run.py benchmark

clean:
	rm -rf data tests/tmp clib/estimator
