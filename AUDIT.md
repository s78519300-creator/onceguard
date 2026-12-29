# Agent write-path audit

A fixed-price check of what your AI agent does when a write goes wrong: a refund that times out, an email call that returns 500 after sending, an order that lands late, a worker that dies mid-call.

You get the list of cases where your agent would act twice, claim success without proof, or lose track of an action, with a way to reproduce each one.

## Two sizes

| | Pilot | Full audit |
|---|---|---|
| Scope | 1 agent, up to 3 tools that change something | 1 agent, up to 10 tools |
| Failure scenarios | 10 | 40 |
| Time | 1 week | About 2 weeks |
| Rerun after your fixes | – | 1 included |
| Price | €450 | €1,350 |

If you continue from the pilot to the full audit, the €450 counts toward it.

## What you receive

- A short report: each finding, how serious it is, and the trace that shows it.
- The scenario files and a script, so you can rerun any case with one command.
- For each finding, the smallest change that fixes it. onceguard is one option, not a requirement.

## Terms

- Scope is agreed in writing before any work starts.
- Test or sandbox accounts only. I never need production credentials or real customer data.
- Your code and findings stay confidential. An NDA is fine.
- Half up front, half on delivery, invoiced in euros.
- I use AI assistants in this work and review every result myself before it reaches you.

## Start

Open an issue on this repository with the title "Audit", or contact me through my [GitHub profile](https://github.com/s78519300-creator). Tell me which agent framework you use and which tools change something.
