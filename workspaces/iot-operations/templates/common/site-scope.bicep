// site-scope.bicep
// -------------------------------------------------------------------------------------
// Import-only library: checks the full resource IDs that content reads or
// writes through.
//
// Content reads a resource that a full ID names by its name in the Site's
// subscription and resource group, because a Bicep lookup needs a scope that
// is known when the deployment starts. An ID that names a resource elsewhere
// could lead it to a resource with the same name there, so siteResourceProblem
// refuses it, naming only the ID it was given. Every check confirms the form
// of an ID before any function reads a segment of it, so a malformed ID is
// refused with its reason rather than with a template evaluation error. IDs
// compare without regard to case, as ARM compares them.
// -------------------------------------------------------------------------------------

@export()
@description('Whether id is the full resource ID of a resource of the given type, such as Microsoft.KeyVault/vaults, and not of a child resource: /subscriptions/<subscription-ID>/resourceGroups/<group>/providers/<type>/<name>. The subscription must be a GUID, and the group and name must each be a plain segment. Compared without regard to case.')
func isResourceIdOf(id string, type string) bool =>
  length(split(id, '/')) == 9 && hasResourceIdSegments(concat(split(id, '/'), ['', '', '', '', '', '', '', '', '']), type)

@export()
@description('The form of a full resource ID of a resource of the given type, for messages.')
func resourceIdForm(type string) string => '/subscriptions/<subscription-ID>/resourceGroups/<group>/providers/${type}/<name>'

@export()
@description('Why a full ID that a resource names is not the resource read in the Site\'s subscription and resource group, or empty when it is. Both IDs come from reads. support names the layout that the content supports.')
func outsideSite(what string, named string, read string, support string) string =>
  toLower(named) == toLower(read)
    ? ''
    : 'The ${what} is ${named}, which is not ${read} in the Site\'s subscription and resource group. ${support}'

@export()
@description('Why id is not the full resource ID of a resource of the given type in the Site\'s subscription and resource group, or empty when it is. Content checks it before it reads the resource, and support names the layout that the content supports. Each refusal says that no later step ran and what to do next.')
func siteResourceProblem(what string, id string, type string, support string) string =>
  !isResourceIdOf(id, type)
    ? 'The ${what} ID \'${id}\' does not have the form ${resourceIdForm(type)}, so Site Ops stopped this Site before reading it, and no later step ran. Inspect the resource that names this ID in Azure.'
    : isInSiteGroup(split(id, '/'))
      ? ''
      : 'The ${what} ${id} is outside the Site\'s subscription and resource group, so Site Ops stopped this Site before reading it, and no later step ran. ${support} Manage this instance with the Azure CLI, such as az iot ops, or your own templates.'

@export()
@description('The layout that content reading an instance through its custom location supports.')
func supportedInstanceLayout() string =>
  'Site Ops supports an instance whose custom location and Arc cluster are in the Site\'s subscription and resource group.'

// The segments are padded, so no index is out of range whatever the ID holds.
func hasResourceIdSegments(segments array, type string) bool =>
  empty(segments[0]) && toLower(segments[1]) == 'subscriptions' && isSubscriptionId(segments[2]) && toLower(segments[3]) == 'resourcegroups' && isPlainSegment(segments[4]) && toLower(segments[5]) == 'providers' && toLower('${segments[6]}/${segments[7]}') == toLower(type) && isPlainSegment(segments[8])

// Segment 2 of a full ID is its subscription and segment 4 its resource group.
func isInSiteGroup(segments array) bool =>
  toLower(segments[2]) == toLower(subscription().subscriptionId) && toLower(segments[4]) == toLower(resourceGroup().name)

// A subscription ID is a GUID: groups of 8, 4, 4, 4 and 12 hexadecimal digits
// joined by hyphens. Azure refuses a display name with an error that names
// neither the ID nor the value to set, so the form check refuses it first.
func isSubscriptionId(segment string) bool =>
  join(map(split(segment, '-'), group => string(length(group))), '-') == '8-4-4-4-12' && empty(filter(map(range(0, min(length(segment), 36)), index => toLower(substring(segment, index, 1))), character => !contains('0123456789abcdef-', character)))

// A plain segment is not empty, has no whitespace of any kind around it, is
// not a path step such as '..', and holds no ASCII space, tab, carriage return
// or line feed, and no query, fragment, escape or backslash character, so it
// names the same resource wherever a URL or path carries it. Other whitespace
// inside a segment is for the provider's name rules to refuse.
func isPlainSegment(segment string) bool =>
  !empty(segment) && trim(segment) == segment && segment != '.' && segment != '..' && empty(filter([' ', '\t', '\r', '\n', '?', '#', '%', '\\'], character => contains(segment, character)))
