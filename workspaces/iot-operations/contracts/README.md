# contracts/

Documents owned by the workspace: rules for composing parameter sources
before a deployment template receives them, and the content interface that
Site Ops admits Sites against.

`aio-catalog.yaml` declares:

- collection identity for devices, assets, endpoints, profiles, and dataflows
- seed identities that the provider owns, such as `default`
- provider references such as asset `deviceRef` and dataflow `endpointRef`
- nested lookup from an asset endpoint name into its selected device
- fields recorded with their bound value and reason when the current catalog
  cannot resolve their target

Site Ops interprets only the generic path and identity grammar. Azure IoT
Operations names and reference semantics remain in this workspace.

Resource set authors normally edit files under `resource-sets/`, not this
contract. Change the contract when a new resource kind or provider reference
joins the catalog.

`content-interface.yaml` declares what this content provides to Sites: the
feature `aio.role-assignment-control/v1` with the four role assignment skips,
and `skipRoleAssignments` as the earlier name of
`skipSecretSyncKeyVaultRoleAssignments`. See
[content interface](../../../docs/content-interface.md) and
[Azure roles](../../../docs/ci-cd-setup.md#azure-roles).

A template in this workspace that creates a role assignment declares
`skipAllRoleAssignments` and creates no role assignment when it is `true`.
That setting covers every grant the content writes, the samples' and later
ones included. A skip for one grant is named
`skip<Feature><Target>RoleAssignments`, plural, by the feature whose identity
uses the access and then the resource that the grant is on, such as
`skipAioSchemaRegistryRoleAssignments` for the AIO extension's grant on the
schema registry. Each such skip covers exactly the grants that
[Azure roles](../../../docs/ci-cd-setup.md#assign-azure-roles) lists for it
and never widens: a new grant gets its own skip, named the same way, in a new
feature, since a published feature's settings and the grants each covers
never change, and every later release keeps providing each published feature.
`tests/workspace/test_role_assignment_control.py` pins every grant to the
settings that skip it. The OPC UA solution sample's `createRoleAssignment`
setting predates these skips and keeps its name.
