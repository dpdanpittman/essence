# Publish the Essence companion

Only a published, stable GitHub release from `main` publishes to npm. The workflow checks the exact packed files and installs them in a blank home. A separate job publishes those same bytes. There is no npm token in the repository or workflow.

## First package only

Use a local maintainer session with access to the `@thesiclab` npm scope. [Staging a new package](https://docs.npmjs.com/staged-publishing/) requires Node 22.14 or newer and npm 11.15 or newer. From a clean checkout of the reviewed commit for version 3.7.0, stage a real release candidate in an isolated export. These commands do not change the checkout or publish the final version.

```sh
set -eu
stage_dir=$(mktemp -d)
git archive HEAD | tar -x -C "$stage_dir"
(cd "$stage_dir" && npm pkg set version=3.7.0-rc.0 && npm stage publish --ignore-scripts --access public --tag next)
```

npm creates the package record. The staged candidate is not the public 3.7.0 release. In [the package settings](https://www.npmjs.com/package/@thesiclab/essence/access), add a [trusted publisher](https://docs.npmjs.com/trusted-publishers/): GitHub Actions, organization `thesiclab`, repository `essence`, workflow filename `essence-npm-release.yml`, environment `npm-release`. Allow direct `npm publish`; management of dist-tags is not required. Use the matching GitHub environment with a maintainer approval rule. Create the npm connection when ready to release: npm requires the first successful trusted publication within two days.

## Release

After the packaging and publishing PRs are merged and their checks pass, create a [GitHub release](https://github.com/thesiclab/essence/releases/new) for the reviewed commit. Use the tag `v` followed by the exact root manifest version. Do not mark a stable release as a prerelease. Approve the `npm-release` job. No local `npm publish` is needed.

For 3.7.0, verify `npm view @thesiclab/essence@3.7.0 version dist.integrity dist.attestations` and the provenance link on the [package page](https://www.npmjs.com/package/@thesiclab/essence). Repeat Trailcam's [reported clean install](https://github.com/thesiclab/trailcam/issues/83) in a disposable home with an empty package cache. Confirm the package exists beside Trailcam and the installer reports no 404. A successful CI run alone is not registry evidence.
