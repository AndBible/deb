<!-- Modified by the AndBible project (Apache-2.0); credits in https://github.com/AndBible/deb#credits-and-licence -->

# AndBible apt repository

This repository publishes the official Debian package of [AndBible](https://andbible.org), an offline Bible study app, at [deb.andbible.org](https://deb.andbible.org). It carries stable releases only, for x86-64 computers with Ubuntu 24.04, Ubuntu 26.04 or Debian 13.

```sh
sudo curl -fsSL -o /etc/apt/keyrings/andbible.asc https://deb.andbible.org/andbible.asc
sudo curl -fsSL -o /etc/apt/sources.list.d/andbible.sources https://deb.andbible.org/andbible.sources
sudo apt update && sudo apt install andbible
```

After that, AndBible is updated with the rest of the system (`sudo apt update && sudo apt upgrade`). A `.deb` that was installed by hand is upgraded in place, and its data stays. To remove the app and the repository:

```sh
sudo apt remove andbible
sudo rm /etc/apt/sources.list.d/andbible.sources /etc/apt/keyrings/andbible.asc
```

The package needs library names that Ubuntu 22.04, Linux Mint 21 and Debian 12 do not have. Use the [snap](https://snapcraft.io/andbible), the [Flatpak](https://flatpak.andbible.org) or the [AppImage](https://github.com/AndBible/and-bible/releases/latest) there.

For a few minutes after a publish, GitHub Pages caching may cause `apt update` to fail; wait a few minutes and retry.

## Publishing

The release script in [AndBible/and-bible](https://github.com/AndBible/and-bible) dispatches `publish.yml` after the production `.deb` is published, when `APT_REPO_ENABLED` is `true`. A push to `main` can also republish; omit `tag` to select the highest production build number with an `amd64.deb` package.

The job checks each package against the GitHub asset digest and against its own name, architecture and version. It writes and signs the apt metadata, then installs, upgrades, starts and removes AndBible in clean Ubuntu 24.04, Ubuntu 26.04 and Debian 13 containers before deploying to Pages. The packages themselves are the release assets, unchanged.

The site holds the selected release and the one before it, so that a computer with an old package list can still download. An older release without a package or a digest on GitHub is skipped; an older package that fails the checks above stops the job, and `force=true` publishes without it. The site must fit under 900 MB. `Release` has no `Valid-Until`, because releases are irregular and an expired date would break `apt update` for every user.

The `signing` environment must allow deployments only from `main`. Configure its secret as described in [the signing instructions](keys/README.md). Set the Pages source to GitHub Actions and the custom domain to `deb.andbible.org`. For the first publish use `force=true`, which skips the live version check before the domain and certificate are ready. Verify a live install before enabling the release-script switch.

`check.yml` is a daily backup; it dispatches the publisher only if the existing site is behind. If GitHub disables the schedule after 60 days without repository activity, re-enable it with:

```sh
gh workflow enable check.yml -R AndBible/deb
```

### Roll back

apt does not downgrade by itself. After a rollback, new users get the older version, but a user who already has the bad one keeps it until they run `sudo apt install andbible=<version>`. A fixed release with a higher number is therefore the normal answer; roll back only to stop more users from getting a bad release meanwhile.

Before rolling back, pause pushes to `main` in this repository and turn off both automatic dispatches:

```sh
gh workflow disable check.yml -R AndBible/deb
gh variable set APT_REPO_ENABLED -R AndBible/and-bible --body false
```

Cancel any queued or running publishes so they do not republish the release being rolled back. Then dispatch the older tag with `force=true`, using the actual rollback tag in place of `production-1295`:

```sh
gh workflow run publish.yml -R AndBible/deb -f tag=production-1295 -f force=true
```

With `force` the site holds only the chosen release, so the bad one is no longer offered. Dispatch the fixed production tag by hand, also with `force=true`: otherwise the bad release would be published next to it as the previous version, and the upgrade test would start from it.

```sh
gh workflow run publish.yml -R AndBible/deb -f tag=production-1297 -f force=true
```

A later run without `force` would still pick the bad release as the previous version until another release is out. To prevent that, delete its package from the GitHub release; a release without a package is skipped:

```sh
gh release delete-asset production-1296 andbible-desktop-production-1296-amd64.deb -R AndBible/and-bible
```

Once the fixed release is live on Pages, resume normal pushes to `main` and turn both automatic dispatches back on:

```sh
gh workflow enable check.yml -R AndBible/deb
gh variable set APT_REPO_ENABLED -R AndBible/and-bible --body true
```

## Local build

Install `dpkg-dev`, GnuPG, Python 3 and curl. Use a throwaway key; the private key never goes into the checkout. The `EXIT` trap below assumes a disposable shell and removes the keyring and the build outputs when that shell exits.

```sh
umask 022
python3 -m unittest discover -s tests -v
export GNUPGHOME=$(mktemp -d)
work=$(mktemp -d)
trap 'gpgconf --kill all; rm -rf -- "$GNUPGHOME" "$work"' EXIT
gpg --batch --passphrase '' --quick-generate-key 'AndBible apt TEST' rsa4096 sign never
gpg --batch --armor --export > "$work/public.asc"
GITHUB_OUTPUT="$work/release" python3 scripts/release_info.py select --force --site https://deb.andbible.org
scripts/fetch-debs.sh "$(sed -n 's/^packages=//p' "$work/release")" "$work/debs"
PUBLIC_KEY_FILE="$work/public.asc" scripts/make-site.sh "$work/debs" "$work/site" "$(sed -n 's/^tag=//p' "$work/release")"
```

With Docker, test the result in one of the images pinned in `publish.yml`:

```sh
scripts/smoke-test.sh "$work/site" "$(<"$work/debs/version")" debian:13@sha256:<digest>
```

`--force` selects only the newest release. To include the previous one, and so test an upgrade, leave it out; this reads the live site.

## Credits and licence

The publishing scripts and workflows are adapted from the [AndBible Flatpak repository](https://github.com/AndBible/flatpak), which is itself adapted from [mcepl's AndBible Flatpak](https://github.com/mcepl/andbible-flatpak). Thanks to mcepl. This packaging is licensed under the [Apache License 2.0](LICENSE).

The matching AndBible source is in [AndBible/and-bible](https://github.com/AndBible/and-bible/tags) at the same `production-<build>` tag, published in [the site's version.txt](https://deb.andbible.org/version.txt). AndBible itself is licensed under GPL-3.0-or-later.
