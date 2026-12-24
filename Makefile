# MainBus has no make targets (ADR-0043): every command is
# the mainbus CLI's (cli/), started from this checkout as bin/mainbus or,
# after bin/mainbus cli-install, as mainbus. This file only says so: any
# target prints the command to run instead and fails, running nothing. An
# environment repository's older Makefile, which forwards here, gets the
# same answer.
#
#   make up ENV=prod FORCE=yes   is   mainbus up -e prod --force
#   make test SUITE=render       is   mainbus test --suite render
#   (each VAR=value is a flag: mainbus <command> --help lists them)

# Only the characters of a command and of an environment name are echoed
# back (a-z, 0-9, - and .): anything else is left out of the message, never
# put into the shell's text.
SAFE_CHARS := a b c d e f g h i j k l m n o p q r s t u v w x y z 0 1 2 3 4 5 6 7 8 9 - .
safe_strip = $(if $(2),$(call safe_strip,$(subst $(firstword $(2)),,$(1)),$(wordlist 2,$(words $(2)),$(2))),$(1))
safe = $(if $(strip $(call safe_strip,$(1),$(SAFE_CHARS))),,$(if $(word 2,$(1)),,$(1)))
GONE_ENV := $(if $(filter command line,$(origin ENV)),$(call safe,$(value ENV)))
# make puts each variable of its command line into a recipe's environment,
# expanding it first: VAR='$(shell ...)' would run there. None is exported.
$(foreach v,$(.VARIABLES),$(if $(filter command line,$(origin $(v))),$(eval unexport $(v))))

.DEFAULT_GOAL := help
.PHONY: help
Makefile: ;
help:
	@echo "MainBus has no make targets (ADR-0043): run bin/mainbus --help, or mainbus --help after bin/mainbus cli-install." >&2
	@exit 2
%:
	@echo "MainBus has no make targets (ADR-0043): run bin/mainbus $(or $(call safe,$@),<command>)$(if $(GONE_ENV), -e $(GONE_ENV)) instead, each VAR=value as its flag (bin/mainbus $(or $(call safe,$@),<command>) --help). Nothing ran." >&2
	@exit 2
