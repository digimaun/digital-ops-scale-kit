# Content interface

Content declares the features it provides to Sites, and the Site settings it
renamed, in `contracts/content-interface.yaml` at the workspace root. A Site
that relies on a setting lists the setting's feature in `requiredFeatures`, so
content without the feature refuses the Site rather than deploying without the
setting. See [required features](site-configuration.md#required-features) for
the Site side.

```yaml
apiVersion: siteops/v1
kind: ContentInterface
features:
  - name: example.widget-control/v1
    sitePaths:
      parameters.skipAllWidgetGrants: false
      parameters.skipVaultWidgetGrant: false
deprecatedSitePaths:
  - path: parameters.skipWidgetGrant
    replacement: parameters.skipVaultWidgetGrant
```

## Features

Each feature has a content feature name: lowercase, with a dotted namespace,
ending in a version. `sitePaths` lists the Site settings that the feature adds,
each with its neutral value, which is what the setting means when a Site leaves
it out. A neutral value is a boolean, a string or an integer.

## Rules

- The fields shown above are the only ones accepted.
- A Site path names a key under `parameters` or `properties`, with at most 8
  segments, or one label under `labels`. Each segment is an identifier of at
  most 64 ASCII characters. A label's neutral value is a string.
- A path belongs to one feature, and no path contains another.
- A deprecated path is never a listed path. Its replacement is a listed path
  in the same container, and replaces only that one deprecated path.
- The document holds at most 64 features, 64 paths for each feature, 256
  listed paths and 64 deprecated paths, within 256 KiB.

## Where Site Ops reads it

Site Ops reads the document from the local workspace or from the verified
package. An absent document means the content provides no features. An
invalid document refuses `siteops validate`, `plan`, `deploy` and `inputs`
with [`content.invalid-type`](diagnostics.md#contentinvalid-type), rather than
being read as absent. The file name is exact, and a name that differs only in
case is refused. `siteops sites`, `browse` and `index` do not read it.

When a workspace has the document, the package producer checks it before any
template compiles and records the engine feature `content-interface/v1`. An
engine without that feature refuses the package, and a package that carries
the document without the feature is refused. See
[package identities](workspace-packages.md#package-identities).
