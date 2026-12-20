# SPDX-License-Identifier: GPL-2.0-only
PYTHON ?= python3
prefix ?= /usr
libexecdir ?= $(prefix)/libexec

.PHONY: all check install
all:

check:
	$(PYTHON) -m unittest discover -s ethernet -p 'test*.py' -v

install:
	install -d $(DESTDIR)$(libexecdir)/tegra-platform-tests/ethernet
	install -m 0644 ethernet/run.py ethernet/audit.py ethernet/pressure.py $(DESTDIR)$(libexecdir)/tegra-platform-tests/ethernet/
