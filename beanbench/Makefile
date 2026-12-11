# Bean bench build and verification.
CC ?= gcc
CFLAGS ?= -O3 -march=native -pthread -Wall -Wextra
PYTHON ?= python3

KERNEL_SRC = clib/estimator.c

.PHONY: all kernel test acceptance benchmark clean

all: kernel

kernel:
	$(CC) $(CFLAGS) $(KERNEL_SRC) -o clib/estimator -lm

test:
	$(PYTHON) -I tests/test_beanbench.py

acceptance:
	$(PYTHON) -I run.py acceptance

benchmark:
	$(PYTHON) -I run.py benchmark

clean:
	rm -rf data tests/tmp clib/estimator
