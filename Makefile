PYTHON ?= python3

.PHONY: build test status doctor audit-privacy clean

build:
	@if [ "$$(uname -s)" = "Darwin" ]; then \
		swiftc bridge.swift -o bridge && ./bridge --test-reply-markers; \
	else \
		echo "Skipping Swift bridge build on non-macOS host."; \
	fi

test:
	$(PYTHON) -B -m unittest -v test_desktop test_project test_routing test_multi_host_stress test_resilience test_quota_tracker

status:
	$(PYTHON) -B status.py

doctor:
	$(PYTHON) -B doctor.py

audit-privacy:
	@$(PYTHON) -B -c 'import os, pathlib, re, sys; defaults = r"/(?:Users|Volumes)/[^/\s]+/|[A-Z]:[\\/]+Users[\\/]+[^\\/\s]+|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}"; extra = os.getenv("DS_DESKTOP_PRIVATE_PATTERN"); pat = re.compile(f"{defaults}|(?:{extra})" if extra else defaults, re.I); bad = []; \
	[bad.append(f"{p}:{i+1}") for p in sorted(pathlib.Path(".").rglob("*")) if p.is_file() and p.parts[0] not in {"state",".git","__pycache__",".ruff_cache",".pytest_cache"} and (p.suffix in {".py",".swift",".md",".json",".yml",".yaml",".toml",".mjs"} or p.name == "provider") and p.name not in {"config.json","USAGE.md"} for i, line in enumerate(p.read_text(errors="ignore").splitlines()) if pat.search(line)]; \
	sys.exit("Privacy audit failed: " + ", ".join(bad)) if bad else print("Privacy audit passed: 0 leaks.")'

clean:
	rm -rf __pycache__ .ruff_cache
