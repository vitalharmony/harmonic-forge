# Precheck card (R-0419)
- Order: before a gated or irreversible step (a check, kill check, push, merge, post, FORCE request, cross-family call or agent launch), read the tool's own `--help`, receipt and refusal source, confirm each requirement with a read-only probe, run the tool's precheck form, then the real call unchanged.
- A precheck gate refusal prints the exact precheck command: run it, then repeat the original call byte for byte. Never edit the call to get past the gate.
- The refusal's `Refusal id` and `FORCE <KEY> gate <id>` line are the operator's to type, never yours; name it to the operator only when the precheck itself cannot pass.
- A refusal from a step you never probed is a protocol failure: capture it with the protocol-failure skill.
