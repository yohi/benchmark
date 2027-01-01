.PHONY: benchmark benchmark-tools benchmark-decision benchmark-retrieval benchmark-coding report compare test
TMPDIR ?= /dev/shm
RESULTS ?= results

benchmark:
	python3 benchmark_tools.py benchmark --results "$(RESULTS)"

benchmark-tools:
	python3 benchmark_tools.py benchmark-tools --results "$(RESULTS)"

benchmark-decision:
	python3 benchmark_tools.py benchmark-decision --results "$(RESULTS)"

benchmark-retrieval:
	python3 benchmark_tools.py benchmark-retrieval --results "$(RESULTS)"

benchmark-coding:
	python3 benchmark_tools.py benchmark-coding --results "$(RESULTS)"

report:
	python3 benchmark_tools.py report --results "$(RESULTS)"

compare:
	python3 benchmark_tools.py compare --results "$(RESULTS)" $(if $(BASELINE),--baseline "$(BASELINE)")

test:
	TMPDIR="$(TMPDIR)" python3 -m unittest discover -s tests -v
