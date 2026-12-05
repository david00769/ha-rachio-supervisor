# Rachio Supervisor: agent rules

This repository is the public upstream seed for Rachio Supervisor for Home Assistant, a
HACS custom integration.

## Working on this repository

- The maintainer commits directly to `main`; outside contributions come as pull requests.
- Keep the repository publishable: no secrets, real addresses, exported Home Assistant
  storage, personal data, or paths from anyone's machine.
- If this checkout sits inside a private workspace, that workspace's own agent rules apply
  as well: look for an `AGENTS.md` in the directories above this repository.

## This project

- The product is a HACS custom integration first. Do not pivot it into an add-on-first
  runtime without updating `PRD.md`, the decision contract for public-facing scope.
- Keep the docs site polished and restrained, and matched to the actual integration surface
  and example dashboard package. Do not claim behaviour that is not implemented; say plainly
  when scaffolding is ahead of functionality.
- Keep `rachio_supervisor.evaluate_now` a forced fresh Rachio evidence reconciliation, not
  only a coordinator refresh: photo import, webhook cutover checks and operator debugging
  depend on live evidence.
- Tests live in `tests/` and run with `python -m pytest tests`.
