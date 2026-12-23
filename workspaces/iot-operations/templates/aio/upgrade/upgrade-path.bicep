// upgrade-path.bicep
// -------------------------------------------------------------------------------------
// Import-only library: the AIO upgrade path decision. check-upgrade-path.bicep
// runs it on the AIO extension that resolve-aio-extension read, and
// update-extensions.bicep runs it again on the same extension and the target
// it applies, so both refuse the same version changes. The functions are pure,
// so tests evaluate them offline with `az bicep snapshot`.
//
// The data is upgrade-paths.yaml: each AIO release in this content with
// Microsoft's "Upgrade From (AIO)" list for it, and any versions another
// Microsoft source adds. Both lists are supported sources. Its oldestSource
// is the oldest AIO version that aio-upgrade upgrades from. An older GA
// version needs migrations that only the AIO CLI runs, so the decision
// refuses it whatever the target, a rerun at that version included, and names
// the AIO release and AIO CLI version that upgrade it when that release lists
// the installed version. The decision needs both releases and a complete
// oldestSource, and refuses every change on data without them.
//
// Versions follow Semantic Versioning 2.0.0 (https://semver.org). Precedence
// compares MAJOR.MINOR.PATCH, then the prerelease identifiers, and ignores
// build metadata, so a build is never older or newer than its release. A
// table entry, and a rerun at the installed version, match the exact version
// string, so a build such as 1.4.112+support.1 is not the listed 1.4.112.
// A string that is not a semantic version is not a readable version.
//
// The installed version is the extension's read only `currentVersion`. A
// prerelease label marks a preview build, such as 1.6.0-preview.60, and a GA
// version has none, so a readable version decides whether a runtime is
// preview or GA whatever its train. The extension's `version` and
// `releaseTrain` record what it requests, and both are writable. `version`
// differs from `currentVersion` when an earlier change did not complete, and
// targetDecision then adds a warning that names both.
//
// An empty target version keeps the installed version. targetDecision refuses
// it when the installed version is unreadable or an earlier change did not
// complete, so the operator selects the target explicitly.
//
// settleProblem refuses an extension whose provisioning state is not
// settled: Creating, Updating, Deleting, any other state ARM reports while a
// change runs, or none. Succeeded, Failed and Canceled are settled, so an
// explicit target over a failed or canceled change repairs it. Both
// check-upgrade-path and update-extensions apply it to the same snapshot,
// before the decision.
//
// checkDecision adds the default broker that resolve-aio-extension read. A
// target with no version to keep, an invalid version or a train that
// contradicts it keeps targetDecision's refusal, which for a contradicting
// train names the recorded train instead when that contradicts the installed
// version too. Otherwise a version change stops when the broker runs a single
// backend replica, which Azure IoT Operations cannot upgrade, ahead of any
// downgrade or next hop advice. It warns when the broker reports no factor.
// Only a settled rerun at the installed version and train, with no other
// pending version request, is not a version change.
//
// Decision, first match wins. Every refusal that the target alone, or the
// target and a readable installed version, establishes comes before a warning:
//   data without releases or oldestSource     refused
//   target version unreadable                 refused
//   recorded train contradicts installed      refused
//   target train contradicts its version      refused
//   installed GA version below oldestSource   refused
//   installed equals target, known train      unchanged   pass
//   switch between preview and GA             refused
//   target older than installed               refused
//   installed version unreadable              unverified  warning
//   recorded train missing                    unverified  warning
//   a train other than stable or preview      unverified  warning
//   target not in the table                   unverified  warning
//   installed in the target's list            supported   pass
//   otherwise                                 refused, naming the next AIO
//                                             release on the shortest listed
//                                             path, newest first hop on a tie,
//                                             when this content offers a path
// -------------------------------------------------------------------------------------

@export()
@description('Supported AIO upgrade paths for each AIO release in this content.')
var upgradePaths = loadYamlContent('upgrade-paths.yaml')

@export()
@description('Decides whether aio-upgrade may change an instance from its installed AIO version and train to the target. Returns status, message and nextHop.')
func upgradeDecision(installedVersion string, installedTrain string, targetVersion string, targetTrain string, paths object) object =>
  !isCompleteData(paths)
    ? result('refused', 'The AIO upgrade path data needs releases and an oldestSource with a version, an upgradeWith release and an aioCli, so aio-upgrade stopped before any change. Complete the data as upgrade-paths.yaml does.', '')
    : !isReadableVersion(targetVersion)
      ? result('refused', 'The target AIO version "${targetVersion}" is not a valid semantic version, such as 1.4.112 or 1.6.0-preview.60. Set aioVersion to the AIO version to apply.', '')
      : contradicts(installedVersion, toLower(installedTrain))
        ? result('refused', 'The AIO extension records the ${toLower(installedTrain)} train, but the installed AIO ${installedVersion} is a ${channelOf(installedVersion)} version. Make the extension\'s release train match the installed version, then run aio-upgrade again.', '')
        : contradicts(targetVersion, toLower(targetTrain))
          ? result('refused', 'The target AIO ${targetVersion} is a ${channelOf(targetVersion)} version, but the target train is ${toLower(targetTrain)}. Set aioVersion and aioTrain to a matching pair.', '')
          : !isReadableVersion(installedVersion)
            ? result('unverified', 'aio-upgrade could not read the installed AIO version, so it did not check the upgrade path.', '')
            : isBelowOldestSource(installedVersion, paths)
              ? refuseOldSource(installedVersion, paths.oldestSource, rowsOf(paths))
              : decideFromInstalled(installedVersion, toLower(installedTrain), targetVersion, toLower(targetTrain), rowsOf(paths))

@export()
@description('Why aio-upgrade must not change the extension while its provisioning state is not settled, or empty when it is Succeeded, Failed or Canceled, compared without regard to case. Surrounding whitespace is not part of the state.')
func settleProblem(extensionName string, provisioningState string) string =>
  settledProblem(extensionName, trim(provisioningState))

func settledProblem(extensionName string, provisioningState string) string =>
  contains(['succeeded', 'failed', 'canceled'], toLower(provisioningState))
    ? ''
    : empty(provisioningState)
      ? 'The AIO extension \'${extensionName}\' reports no provisioning state, so aio-upgrade stopped before any change. Inspect the extension in Azure, then run aio-upgrade again.'
      : 'The AIO extension \'${extensionName}\' reports provisioning state ${provisioningState}, so aio-upgrade stopped before any change. Wait for the change in progress to finish, then run aio-upgrade again.'

@export()
@description('Returns the target value, or the installed value when the target is empty, as the extension update applies it.')
func preserved(target string, installed string) string => empty(target) ? installed : target

@export()
@description('Decides from the installed AIO version and train on the version and train the extension update writes. An empty target keeps the installed version and train. Returns status, message, nextHop and the warnings to report.')
func targetDecision(installedVersion string, installedTrain string, requestedVersion string, aioVersion string, aioTrain string, paths object) object =>
  withPendingChange(
    empty(aioVersion) && !isSettled(installedVersion, requestedVersion)
      ? result(
          'refused',
          isReadableVersion(installedVersion)
            ? 'No target AIO version was given. Select the target AIO release explicitly to retry or replace that change.'
            : 'aio-upgrade could not read the installed AIO version to keep it, and no target AIO version was given. Select the target AIO release explicitly.',
          ''
        )
      : upgradeDecision(installedVersion, installedTrain, preserved(aioVersion, installedVersion), preserved(aioTrain, installedTrain), paths),
    pendingChange(installedVersion, requestedVersion)
  )

@export()
@description('targetDecision, with the default broker that resolve-aio-extension read. A target that is missing, invalid or contradicts its train keeps targetDecision\'s refusal, which for a contradicting train names the recorded train instead when that contradicts the installed version too. Otherwise it refuses a version change when the broker runs a single backend replica, before every other refusal, and warns when the broker reports no factor. Only a settled rerun at the installed version and train is not a version change.')
func checkDecision(installedVersion string, installedTrain string, requestedVersion string, aioVersion string, aioTrain string, broker object, paths object) object =>
  withBroker(
    targetDecision(installedVersion, installedTrain, requestedVersion, aioVersion, aioTrain, paths),
    hasTargetProblem(installedVersion, installedTrain, requestedVersion, aioVersion, aioTrain),
    // A rerun replays settled state: the installed version, no other
    // pending version request, and the installed train. Anything else is a
    // version change.
    !(isSettled(installedVersion, requestedVersion) && preserved(aioVersion, installedVersion) == installedVersion && toLower(preserved(aioTrain, installedTrain)) == toLower(installedTrain)),
    broker,
    pendingChange(installedVersion, requestedVersion)
  )

// Microsoft does not support broker upgrades for a single replica, and the
// default broker cannot change after deployment, so only a reinstall helps,
// and no next hop or downgrade advice fits. A target that is missing,
// invalid or contradicts its train names no usable version, so
// targetDecision's refusal comes first: the target's own, or, for a target
// train that contradicts the target version, the recorded train's when that
// contradicts the installed version too. A refusal leads with the pending
// change, if any.
func withBroker(decision object, targetProblem bool, moves bool, broker object, pending string) object =>
  !targetProblem && moves && broker.?redundancyFactor == 1
    ? {
        status: 'refused'
        message: trim('${pending} The default broker runs with a backend redundancy factor of 1, and Azure IoT Operations does not support broker upgrades for a single replica. The default broker cannot change after deployment, so uninstall Azure IoT Operations, then install the target AIO release with a backend redundancy factor of 2 or more.')
        nextHop: ''
        warnings: decision.warnings
      }
    : !targetProblem && moves && broker.?redundancyFactor == null
      ? {
          status: decision.status
          message: decision.message
          nextHop: decision.nextHop
          warnings: concat(decision.warnings, [{ message: 'aio-upgrade could not read the default broker\'s backend redundancy factor, so it did not check that the broker can upgrade. A broker with a factor of 1 cannot upgrade.' }])
        }
      : decision

// The target problems that keep targetDecision's refusal ahead of the broker:
// no target to keep, a target that is not a semantic version, and a target
// train that contradicts the target version. For the last, targetDecision
// refuses a recorded train that contradicts the installed version first.
func hasTargetProblem(installed string, installedTrain string, requested string, aioVersion string, aioTrain string) bool =>
  (empty(aioVersion) && !isSettled(installed, requested)) || !isReadableVersion(preserved(aioVersion, installed)) || contradicts(preserved(aioVersion, installed), toLower(preserved(aioTrain, installedTrain)))

func isSettled(installed string, requested string) bool =>
  isReadableVersion(installed) && (empty(requested) || requested == installed)

func pendingChange(installed string, requested string) string =>
  isReadableVersion(installed) && !isSettled(installed, requested)
    ? 'An earlier change to AIO ${requested} did not complete, and the instance still runs AIO ${installed}.'
    : ''

// A refusal leads with the pending change, since a failed step reports no
// warnings.
func withPendingChange(decision object, pending string) object => {
  status: decision.status
  message: decision.status == 'refused' && !empty(pending) ? '${pending} ${decision.message}' : decision.message
  nextHop: decision.nextHop
  warnings: map(filter([pending, decision.status == 'unverified' ? decision.message : ''], text => !empty(text)), text => { message: text })
}

func decideFromInstalled(installed string, installedTrain string, target string, targetTrain string, rows array) object =>
  installed == target && installedTrain == targetTrain && isKnownTrain(installedTrain)
    ? result('unchanged', '', '')
    : isPreviewVersion(installed) != isPreviewVersion(target)
      ? result('refused', 'The instance runs AIO ${installed}, a ${channelOf(installed)} version, and ${targetLabel(target, targetTrain, rows)} is a ${channelOf(target)} version. Switching between preview and GA needs an uninstall and reinstall.', '')
      : compareVersions(target, installed) < 0
        ? result('refused', '${targetLabel(target, targetTrain, rows)} is older than the installed AIO ${installed}. Azure IoT Operations does not support a downgrade. Uninstall and reinstall to use an older version.', '')
        : empty(installedTrain)
          ? result('unverified', 'aio-upgrade could not read the AIO extension\'s release train, so it did not check the upgrade path from AIO ${installed}.', '')
          : !isKnownTrain(installedTrain) || !isKnownTrain(targetTrain)
            ? result('unverified', 'aio-upgrade checks upgrade paths on the stable and preview trains only, so it did not check the path from AIO ${installed} on the ${installedTrain} train to ${targetLabel(target, targetTrain, rows)} on the ${targetTrain} train.', '')
            : empty(rowsFor(rows, target, targetTrain))
              ? result('unverified', 'AIO ${target} on the ${targetTrain} train is not an AIO release this content lists, so aio-upgrade did not check the path from AIO ${installed}.', '')
              : lists(rowsFor(rows, target, targetTrain)[0], installed)
                ? result('supported', '', '')
                : refusePath(installed, rowsFor(rows, target, targetTrain)[0], nextHop(installed, rows, hopsTo(rows, rowsFor(rows, target, targetTrain)[0].name)))

// The floor that oldestSource sets protects the migrations that the AIO CLI
// runs, so data without it, or without the release and AIO CLI version that
// a refusal names, decides nothing.
func isCompleteData(paths object) bool =>
  contains(paths, 'releases') && isReadableVersion(paths.?oldestSource.?version ?? '') && !empty(paths.?oldestSource.?upgradeWith.?release ?? '') && !empty(paths.?oldestSource.?upgradeWith.?aioCli ?? '')

func isBelowOldestSource(installed string, paths object) bool =>
  !isPreviewVersion(installed) && compareVersions(installed, paths.oldestSource.version) < 0

// The release that upgrades an older source runs its migrations only through
// the AIO CLI version that oldestSource names, and only from a version that
// the release lists.
func refuseOldSource(installed string, oldest object, rows array) object =>
  empty(filter(rows, row => row.name == oldest.upgradeWith.release && lists(row, installed)))
    ? result('refused', 'The instance runs AIO ${installed}, and aio-upgrade supports AIO ${minorOf(oldest.version)} and later. Choose a path at https://aka.ms/aio-versions, then run aio-upgrade.', '')
    : result(
        'refused',
        'The instance runs AIO ${installed}, and aio-upgrade supports AIO ${minorOf(oldest.version)} and later. Upgrade it to AIO release ${oldest.upgradeWith.release} (${filter(rows, row => row.name == oldest.upgradeWith.release)[0].version}) with AIO CLI ${oldest.upgradeWith.aioCli}, which runs the migrations AIO ${minorOf(installed)} needs, then run aio-upgrade.',
        oldest.upgradeWith.release
      )

// MAJOR.MINOR of a readable version, such as 1.2 for 1.2.0.
func minorOf(version string) string => join(take(split(coreOf(version), '.'), 2), '.')

func refusePath(installed string, row object, hop string) object =>
  result(
    'refused',
    empty(hop)
      ? 'Microsoft\'s supported upgrade list for AIO release ${row.name} (${row.version}) does not include AIO ${installed}, and the AIO releases in this content offer no path from it. Choose a path at https://aka.ms/aio-versions.'
      : 'Microsoft\'s supported upgrade list for AIO release ${row.name} (${row.version}) does not include AIO ${installed}. Upgrade to AIO release ${hop} first.',
    hop
  )

func result(status string, message string, nextHop string) object => {
  status: status
  message: message
  nextHop: nextHop
}

func targetLabel(target string, targetTrain string, rows array) string =>
  empty(rowsFor(rows, target, targetTrain)) ? 'AIO ${target}' : 'AIO release ${rowsFor(rows, target, targetTrain)[0].name} (${target})'

func isKnownTrain(train string) bool => train == 'stable' || train == 'preview'

// A known train must match its version: a prerelease label on the preview
// train, none on the stable train. Unknown trains and unreadable versions are
// left to the later rules.
func contradicts(version string, train string) bool =>
  isReadableVersion(version) && isKnownTrain(train) && isPreviewVersion(version) != (train == 'preview')

func channelOf(version string) string => isPreviewVersion(version) ? 'preview' : 'GA'

// =====================================================================================
// Table rows and listed paths
// =====================================================================================

// upgradeFrom on a row is every supported source: the versions page list,
// then each additionalUpgradeFrom version.
func rowsOf(paths object) array => map(items(paths.releases), release => {
  name: release.key
  version: release.value.version
  train: toLower(release.value.train)
  upgradeFrom: concat(release.value.upgradeFrom, map(release.value.?additionalUpgradeFrom ?? [], addition => addition.version))
})

func rowsFor(rows array, version string, train string) array =>
  filter(rows, row => row.version == version && row.train == train)

func lists(row object, version string) bool => !empty(filter(row.upgradeFrom, source => source == version))

// Listed hops from each release to the target, -1 when no listed path exists.
// Each round extends every path by one release, so as many rounds as rows
// cover the longest possible path.
func hopsTo(rows array, target string) object =>
  reduce(range(0, length(rows)), toObject(rows, row => row.name, row => row.name == target ? 0 : -1), (hops, round) => extendHops(rows, hops))

func extendHops(rows array, hops object) object =>
  toObject(rows, row => row.name, row => hops[row.name] >= 0 ? hops[row.name] : fewestHopsFrom(row.version, rows, hops))

// One more than the fewest hops of a release that lists the version, -1 when
// no reached release lists it.
func fewestHopsFrom(version string, rows array, hops object) int =>
  empty(filter(rows, row => hops[row.name] >= 0 && lists(row, version)))
    ? -1
    : 1 + min(map(filter(rows, row => hops[row.name] >= 0 && lists(row, version)), row => hops[row.name]))

// The first release on the shortest listed path from the installed version,
// the newest one on a tie, and the earliest listed of equal ones. The target
// itself is excluded, so it never names the release that refused the upgrade.
func nextHop(installed string, rows array, hops object) string =>
  empty(firstHops(installed, rows, hops))
    ? ''
    : reduce(firstHops(installed, rows, hops), firstHops(installed, rows, hops)[0], (best, row) => hops[row.name] < hops[best.name] || (hops[row.name] == hops[best.name] && compareVersions(row.version, best.version) > 0) ? row : best).name

func firstHops(installed string, rows array, hops object) array =>
  filter(rows, row => hops[row.name] > 0 && lists(row, installed))

// =====================================================================================
// Versions: Semantic Versioning 2.0.0
// =====================================================================================

// MAJOR.MINOR.PATCH numbers without leading zeros, prerelease identifiers
// whose numeric ones have no leading zero, and build identifiers.
@export()
@description('Whether a version is a valid semantic version: MAJOR.MINOR.PATCH without leading zeros, then optional prerelease identifiers after `-` and build metadata after `+`.')
func isReadableVersion(version string) bool =>
  length(split(version, '+')) <= 2 && length(split(coreOf(version), '.')) == 3 && empty(filter(split(coreOf(version), '.'), part => !isDigits(part) || (length(part) > 1 && startsWith(part, '0')))) && (!isPreviewVersion(version) || empty(filter(split(prereleaseOf(version), '.'), identifier => !isIdentifier(identifier) || (isDigits(identifier) && length(identifier) > 1 && startsWith(identifier, '0'))))) && (length(split(version, '+')) == 1 || empty(filter(split(split(version, '+')[1], '.'), identifier => !isIdentifier(identifier))))

@export()
@description('Compares two readable versions by semantic version precedence. Returns -1, 0 or 1.')
func compareVersions(left string, right string) int =>
  compareIdentifierLists(split(coreOf(left), '.'), split(coreOf(right), '.')) != 0
    ? compareIdentifierLists(split(coreOf(left), '.'), split(coreOf(right), '.'))
    : comparePrereleases(prereleaseOf(left), prereleaseOf(right))

// A prerelease label marks an AIO preview build. GA versions have none.
func isPreviewVersion(version string) bool => contains(split(version, '+')[0], '-')

func coreOf(version string) string =>
  isPreviewVersion(version) ? substring(split(version, '+')[0], 0, indexOf(split(version, '+')[0], '-')) : split(version, '+')[0]

func prereleaseOf(version string) string =>
  isPreviewVersion(version) ? substring(split(version, '+')[0], indexOf(split(version, '+')[0], '-') + 1) : ''

func isDigits(value string) bool =>
  !empty(value) && empty(reduce(['0', '1', '2', '3', '4', '5', '6', '7', '8', '9'], value, (rest, digit) => replace(rest, digit, '')))

// Identifier characters in ASCII order, which is the order that semantic
// versions compare text identifiers in. characterRank uses the same string.
func isIdentifier(value string) bool =>
  !empty(value) && empty(reduce(range(0, 63), value, (rest, index) => replace(rest, substring('-0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz', index, 1), '')))

func characterRank(character string) int =>
  filter(range(0, 63), index => substring('-0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz', index, 1) == character)[0]

// Compares text identifiers by ASCII order, the shorter first on a common
// prefix.
func compareText(left string, right string) int =>
  reduce(range(0, min(length(left), length(right))), 0, (found, index) => found != 0 ? found : compareInts(characterRank(substring(left, index, 1)), characterRank(substring(right, index, 1)))) != 0
    ? reduce(range(0, min(length(left), length(right))), 0, (found, index) => found != 0 ? found : compareInts(characterRank(substring(left, index, 1)), characterRank(substring(right, index, 1))))
    : compareInts(length(left), length(right))

func comparePrereleases(left string, right string) int =>
  empty(left) && empty(right) ? 0 : empty(left) ? 1 : empty(right) ? -1 : compareIdentifierLists(split(left, '.'), split(right, '.'))

// The first identifier that differs decides, and otherwise the longer list
// has the higher precedence. A core is three numbers, so it compares as a list.
func compareIdentifierLists(left array, right array) int =>
  reduce(range(0, min(length(left), length(right))), 0, (found, index) => found != 0 ? found : compareIdentifiers(left[index], right[index])) != 0
    ? reduce(range(0, min(length(left), length(right))), 0, (found, index) => found != 0 ? found : compareIdentifiers(left[index], right[index]))
    : compareInts(length(left), length(right))

// Numbers compare by length first, since none has a leading zero, so no value
// is ever converted to an integer that could overflow. A number ranks below
// text.
func compareIdentifiers(left string, right string) int =>
  isDigits(left) && isDigits(right)
    ? (length(left) != length(right) ? compareInts(length(left), length(right)) : compareText(left, right))
    : isDigits(left) ? -1 : isDigits(right) ? 1 : compareText(left, right)

func compareInts(left int, right int) int => left < right ? -1 : left > right ? 1 : 0
