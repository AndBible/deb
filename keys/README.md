# Repository signing key

`andbible-apt.asc` is the public OpenPGP key for the official AndBible apt repository. Its primary fingerprint is `3208 A9A5 2979 FDDE B32B 4E8D B02F 4458 2311 D0B3`.

The private key must never be stored here or in a build artifact. It is an environment secret named `APT_GPG_PRIVATE_KEY` in the `signing` environment, with deployment restricted to `main`. Keep the encrypted backup offline. The publish script refuses to sign if the secret does not match this public key. If the key is lost or replaced, users must download the new `andbible.asc` before apt trusts the repository again.

Local testing uses a disposable keyring outside the checkout and sets `PUBLIC_KEY_FILE` to the matching disposable public key.
