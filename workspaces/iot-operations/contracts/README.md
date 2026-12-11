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
[Assign Azure roles](../../../docs/ci-cd-setup.md#3-assign-azure-roles).
