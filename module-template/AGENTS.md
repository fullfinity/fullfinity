# Fullfinity module development

You're building a **Fullfinity module** (Python + YAML) that runs on the Fullfinity engine.

- **Reference docs & public API:** https://developer.fullfinity.com
- **Learn by example:** read existing modules (in this workspace or the public module repo) and
  match the nearest one.

Key facts for an AI assistant working here:

- The **engine is closed-source** (compiled) — you build *on* its public API; don't try to read or
  modify the engine itself.
- **You don't write React.** Module UI is declarative view YAML, rendered by the prebuilt app.
- Scaffold a module with `fullfinity-server new <name>`; run/install/test with `fullfinity-server`.

For everything else — fields, views, security, conventions — see **https://developer.fullfinity.com**.
