# Proposal: Lemonseed Modules Framework

> **SPEC STATUS: ALPHA v0.1 — SUBJECT TO CHANGE.** The module spec is not GA:
> it carries version **0.1**, and breaking changes will be made *without*
> compatibility shims while the catalog is checked into this repository (we can
> backfill local changes to every module as the spec moves). The catalog going
> external — or a second consumer appearing — is the trigger to declare v1.0,
> after which breaking changes require a version bump and a compatibility story.

The Lemonseed AI appliance is extensible to meet user needs through the use of *Modules*, which provide additional functionality on top of the core control plane, Lemonade-server, and Open-WebUI platform. Modules will have a *declared type* which will define how they are presented to the user, integrated into the platform, and sandboxed.

## Datastore hierarchy

Persistent data belongs in managed datastores, in this order of preference:
**Postgres and Valkey first** (provisioned by Lemonseed with per-module
databases/credentials), a future **object store (RustFS) second**, and Docker
volumes or bind mounts strictly as a **last resort** for persistent user data.
A POSIX homedir for users may arrive someday; it is not a current target. The
authoritative list of mounts and paths that constitute user data is maintained
for backup purposes — see the backup prework issue on GitHub.

## Module types
We expect to start with 2-3 declared module types, but we reserve the right to add additional types in the future.

| Type | Description |
| ---- | ----------- |
| Application | A web based application that is built on top of the core AI foundation. Users would typically interact directly with this application via the Lemonseed web interface; the application would be placed behind our NGINX proxy. |
| Plugin | These provide a backend capability that can be used by Open-WebUI or other applications. The most common form of plugin would be an MCP endpoint, but we could also build dataset managers (e.g. Wikipedia) or other elements. |

*Open question: should additional LLMs outside of the Lemonseed base catalog be offered as Modules? Or should we build a separate system for our expanded "LLM Catalog"?*

## Per-user activation

Modules declare their activation mode in the manifest:

| `activation` | Meaning |
| --- | --- |
| `global` *(default)* | Installed appliance-wide; available to every Lemonseed user. |
| `per-user` | Provisioned only for users explicitly activated in the CP (e.g. a selectively enabled app such as Hermes). |

For per-user modules, the CP owns a **user × module activation matrix** and enforces it centrally — modules do not implement their own per-user enable logic. Activation UX starts module-centric: the modules pane lists which users have the module activated ("who has this activated?"); a user-centric roll-up in the user edit dialog can follow from the same matrix.

Per-user modules treat activation state as lifecycle input: provisioning happens on activate, access revocation on deactivate, and per-user data removal on user delete (see hooks below).

## Requirements

This is an (incomplete) list of requirements for the module specification and implementation. We will add more requirements to this list as we discover gaps in our implementation.

1. Modules are defined by a revision controlled YAML fragment in the Lemonseed repository; they may also include a directory of supporting files (scripts, logos, etc).
1. Modules must declare a globally unique ID, name, license, maturity (alpha/beta/production), and version
1. Modules must declare one or more owners (as github user IDs? GH issue targets?) so that we can contact owners / assign GH issues when problems arise
1. Modules may also provide a logo image, plain text description, and link to homepage
1. Modules must declare a module type (see above)
1. Modules must declare an activation mode (`global` default, or `per-user`; see Per-user activation)
1. Modules may declare a lemonseed CP control panel element to enable users to configure parameters for the module; any settings exposed will be passed into the module via environment variables.
1. Modules must declare a spec version. **The spec itself is currently 0.1 ALPHA (see the banner above): breaking changes are allowed without shims while everything is in-repo.** When the spec is declared GA, it becomes v1 and breaking changes introduce v2 while maintaining backward compatibility with v1-based modules.
1. Module definitions must be revision controlled in the Lemonseed github; we will not support external module catalogs (at least for now). Module contents should be hosted externally. We should define one file per module, which can be built into a single catalog using a simple script to merge all modules (plus integrity checks, etc).
1. Modules must be sandboxed on the Lemonseed appliance via Docker containers. Modules may request elevated capabilities but may *not* access the `docker.sock` endpoint.
1. Modules should run **upstream official container images**, pinned to an explicit version tag, adapting them through configuration/environment and read-only bind mounts rather than repackaging. Repackaging is the exception, not a hard rule: a module that ships a derived image must document why.
1. Modules may declare dependencies on core system offerings (e.g. a given module needs Valkey) or other modules (e.g. a given Application module needs an MCP module to be installed). Models may also declare dependencies on specific AI capabilities (e.g. Stable Diffusion) or LLM model families (e.g. Gemma).
1. Modules may include scripts with execution hooks to enable specific actions to take place on the base Lemonseed (scripts do not run inside the Docker container). Initial script hooks should include:
   * Module install
   * Module remove
   * Module start
   * Module stop
   * User activate — per-user modules provision the user's resources here (accounts, keys, schemas)
   * User deactivate — revoke access; keep data until deletion
   * User delete — remove all module-owned data for that user
1. If modules depend on the system Postgres or Valkey, they must provide schema and other parameters to define the database that will be created for them. Lemonseed will then provide the URI and credentials to the database as environment variables to the module Docker container.
1. Schemas a module creates inside its database are namespaced by the module: every schema name begins with `{{module-id}}_`. What follows is up to the module owner's own strategy (e.g. per-user schemas `<module-id>_user_<slug>`), keeping modules from colliding on shared Postgres.
1. Modules may require 2+ Docker containers by specifying a `docker-compose.yml` service fragment, which Lemonseed will integrate and manage **(this can be backlogged until we need it)**
1. Modules must declare any outbound connections or external "cloud" dependencies they have; for example a GMail module would declare a cloud dependency on Google Mail. *Should we require outbound ACLs to be declared for all modules?*
1. Modules must provide a basic test harness that does not have external dependencies to enable Lemonseed to test all modules against new Lemonseed releases.

## Module Catalog &amp; Management

The user will be able to browse and search the Lemonseed module catalog. To ensure that the catalog stays fresh, it will be hosted online and refreshed by the Lemonseed CP periodically. A few notes on the implementation of the Module Catalog:

* The CP will always operate on a local copy of the module catalog; we will not operate a "hosted" model where the catalog is provided as a web service. Catalog downloads will be time fuzzed to avoid upstream overload.
* The module catalog presentation will be filtered to only share modules which are compatible with the user Lemonseed (hardware, version, etc).
* The module catalog will be organized by module type so that users can search for apps, plugins, etc. Each type should basically be a tab within the module catalog page.
* The module installer will automatically install declared dependencies (e.g. apps that depend on plugins), ensuring that all dependencies can be met before starting the install
* Modules can always be uninstalled (and will check / manage dependencies when this happens as well)
* The module catalog can defined "Featured" modules that will be highlighted to the user at the top of the catalog page, helping users find the most important or useful modules quickly
* Modules that stop working or become flakey will be shut off and surfaced to the user as broken modules; users can choose to reinstall, reset (settings, database), or remove these modules.
