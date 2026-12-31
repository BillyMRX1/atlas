# Specialist profile format (`profile.yaml`, schema v1)

```yaml
schema_version: 1
id: ui-reviewer                 # = folder slug: lowercase, digits, hyphens
name: UI Reviewer
description: Reviews UI screenshots for accessibility and layout issues.
category: design
tags: [design, a11y]
scope: {availability: global}   # or {availability: project, projects: [proj-id]}
instructions: AGENT.md
skills: []                      # ids from `atlas skills list` (referenced, not copied)
private_skills: []              # ./skills/<id>/SKILL.md inside the package
requirements: [vision]          # vision, tool_calling, long_context, structured_output,
                                # filesystem_read, filesystem_write, browser, code_mode, local_only
# required:                     # without these no worker starts
#   skills: []
#   references: []
#   restrictions: []            # read_project_only, write_project_only, no_shell, no_network, no_mcp
execution:
  provider: inherit             # or a provider id from `atlas models`
  model: inherit
  allow_provider_override: true
  allow_model_override: true
  allowed_providers: []
  automatic_fallback: false     # must be false
  sandbox_required: true
  timeout_seconds: 600
  max_delegation_depth: 1
  max_concurrency: 1
permissions:
  project_scope: invocation_authorized
  filesystem: read_only         # none | read_only | workspace_write (needs owner approval)
  network: none                 # none | local_only | declared (needs owner approval)
  mcp_tools: []                 # [{tool: server.tool, access: allow|read_only|ask|deny}] (grants need approval)
  tools: []
  external_destinations: []
```

Lifecycle state is not part of the profile. Atlas records it separately, so editing a folder can never activate an agent or grant it anything.
