# Deprecation register

All previously documented music compatibility aliases and forwarding modules
have been removed from `services/`, `handlers/`, and `storage/`. Production
code and tests now import their canonical implementations under `music/`
directly.

Do not add a new compatibility shim without a confirmed existing consumer or
an explicitly approved migration contract. Any necessary transition must name
the canonical replacement, consumer, removal gate, and review date.
