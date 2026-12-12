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
`skipKeyVaultRoleAssignments`. See
[content interface](../../../docs/content-interface.md) and
[Azure roles](../../../docs/ci-cd-setup.md#azure-roles).

A template in this workspace that creates a role assignment declares
`skipAllRoleAssignments` and creates no role assignment when it is `true`.
A skip for one grant is named `skip<Target>RoleAssignments`, plural and named
by the resource that the grant is on, such as
`skipSchemaRegistryRoleAssignments`. A new skip goes in a new feature, since
a published feature's settings never change, and every later release keeps
providing each published feature. The OPC UA solution sample's
`createRoleAssignment` setting predates these skips and keeps its name.
